from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import ccxt
import os
from typing import Optional
import json

import os

app = FastAPI(title="ArbFut Backend")

# CORS - разрешаем все origins для деплоя
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# In-memory storage for demo (in production use encrypted DB)
api_keys = {}

class ApiKeyRequest(BaseModel):
    exchange: str
    api_key: str
    secret: str
    password: Optional[str] = None  # for some exchanges like OKX

class OrderRequest(BaseModel):
    exchange: str
    symbol: str
    side: str  # buy / sell
    amount: float
    type: str = "market"  # market / limit
    price: Optional[float] = None
    leverage: Optional[int] = None

def get_exchange(name: str, keys: dict):
    exchange_class = getattr(ccxt, name.lower(), None)
    if not exchange_class:
        raise HTTPException(status_code=400, detail=f"Биржа {name} не поддерживается")
    
    name_lower = name.lower()
    
    # Aster uses only privateKey (L1 wallet key)
    if name_lower == 'aster':
        if not keys.get('private_key'):
            raise HTTPException(status_code=400, detail="Для Aster нужен L1 Private Key")
        config = {
            'privateKey': keys['private_key'],
            'enableRateLimit': True,
            'options': {'defaultType': 'future'}
        }
    else:
        config = {
            'apiKey': keys.get('api_key', ''),
            'secret': keys.get('secret', ''),
            'enableRateLimit': True,
            'options': {'defaultType': 'future'}
        }
        if keys.get('password'):
            config['password'] = keys['password']
    
    return exchange_class(config)

