"""Unified Exchange API — Phase 6.5.

Abstracts Bybit, Binance, OKX behind a single interface.
Feature flag: BYBIT_EXCHANGE=bybit|binance|okx (default: bybit)

Architecture:
  ExchangeAdapter (ABC)
    ├── BybitAdapter   — wraps existing api.py
    ├── BinanceAdapter — Binance Futures REST API
    └── OKXAdapter     — OKX Futures REST API

Used by: main_async.py, auto_entry.py, auto_short.py, auto_sl.py, auto_tp.py
"""

import hashlib
import hmac
import json
import os
import time
from abc import ABC, abstractmethod

import httpx

# ── Feature flag ──
EXCHANGE = os.environ.get('BYBIT_EXCHANGE', 'bybit').lower()

# ── Base Adapter ──

class ExchangeAdapter(ABC):
    """Unified interface for any futures exchange."""

    name: str = "unknown"

    @abstractmethod
    def get_tickers(self) -> list[dict]:
        """All linear futures tickers with 24h data."""
        ...

    @abstractmethod
    def get_klines(self, symbol: str, interval: str = "D", limit: int = 10) -> list[dict]:
        """OHLCV candles. Returns list of {open, high, low, close, volume}."""
        ...

    @abstractmethod
    def get_positions(self) -> dict[str, dict]:
        """Open positions: {symbol: {entry, mark, side, size, leverage, sl, tp}}."""
        ...

    @abstractmethod
    def place_order(self, symbol: str, side: str, qty: float,
                    order_type: str = "Market", price: float | None = None,
                    reduce_only: bool = False) -> dict:
        """Place order. Returns {order_id, status}."""
        ...

    @abstractmethod
    def set_trading_stop(self, symbol: str, side: str, sl: float | None = None, tp: float | None = None) -> dict:
        """Set SL/TP for position."""
        ...

    @abstractmethod
    def get_balance(self) -> dict:
        """Account balance {total, available, unrealized_pnl}."""
        ...

    @abstractmethod
    def get_bb(self, symbol: str, interval: str = "D", period: int = 20, std: float = 2.0) -> dict:
        """Bollinger Bands: {upper, middle, lower, bb_pos, bb_width}."""
        ...


# ── Utility: compute BB from klines ──

def _compute_bb(closes: list[float], period: int = 20, std: float = 2.0) -> dict:
    """Compute Bollinger Bands from close prices. Returns {upper, middle, lower, bb_pos, bb_width}."""
    if len(closes) < period:
        return {}
    window = closes[-period:]
    middle = sum(window) / len(window)
    variance = sum((x - middle) ** 2 for x in window) / len(window)
    stdev = variance ** 0.5
    upper = middle + std * stdev
    lower = middle - std * stdev
    last = closes[-1]
    bb_pos = (last - lower) / (upper - lower) * 100 if upper != lower else 50
    bb_width = (upper - lower) / middle * 100 if middle > 0 else 0
    return {"upper": upper, "middle": middle, "lower": lower, "bb_pos": bb_pos, "bb_width": bb_width}


# ═══════════════════════════════════════════
# Bybit Adapter
# ═══════════════════════════════════════════

class BybitAdapter(ExchangeAdapter):
    """Wraps existing bybit-ws api.py. Production adapter."""

    name = "bybit"

    def _import_bybit(self):
        """Import bybit helper — works both as package and standalone."""
        try:
            from .api import bybit as b
            from .api import fetch_positions as fp
        except ImportError:
            from api import bybit as b
            from api import fetch_positions as fp
        return b, fp

    def get_tickers(self) -> list[dict]:
        """Снимок всех linear-тикеров Bybit одним запросом.

        Отправляет `GET /v5/market/tickers?category=linear` через `api.bybit`.
        Возвращает сырой список Bybit как есть — поля не переименовываются.
        При пустом ответе (`r` falsy) возвращается пустой список, а не ошибка.
        """
        b, _ = self._import_bybit()
        r = b('GET', '/v5/market/tickers?category=linear')
        return r.get('result', {}).get('list', []) if r else []

    def get_klines(self, symbol: str, interval: str = "D", limit: int = 10) -> list[dict]:
        """Свечи Bybit, перевёрнутые в хронологический порядок.

        Bybit отдаёт свечи новыми-первыми, код делает `reversed(candles)`, поэтому
        последний элемент списка — самая свежая свеча. Поле `turnover` (c[6]) отбрасывается.
        При `retCode != 0` или пустом ответе возвращается `[]`. Побочных эффектов нет.
        """
        b, _ = self._import_bybit()
        r = b('GET', f'/v5/market/kline?category=linear&symbol={symbol}&interval={interval}&limit={limit}')
        if not r or r.get('retCode') != 0:
            return []
        candles = r['result'].get('list', [])
        # Bybit returns [ts, open, high, low, close, volume, turnover] — newest first
        return [
            {"open": float(c[1]), "high": float(c[2]), "low": float(c[3]),
             "close": float(c[4]), "volume": float(c[5])}
            for c in reversed(candles)  # oldest first
        ]

    def get_positions(self) -> dict[str, dict]:
        """Открытые позиции Bybit через `api.fetch_positions`.

        Делегирует в `fetch_positions()` без преобразований — формат словаря
        `{symbol: {...}}` задаётся тем модулем, а не адаптером. Побочных эффектов нет.
        """
        _, fp = self._import_bybit()
        return fp()

    def place_order(self, symbol: str, side: str, qty: float,
                    order_type: str = "Market", price: float | None = None,
                    reduce_only: bool = False) -> dict:
        """Выставляет ордер на Bybit — РЕАЛЬНАЯ отправка заявки на биржу.

        Фактический вызов: `r = b('POST', '/v5/order/create', body)`.
        Возвращает `{'order_id': ..., 'status': 'ok'|'error'}`, но контракт с особенностями:
        `order_id` извлекается ДО проверки `retCode` (`r.get('result', {}).get('orderId')`),
        поэтому при ошибке биржи там может быть `None`, а `retMsg` не возвращается вовсе;
        guard `r and` мёртв для `None` — при `r=None` будет `AttributeError`, а не
        `status: 'error'`. `price=0` трактуется как отсутствие цены (falsy) и в тело не
        попадает. `timeInForce='IOC'` проставляется для всех типов, кроме `Limit` (там `GTC`).
        """
        b, _ = self._import_bybit()
        body = {
            'category': 'linear', 'symbol': symbol, 'side': side,
            'orderType': order_type, 'qty': str(qty),
            'timeInForce': 'GTC' if order_type == 'Limit' else 'IOC',
        }
        if price and order_type == 'Limit':
            body['price'] = str(price)
        if reduce_only:
            body['reduceOnly'] = True
        r = b('POST', '/v5/order/create', body)
        return {'order_id': r.get('result', {}).get('orderId'), 'status': 'ok' if r and r.get('retCode') == 0 else 'error'}

    def set_trading_stop(self, symbol: str, side: str, sl: float | None = None, tp: float | None = None) -> dict:
        """Ставит SL/TP позиции — меняет защитные ордера на бирже.

        Перед запросом читает позицию (`fp()`) ради `positionIdx`. Фактические строки тела:
        `body['stopLoss'] = str(sl)` и `body['takeProfit'] = str(tp)`, триггер обоих —
        `MarkPrice`. `sl`/`tp` равные 0 или `None` в тело не попадают (falsy) и НЕ снимают
        уже стоящий стоп. Отправляет `POST /v5/position/trading-stop`, возвращает только
        `{'status': 'ok'|'error'}` без текста ошибки биржи.
        """
        b, fp = self._import_bybit()
        pos = fp().get(symbol, {})
        body = {'category': 'linear', 'symbol': symbol, 'positionIdx': pos.get('positionIdx', 0)}
        if sl:
            body['stopLoss'] = str(sl)
            body['slTriggerBy'] = 'MarkPrice'
        if tp:
            body['takeProfit'] = str(tp)
            body['tpTriggerBy'] = 'MarkPrice'
        r = b('POST', '/v5/position/trading-stop', body)
        return {'status': 'ok' if r and r.get('retCode') == 0 else 'error'}

    def get_balance(self) -> dict:
        """Баланс счёта UTA — уровень СЧЁТА, не монеты USDT.

        Читает `GET /v5/account/wallet-balance?accountType=UNIFIED` и берёт
        `totalWalletBalance`/`totalEquity`/`totalAvailableBalance` из первой записи списка.
        `unrealized_pnl` вычисляется как `equity - total`, а не берётся из отдельного поля;
        если `totalEquity` пуст, подставляется `total`. При `retCode != 0` возвращает `{}`.
        """
        b, _ = self._import_bybit()
        r = b('GET', '/v5/account/wallet-balance?accountType=UNIFIED')
        if not r or r.get('retCode') != 0:
            return {}
        # Уровень счёта, не монеты USDT: отрицательный USDT-баланс при живом
        # счёте давал total<0 (30.10.2026). unPnl = equity − wallet.
        acc = (r['result'].get('list') or [{}])[0]
        total = float(acc.get('totalWalletBalance') or 0)
        equity = float(acc.get('totalEquity') or total)
        return {
            'total': total,
            'available': float(acc.get('totalAvailableBalance') or 0),
            'unrealized_pnl': equity - total,
        }

    def get_bb(self, symbol: str, interval: str = "D", period: int = 20, std: float = 2.0) -> dict:
        """Полосы Боллинджера по свечам Bybit.

        Запрашивает `period + 5` свечей (запас), но в расчёт `_compute_bb()` идут только
        последние `period` закрытий. При отсутствии свечей возвращает `{}` — вызывающий
        код обязан это проверять. Побочных эффектов нет.
        """
        klines = self.get_klines(symbol, interval, limit=period + 5)
        if not klines:
            return {}
        closes = [k['close'] for k in klines]
        return _compute_bb(closes, period, std)