@app.post("/api/connect")
async def connect_exchange(data: ApiKeyRequest):
    try:
        ex = get_exchange(data.exchange, data.dict())
        # Test connection
        balance = ex.fetch_balance()
        api_keys[data.exchange.lower()] = data.dict()
        
        # Safe balance extraction
        usdt_data = balance.get('USDT') or {}
        usdt_free = usdt_data.get('free', 0) if isinstance(usdt_data, dict) else 0
        
        return {
            "status": "success",
            "exchange": data.exchange,
            "message": "Биржа успешно подключена",
            "usdt_balance": usdt_free or 0
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/balance/{exchange}")
async def get_balance(exchange: str):
    if exchange.lower() not in api_keys:
        raise HTTPException(status_code=400, detail="Биржа не подключена")
    try:
        ex = get_exchange(exchange, api_keys[exchange.lower()])
        balance = ex.fetch_balance()
        return {
            "exchange": exchange,
            "USDT": balance.get('USDT', {}),
            "total": balance.get('total', {})
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/order")
async def place_order(order: OrderRequest):
    if order.exchange.lower() not in api_keys:
        raise HTTPException(status_code=400, detail="Биржа не подключена")
    try:
        ex = get_exchange(order.exchange, api_keys[order.exchange.lower()])
        
        if order.leverage:
            try:
                ex.set_leverage(order.leverage, order.symbol)
            except:
                pass
        
        params = {}
        result = ex.create_order(
            symbol=order.symbol,
            type=order.type,
            side=order.side,
            amount=order.amount,
            price=order.price,
            params=params
        )
        return {"status": "success", "order": result}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/balances")
async def get_all_balances():
    """Балансы по всем подключённым биржам"""
    result = {}
    for ex_name, keys in api_keys.items():
        try:
            ex = get_exchange(ex_name, keys)
            balance = ex.fetch_balance()
            usdt = balance.get('USDT') or {}
            if not isinstance(usdt, dict):
                usdt = {}
            result[ex_name] = {
                "free": usdt.get('free', 0) or 0,
                "used": usdt.get('used', 0) or 0,
                "total": usdt.get('total', 0) or 0
            }
        except Exception as e:
            result[ex_name] = {"error": str(e)}
    return result

@app.get("/api/positions/{exchange}")
async def get_positions(exchange: str):
    """Открытые позиции на бирже"""
    if exchange.lower() not in api_keys:
        raise HTTPException(status_code=400, detail="Биржа не подключена")
    try:
        ex = get_exchange(exchange, api_keys[exchange.lower()])
        positions = ex.fetch_positions()
        # Фильтруем только открытые
        open_pos = [p for p in positions if float(p.get('contracts', 0) or 0) != 0]
        return {"exchange": exchange, "positions": open_pos}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/spread")
async def get_real_spread(long_ex: str, short_ex: str, symbol: str):
    """Реальный спред между двумя биржами"""
    try:
        # Публичные данные (ключи не обязательны)
        long_class = getattr(ccxt, long_ex.lower())
        short_class = getattr(ccxt, short_ex.lower())
        
        long_exch = long_class({'enableRateLimit': True, 'options': {'defaultType': 'future'}})
        short_exch = short_class({'enableRateLimit': True, 'options': {'defaultType': 'future'}})
        
        long_ticker = long_exch.fetch_ticker(symbol)
        short_ticker = short_exch.fetch_ticker(symbol)
        
        long_price = long_ticker.get('last') or long_ticker.get('close')
        short_price = short_ticker.get('last') or short_ticker.get('close')
        
        if not long_price or not short_price:
            raise HTTPException(status_code=400, detail="Не удалось получить цены")
        
        spread = ((short_price - long_price) / long_price) * 100
        
        return {
            "symbol": symbol,
            "long_exchange": long_ex,
            "long_price": long_price,
            "short_exchange": short_ex,
            "short_price": short_price,
            "spread_percent": round(spread, 4)
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/arbitrage")
async def open_arbitrage(long_ex: str, short_ex: str, symbol: str, amount_usdt: float, leverage: int = 1):
    """Открыть арбитраж: лонг на одной бирже + шорт на другой"""
    if long_ex.lower() not in api_keys or short_ex.lower() not in api_keys:
        raise HTTPException(status_code=400, detail="Обе биржи должны быть подключены")
    
    try:
        long_exchange = get_exchange(long_ex, api_keys[long_ex.lower()])
        short_exchange = get_exchange(short_ex, api_keys[short_ex.lower()])
        
        # Получаем цены
        long_ticker = long_exchange.fetch_ticker(symbol)
        short_ticker = short_exchange.fetch_ticker(symbol)
        long_price = long_ticker['last']
        short_price = short_ticker['last']
        
        # Используем среднюю цену для одинакового объёма на обеих биржах
        avg_price = (float(long_price) + float(short_price)) / 2
        qty = amount_usdt / avg_price
        
        # Округляем
        if 'BTC' in symbol:
            qty = round(qty, 4)
        elif 'ETH' in symbol:
            qty = round(qty, 3)
        else:
            qty = round(qty, 2)
        
        # Проверка минимума
        if qty * avg_price < 10:
            raise HTTPException(status_code=400, detail="Сумма слишком маленькая. Минимум $10")
        
        results = {}
        
        # Параметры для разных бирж
        def get_order_params(exchange_name, side):
            params = {}
            name = exchange_name.lower()
            # BingX и некоторые другие требуют positionSide в hedge mode
            if name in ['bingx', 'binance']:
                params['positionSide'] = 'LONG' if side == 'buy' else 'SHORT'
            return params
        
        # Лонг
        try:
            if leverage > 1:
                try:
                    long_exchange.set_leverage(leverage, symbol)
                except:
                    pass
            long_params = get_order_params(long_ex, 'buy')
            long_order = long_exchange.create_order(symbol, 'market', 'buy', qty, params=long_params)
            results['long'] = {"status": "ok", "order_id": long_order.get('id')}
        except Exception as e:
            results['long'] = {"status": "error", "error": str(e)}
        
        # Шорт
        try:
            if leverage > 1:
                try:
                    short_exchange.set_leverage(leverage, symbol)
                except:
                    pass
            short_params = get_order_params(short_ex, 'sell')
            short_order = short_exchange.create_order(symbol, 'market', 'sell', qty, params=short_params)
            results['short'] = {"status": "ok", "order_id": short_order.get('id')}
        except Exception as e:
            results['short'] = {"status": "error", "error": str(e)}
        
        return {
            "symbol": symbol,
            "amount_usdt": amount_usdt,
            "qty": round(qty, 6),
            "results": results
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/")
async def root():
    return {"message": "ArbFut Backend работает", "docs": "/docs"}