# ═══════════════════════════════════════════
# Binance Adapter
# ═══════════════════════════════════════════

class BinanceAdapter(ExchangeAdapter):
    """Binance Futures REST API (USDⓈ-M)."""

    name = "binance"
    BASE_URL = "https://fapi.binance.com"

    def __init__(self):
        self._client = httpx.Client(base_url=self.BASE_URL, timeout=15)
        self._key = os.environ.get('BINANCE_API_KEY', '')
        self._secret = os.environ.get('BINANCE_API_SECRET', '')

    def _sign(self, params: dict) -> dict:
        if not self._key:
            return params
        params['timestamp'] = int(time.time() * 1000)
        query = '&'.join(f'{k}={v}' for k, v in sorted(params.items()))
        params['signature'] = hmac.new(
            self._secret.encode(), query.encode(), hashlib.sha256
        ).hexdigest()
        return params

    def _get(self, path: str, params: dict | None = None, signed: bool = False) -> dict:
        params = params or {}
        if signed:
            params = self._sign(params)
        headers = {'X-MBX-APIKEY': self._key} if signed and self._key else {}
        r = self._client.get(path, params=params, headers=headers)
        return r.json() if r.status_code == 200 else {}

    def get_tickers(self) -> list[dict]:
        """Тикеры Binance Futures, отфильтрованные по суффиксу `USDT`.

        Читает `/fapi/v1/ticker/24hr` и пере-упаковывает поля в формате bybit-ws:
        `quoteVolume` → `turnover24h`, а `price24hPcnt` считается как
        `lastPrice / prevClosePrice - 1` (при `prevClosePrice <= 0` подставляется 0).
        `fundingRate` жёстко пишется строкой `'0'` — реальный funding не запрашивается.
        При не-списочном ответе возвращает `[]`. Побочных эффектов нет.
        """
        data = self._get('/fapi/v1/ticker/24hr')
        if not isinstance(data, list):
            return []
        return [
            {'symbol': t['symbol'], 'lastPrice': t['lastPrice'],
             'turnover24h': t.get('quoteVolume', '0'),
             'price24hPcnt': str((float(t['lastPrice']) / float(t['prevClosePrice']) - 1) if float(t.get('prevClosePrice', 1)) > 0 else 0),
             'fundingRate': '0'}
            for t in data if t['symbol'].endswith('USDT')
        ]

    def get_klines(self, symbol: str, interval: str = "D", limit: int = 10) -> list[dict]:
        """Свечи Binance Futures без фандинга и turnover.

        Интервал транслируется по таблице (`D`→`1d`, `W`→`1w`, `4h`,`1h`,`15m`,`5m`),
        неизвестное значение молча становится `1d`. Порядок Binance и так хронологический,
        поэтому `reversed()` не применяется (в отличие от Bybit/OKX). Возвращает `[]`,
        если ответ не список. Побочных эффектов нет.
        """
        binance_interval = {'D': '1d', 'W': '1w', '4h': '4h', '1h': '1h', '15m': '15m', '5m': '5m'}.get(interval, '1d')
        data = self._get('/fapi/v1/klines', {'symbol': symbol, 'interval': binance_interval, 'limit': limit})
        if not isinstance(data, list):
            return []
        return [
            {"open": float(c[1]), "high": float(c[2]), "low": float(c[3]),
             "close": float(c[4]), "volume": float(c[5])}
            for c in data
        ]

    def get_positions(self) -> dict[str, dict]:
        """Открытые позиции Binance Futures, только с ненулевым размером.

        Без API-ключа сразу возвращает `{}` (сетевой запрос не выполняется).
        Позиции с `abs(positionAmt) <= 0` пропускаются; сторона выводится из знака
        `positionAmt` (`>0` → `Buy`). `positionIdx` всегда `0`, `stopLoss`/`takeProfit`
        берутся из ответа и могут быть пустой строкой. Побочных эффектов нет.
        """
        if not self._key:
            return {}
        data = self._get('/fapi/v2/positionRisk', signed=True)
        if not isinstance(data, list):
            return {}
        result = {}
        for p in data:
            qty = abs(float(p.get('positionAmt', 0)))
            if qty <= 0:
                continue
            entry = float(p.get('entryPrice', 0))
            mark = float(p.get('markPrice', 0))
            side = 'Buy' if float(p.get('positionAmt', 0)) > 0 else 'Sell'
            result[p['symbol']] = {
                'symbol': p['symbol'], 'entry': entry, 'mark': mark,
                'side': side, 'size': qty,
                'leverage': float(p.get('leverage', 0)),
                'stopLoss': p.get('stopLoss', ''),
                'takeProfit': p.get('takeProfit', ''),
                'positionIdx': 0,
            }
        return result

    def place_order(self, symbol: str, side: str, qty: float,
                    order_type: str = "Market", price: float | None = None,
                    reduce_only: bool = False) -> dict:
        """Выставляет ордер на Binance Futures — РЕАЛЬНАЯ отправка заявки на биржу.

        Отправляет `POST /fapi/v1/order` с подписанными параметрами. Без API-ключа
        возвращает `{'status': 'error', 'reason': 'no API key'}` без сетевого вызова.
        `timeInForce='GTC'` ставится ТОЛЬКО для `Limit` и только при непустом `price`
        (здесь, в отличие от Bybit, IOC для Market не проставляется). Статус `ok`
        определяется наличием `orderId` в ответе; `retMsg`/текст ошибки не возвращается.
        """
        if not self._key:
            return {'status': 'error', 'reason': 'no API key'}
        params = {
            'symbol': symbol,
            'side': 'BUY' if side == 'Buy' else 'SELL',
            'type': order_type.upper(),
            'quantity': str(qty),
        }
        if order_type == 'Limit' and price:
            params['price'] = str(price)
            params['timeInForce'] = 'GTC'
        if reduce_only:
            params['reduceOnly'] = 'true'
        r = self._client.post('/fapi/v1/order', data=self._sign(params),
                              headers={'X-MBX-APIKEY': self._key})
        data = r.json() if r.status_code == 200 else {}
        return {'order_id': data.get('orderId'), 'status': 'ok' if data.get('orderId') else 'error'}

    def set_trading_stop(self, symbol: str, side: str, sl: float | None = None, tp: float | None = None) -> dict:
        """Ставит стоп-лосс позиции отдельным STOP_MARKET-ордером Binance.

        В отличие от Bybit/OKX, `tp` принимается в сигнатуре, но НЕ используется —
        тейк-профит этой функцией не выставляется. При `sl` отправляется `POST /fapi/v1/order`
        с `type='STOP_MARKET'`, `closePosition='true'`, `stopPrice=str(sl)` и стороной,
        противоположной входу. `sl=0`/`None` — запрос не отправляется, но статус всё равно
        `'ok'`. Без API-ключа возвращает `{'status': 'error'}`.
        """
        if not self._key:
            return {'status': 'error'}
        result = {'status': 'ok'}
        pos_side = 'LONG' if side == 'Buy' else 'SHORT'
        if sl:
            sl_side = 'SELL' if side == 'Buy' else 'BUY'
            params = self._sign({
                'symbol': symbol, 'side': sl_side, 'type': 'STOP_MARKET',
                'stopPrice': str(sl), 'closePosition': 'true',
                'positionSide': pos_side,
            })
            r = self._client.post('/fapi/v1/order', data=params, headers={'X-MBX-APIKEY': self._key})
            if r.status_code != 200:
                result['status'] = 'error'
        return result

    def get_balance(self) -> dict:
        """Баланс USDT-монеты на Binance Futures.

        Читает `/fapi/v2/balance` (signed) и выбирает запись `asset == 'USDT'`:
        `total` = `balance`, `available` = `availableBalance`, `unrealized_pnl` =
        `crossUnPnl`. В отличие от Bybit-ветки это баланс МОНЕТЫ, а не уровень счёта UTA.
        Без ключа или при не-списочном ответе возвращает `{}`.
        """
        if not self._key:
            return {}
        data = self._get('/fapi/v2/balance', signed=True)
        if not isinstance(data, list):
            return {}
        usdt = next((c for c in data if c['asset'] == 'USDT'), {})
        return {
            'total': float(usdt.get('balance', 0)),
            'available': float(usdt.get('availableBalance', 0)),
            'unrealized_pnl': float(usdt.get('crossUnPnl', 0)),
        }

    def get_bb(self, symbol: str, interval: str = "D", period: int = 20, std: float = 2.0) -> dict:
        """Полосы Боллинджера по свечам Binance.

        Берёт `period + 5` свечей и считает `_compute_bb()` по последним `period` закрытиям.
        При пустом списке свечей возвращает `{}`, поэтому вызывающий код обязан проверять
        результат. Побочных эффектов нет.
        """
        klines = self.get_klines(symbol, interval, limit=period + 5)
        if not klines:
            return {}
        closes = [k['close'] for k in klines]
        return _compute_bb(closes, period, std)


# ═══════════════════════════════════════════
# OKX Adapter
# ═══════════════════════════════════════════

class OKXAdapter(ExchangeAdapter):
    """OKX Futures REST API."""

    name = "okx"
    BASE_URL = "https://www.okx.com"

    def __init__(self):
        self._client = httpx.Client(base_url=self.BASE_URL, timeout=15)
        self._key = os.environ.get('OKX_API_KEY', '')
        self._secret = os.environ.get('OKX_API_SECRET', '')
        self._passphrase = os.environ.get('OKX_PASSPHRASE', '')

    def _sign(self, method: str, path: str, body: str = '') -> dict:
        if not self._key:
            return {}
        ts = str(int(time.time()))
        sign_str = ts + method + path + body
        sign = hmac.new(self._secret.encode(), sign_str.encode(), hashlib.sha256).digest()
        import base64
        sign = base64.b64encode(sign).decode()
        return {
            'OK-ACCESS-KEY': self._key,
            'OK-ACCESS-SIGN': sign,
            'OK-ACCESS-TIMESTAMP': ts,
            'OK-ACCESS-PASSPHRASE': self._passphrase,
            'Content-Type': 'application/json',
        }

    def get_tickers(self) -> list[dict]:
        """Тикеры USDT-свопов OKX в формате bybit-ws.

        Читает `/api/v5/market/tickers?instType=SWAP` и оставляет только `USDT-SWAP`,
        переименовывая `instId` в `symbol` (`BTC-USDT-SWAP` → `BTCUSDT`). `turnover24h`
        берётся из `volCcy24h`, `fundingRate` отдаётся как есть. Если `open24h` равен 0,
        в `price24hPcnt` попадёт `'0'` (falsy-ветка `and`), а не деление на ноль.
        При HTTP != 200 список пуст. Побочных эффектов нет.
        """
        r = self._client.get('/api/v5/market/tickers?instType=SWAP')
        data = r.json() if r.status_code == 200 else {}
        tickers = data.get('data', [])
        return [
            {'symbol': t['instId'].replace('-USDT-SWAP', 'USDT'),
             'lastPrice': t['last'], 'turnover24h': t.get('volCcy24h', '0'),
             'price24hPcnt': str(float(t.get('open24h', 1)) and float(t['last']) / float(t['open24h']) - 1),
             'fundingRate': t.get('fundingRate', '0')}
            for t in tickers if 'USDT-SWAP' in t.get('instId', '')
        ]

    def get_klines(self, symbol: str, interval: str = "D", limit: int = 10) -> list[dict]:
        """Свечи OKX, перевёрнутые в хронологический порядок.

        Интервал транслируется по таблице (`D`→`1D`, `W`→`1W`, `4h`→`4H`, …), неизвестный
        молча становится `1D`; `symbol` подменяется на `-USDT-SWAP`. OKX отдаёт свечи
        новыми-первыми, поэтому применяется `reversed(candles)`. Поле объёма в контрактах
        (c[6]) отбрасывается. При HTTP != 200 возвращает `[]`. Побочных эффектов нет.
        """
        okx_interval = {'D': '1D', 'W': '1W', '4h': '4H', '1h': '1H', '15m': '15m', '5m': '5m'}.get(interval, '1D')
        okx_symbol = symbol.replace('USDT', '-USDT-SWAP')
        r = self._client.get(f'/api/v5/market/candles?instId={okx_symbol}&bar={okx_interval}&limit={limit}')
        data = r.json() if r.status_code == 200 else {}
        candles = data.get('data', [])
        return [
            {"open": float(c[1]), "high": float(c[2]), "low": float(c[3]),
             "close": float(c[4]), "volume": float(c[5])}
            for c in reversed(candles)  # OKX returns newest first
        ]

    def get_positions(self) -> dict[str, dict]:
        """Открытые позиции OKX, только с ненулевым размером.

        Без API-ключа сразу возвращает `{}` без сетевого запроса. Позиции с
        `abs(pos) <= 0` пропускаются, `symbol` получается из `instId`. Сторона берётся
        из `posSide` (`long` → `Buy`, иначе `Sell`); `stopLoss`/`takeProfit` всегда
        пустые строки — OKX не отдаёт их в этом ответе. Побочных эффектов нет.
        """
        if not self._key:
            return {}
        r = self._client.get('/api/v5/account/positions?instType=SWAP',
                              headers=self._sign('GET', '/api/v5/account/positions?instType=SWAP'))
        data = r.json() if r.status_code == 200 else {}
        result = {}
        for p in data.get('data', []):
            qty = abs(float(p.get('pos', 0)))
            if qty <= 0:
                continue
            symbol = p['instId'].replace('-USDT-SWAP', 'USDT')
            result[symbol] = {
                'symbol': symbol, 'entry': float(p.get('avgPx', 0)),
                'mark': float(p.get('markPx', 0)),
                'side': 'Buy' if p.get('posSide') == 'long' else 'Sell',
                'size': qty, 'leverage': float(p.get('lever', 0)),
                'stopLoss': '', 'takeProfit': '', 'positionIdx': 0,
            }
        return result

    def place_order(self, symbol: str, side: str, qty: float,
                    order_type: str = "Market", price: float | None = None,
                    reduce_only: bool = False) -> dict:
        """Выставляет ордер на OKX — РЕАЛЬНАЯ отправка заявки на биржу.

        Отправляет `POST /api/v5/trade/order` (подпись HMAC от `json.dumps(body)`) с
        `tdMode='cross'`, `ordType=order_type.lower()` и `sz=str(qty)`. Без API-ключа
        возвращает `{'status': 'error', 'reason': 'no API key'}` без сетевого вызова.
        `reduce_only` принимается в сигнатуре, но в тело запроса НЕ попадает — флаг
        игнорируется. `price=0` не считается ценой (falsy). `order_id` извлекается из
        `data[0].ordId` до проверки `code`, поэтому при ошибке может быть `None`.
        """
        if not self._key:
            return {'status': 'error', 'reason': 'no API key'}
        okx_symbol = symbol.replace('USDT', '-USDT-SWAP')
        okx_side = 'buy' if side == 'Buy' else 'sell'
        body = {
            'instId': okx_symbol, 'tdMode': 'cross',
            'side': okx_side, 'ordType': order_type.lower(),
            'sz': str(qty),
        }
        if price and order_type == 'Limit':
            body['px'] = str(price)
        r = self._client.post('/api/v5/trade/order', json=body,
                               headers=self._sign('POST', '/api/v5/trade/order', json.dumps(body)))
        data = r.json() if r.status_code == 200 else {}
        return {'order_id': data.get('data', [{}])[0].get('ordId'), 'status': 'ok' if data.get('code') == '0' else 'error'}

    def set_trading_stop(self, symbol: str, side: str, sl: float | None = None, tp: float | None = None) -> dict:
        """Ставит SL/TP алго-ордером OKX — меняет защитные ордера на бирже.

        Отправляет `POST /api/v5/trade/order-algo` с `tdMode='cross'` и `posSide`,
        выведенным из `side`. При `sl` в тело идут `slTriggerPx=str(sl)` и `slOrdPx`,
        вычисленный от `sl` с зазором 1% (`sl*0.99` для Buy, `sl*1.01` для Sell);
        при `tp` — `tpTriggerPx` и `tpOrdPx` без зазора. `sl`/`tp` равные 0 или `None`
        в тело не попадают (falsy). Возвращает `{'status': 'ok'|'error'}` по `code == '0'`,
        текст ошибки биржи не возвращается. Без ключа — `{'status': 'error'}`.
        """
        if not self._key:
            return {'status': 'error'}
        okx_symbol = symbol.replace('USDT', '-USDT-SWAP')
        okx_side = 'long' if side == 'Buy' else 'short'
        body = {'instId': okx_symbol, 'tdMode': 'cross', 'posSide': okx_side}
        if sl:
            body['slTriggerPx'] = str(sl)
            body['slOrdPx'] = str(sl * 0.99 if side == 'Buy' else sl * 1.01)
        if tp:
            body['tpTriggerPx'] = str(tp)
            body['tpOrdPx'] = str(tp)
        r = self._client.post('/api/v5/trade/order-algo', json=body,
                               headers=self._sign('POST', '/api/v5/trade/order-algo', json.dumps(body)))
        data = r.json() if r.status_code == 200 else {}
        return {'status': 'ok' if data.get('code') == '0' else 'error'}

    def get_balance(self) -> dict:
        """Баланс USDT-монеты на OKX.

        Читает `/api/v5/account/balance` (signed), спускается в
        `data[0].details` и выбирает запись `ccy == 'USDT'`: `total` = `eq`,
        `available` = `availBal`, `unrealized_pnl` = `upl`. Это баланс МОНЕТЫ, а не
        уровень счёта UTA (как в Bybit-ветке). Без ключа возвращает `{}`.
        """
        if not self._key:
            return {}
        r = self._client.get('/api/v5/account/balance',
                              headers=self._sign('GET', '/api/v5/account/balance'))
        data = r.json() if r.status_code == 200 else {}
        details = data.get('data', [{}])[0].get('details', [])
        usdt = next((c for c in details if c['ccy'] == 'USDT'), {})
        return {
            'total': float(usdt.get('eq', 0)),
            'available': float(usdt.get('availBal', 0)),
            'unrealized_pnl': float(usdt.get('upl', 0)),
        }

    def get_bb(self, symbol: str, interval: str = "D", period: int = 20, std: float = 2.0) -> dict:
        """Полосы Боллинджера по свечам OKX.

        Берёт `period + 5` свечей и считает `_compute_bb()` по последним `period`
        закрытиям (уже перевёрнутым в хронологический порядок внутри `get_klines`).
        При пустом списке свечей возвращает `{}`. Побочных эффектов нет.
        """
        klines = self.get_klines(symbol, interval, limit=period + 5)
        if not klines:
            return {}
        closes = [k['close'] for k in klines]
        return _compute_bb(closes, period, std)


# ═══════════════════════════════════════════
# Factory
# ═══════════════════════════════════════════

_adapters = {
    'bybit': BybitAdapter,
    'binance': BinanceAdapter,
    'okx': OKXAdapter,
}

def get_exchange(name: str | None = None) -> ExchangeAdapter:
    """Get exchange adapter by name. Default from BYBIT_EXCHANGE env var."""
    name = name or EXCHANGE
    if name not in _adapters:
        raise ValueError(f"Unknown exchange: {name}. Use: {list(_adapters.keys())}")
    return _adapters[name]()


# Global instance (lazy)
_exchange: ExchangeAdapter | None = None

def exchange() -> ExchangeAdapter:
    """Get the configured exchange adapter (singleton)."""
    global _exchange
    if _exchange is None:
        _exchange = get_exchange()
    return _exchange
