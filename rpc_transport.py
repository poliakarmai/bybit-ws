"""Транспортный слой RPC bybit-ws: константы, ответы, REST-обёртки, BB-кеш.

Распил rpc.py: сюда ушло всё, что не является методом RPCHandler и не является
торговой логикой. Импортируется миксинами маршрутов.
"""

import json
import os
import threading
import time
import urllib.request
from collections import defaultdict
from pathlib import Path
from statistics import mean, stdev

from .alerts import add_alert, log_event
from .api import bybit as _bybit_api
from .rpc_state import rpc_state
from .state_db import db as _db

_BYBIT_KLINE_INTERVAL = {'4h': '240', '1h': '60', '15m': '15', '5m': '5', 'D': 'D', 'W': 'W'}

DATA_DIR = Path.home() / ".local" / "share" / "bybit-ws"
HOME = Path.home()

API_VERSION = "v1"

# Rate limiting: per-IP token bucket
_rate_limit_store = defaultdict(lambda: {"tokens": 60, "last": time.time()})
_idem_cache = {}  # Idempotency-Key → {ts, response}

# BB-кеш: {symbol: {data, ts}}. Дневные свечи — валидны 24ч.
_BB_CACHE = {}
_BB_CACHE_LOCK = threading.Lock()
_BB_CACHE_FILE = DATA_DIR / "bb_cache.json"


# ── RPC error codes (MONITOR.md §5) ─────────────────────────
ERROR_CODES = {
    400: 'bad_request',
    401: 'unauthorized',
    402: 'insufficient_margin',
    404: 'symbol_not_found',
    409: 'position_exists',
    422: 'invalid_qty',
    429: 'rate_limit',
    500: 'internal_error',
}


def _load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def _read_file(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return ""


def _json_response(handler, data, status=200):
    """Отправить JSON-ответ с api_version."""
    if isinstance(data, dict) and "api_version" not in data:
        data = {"api_version": API_VERSION, **data}
    body = json.dumps(data, ensure_ascii=False, default=str)
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Access-Control-Allow-Origin", "http://localhost, http://127.0.0.1")
    handler.send_header("Cache-Control", "no-cache")
    handler.end_headers()
    handler.wfile.write(body.encode())


def _error(handler, error: str, detail: str = "", status: int = 400, error_code: str | None = None):
    """Стандартный error-ответ с кодом ошибки.

    Args:
        handler: HTTP handler
        error: краткое описание
        detail: расширенная информация
        status: HTTP-статус
        error_code: код из ERROR_CODES (авто по status если не указан)
    """
    if error_code is None:
        error_code = ERROR_CODES.get(status, 'unknown_error')
    return _json_response(handler, {
        "error": error,
        "error_code": error_code,
        "detail": detail,
        "status": status,
    }, status)


def _api_call(method, path, body=None) -> dict:
    """Выполнить запрос к Bybit API через нативный модуль api.
    
    Замена subprocess(BYBIT_CLI) на прямые вызовы requests.
    """
    if body is not None and isinstance(body, str):
        body = json.loads(body)
    return _bybit_api(method, path, body)


def _get_position(symbol: str) -> dict | None:
    """Получить информацию о позиции по символу."""
    data = _bybit_api('GET',
                      f'/v5/position/list?category=linear&symbol={symbol}')
    if data.get('retCode') != 0:
        return None
    for p in data.get('result', {}).get('list', []):
        if float(p.get('size', 0)) > 0:
            return {
                'symbol': p['symbol'],
                'side': p['side'],
                'size': float(p['size']),
                'entry': float(p['avgPrice']),
                'mark': float(p['markPrice']),
                'positionIdx': int(p.get('positionIdx', 0)),
                'leverage': float(p.get('leverage', '1')),
            }
    return None


def _apply_manual_leverage(symbol, leverage):
    """Ручной вход: плечо ставим ТОЛЬКО если Алексей дал его явно.

    None → на биржу ничего не отправляем (никаких риск-капов и дефолтов из конфига:
    ручные сделки — его решения, а не наша стратегия).

    Returns:
        leverage как есть, либо None если не задано.
    """
    if leverage is None:
        return None
    data = _api_call('POST', '/v5/position/set-leverage', {
        'category': 'linear', 'symbol': symbol,
        'buyLeverage': str(leverage), 'sellLeverage': str(leverage),
    })
    if not isinstance(data, dict) or data.get('retCode') not in (0, 110043):
        err = data.get('retMsg', '?') if isinstance(data, dict) else 'no response'
        add_alert('LEVERAGE', f'⚠️ {symbol}: set-leverage {leverage}x не применился — {err}')
    return leverage


def _risk_limits():
    """Лимиты риска из YAML-конфига (`~/.config/bybit-ws/config.yaml`).

    Не из `DATA_DIR/config.json`: такого файла не существует, из-за чего /risk
    и MCP get_risk_status показывали дефолт 50 вместо конфижных 200.
    """
    try:
        from .config import Config
        return Config().risk
    except Exception:
        return {}


def _get_auth_token() -> str:
    """Получить RPC токен. Автогенерация при первом запуске (SQLite)."""
    try:
        from .config import Config
        cfg = Config()
        token = cfg.rpc.get('auth_token', '')
        if token and not token.startswith('${'):
            return token
    except Exception as e:
        log_event(f'⚠️ rpc: auth token from config: {type(e).__name__}: {e}')
    # Автогенерация: сохраняем в state.db/kv_store
    try:
        from .state_db import db
        token = db.get_kv('rpc_auth_token')
        if not token:
            import uuid
            token = str(uuid.uuid4())
            db.set_kv('rpc_auth_token', token)
        return token
    except Exception:
        import uuid
        return str(uuid.uuid4())


def _check_rate_limit(client_ip: str, max_per_min: int = 60) -> bool:
    """Проверить rate limit для IP. Возвращает True если запрос разрешён."""
    now = time.time()
    bucket = _rate_limit_store[client_ip]
    elapsed = now - bucket["last"]
    bucket["last"] = now
    # Восстановление токенов: 1 токен в секунду
    bucket["tokens"] = min(max_per_min, bucket["tokens"] + elapsed)
    if bucket["tokens"] >= 1:
        bucket["tokens"] -= 1
        return True
    return False


def _tick_size(price: float) -> float:
    """Определить шаг цены для округления."""
    if price < 1:
        return 0.0001
    elif price < 10:
        return 0.001
    elif price < 100:
        return 0.01
    elif price < 1000:
        return 0.1
    else:
        return 1.0


def _round_price(price: float) -> float:
    """Округлить цену до правильного тика."""
    tick = _tick_size(price)
    return round(round(price / tick) * tick, 8)


def _hedge_idx(side):
    """positionIdx для hedge-режима: Sell (шорт) = 2, Buy (лонг) = 1."""
    return 2 if side == 'Sell' else 1


def _load_bb_cache():
    global _BB_CACHE
    try:
        if _BB_CACHE_FILE.exists():
            _BB_CACHE = json.loads(_BB_CACHE_FILE.read_text())
    except Exception:
        _BB_CACHE = {}


def _save_bb_cache():
    try:
        _BB_CACHE_FILE.write_text(json.dumps(_BB_CACHE))
    except Exception as e:
        log_event(f'⚠️ rpc: BB cache save: {type(e).__name__}: {e}')


def verify_state_consistency() -> dict:
    """C3 fix: проверка консистентности состояния при старте.
    Возвращает {'ok': True} или {'ok': False, 'issues': [...]}."""
    issues = []

    # 1. SQLite state.db доступен и не повреждён
    try:
        conn = _db.conn
        conn.execute("SELECT COUNT(*) FROM kv_store").fetchone()
        wal_path = str(DATA_DIR / "state.db-wal")
        if os.path.exists(wal_path) and os.path.getsize(wal_path) > 100 * 1024 * 1024:
            issues.append("WAL file > 100MB — run PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception as e:
        issues.append(f"SQLite state.db error: {e}")

    # 2. BB-кеш JSON валиден
    try:
        if _BB_CACHE_FILE.exists():
            data = json.loads(_BB_CACHE_FILE.read_text())
            if not isinstance(data, dict):
                issues.append("bb_cache.json corrupted (not dict) — rebuilding")
                _BB_CACHE_FILE.unlink(missing_ok=True)
    except (json.JSONDecodeError, OSError) as e:
        issues.append(f"bb_cache.json corrupted ({e}) — rebuilding")
        _BB_CACHE_FILE.unlink(missing_ok=True)

    # 3. Нет расхождения между rpc_state и SQLite
    try:
        conn = _db.conn
        db_started = conn.execute("SELECT value FROM kv_store WHERE key='started_at'").fetchone()
        if db_started and abs(float(db_started[0]) - rpc_state["started_at"]) > 3600:
            issues.append("rpc_state.started_at diverged from SQLite — resetting")
            rpc_state["started_at"] = float(db_started[0])
    except Exception as e:
        issues.append(f"State divergence check failed: {e}")

    return {"ok": len(issues) == 0, "issues": issues}


def _get_bb_for_symbol(symbol: str, interval: str = 'D') -> dict | None:
    """Вычисляет BB(20,2) и RSI(14) для символа. Кеш 24ч, keyed по interval."""
    now = time.time()
    cache_key = f"{symbol}|{interval}"
    cached = _BB_CACHE.get(cache_key)
    if cached and (now - cached.get("ts", 0)) < 86400:  # 24h
        return cached["data"]

    try:
        url = (
            f"https://api.bybit.com/v5/market/kline?"
            f"category=linear&symbol={symbol}"
            f"&interval={_BYBIT_KLINE_INTERVAL.get(interval, interval)}&limit=50"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "bybit-ws-rpc/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = json.loads(resp.read())
        if raw.get("retCode") != 0:
            return None

        klines = raw["result"]["list"]
        klines.reverse()  # старые → новые
        closes = [float(k[4]) for k in klines]
        if len(closes) < 20:
            return None

        sma_20 = mean(closes[-20:])
        std_20 = stdev(closes[-20:]) if len(closes[-20:]) > 1 else 0.0
        upper = sma_20 + 2 * std_20
        lower = sma_20 - 2 * std_20
        bb_pct = (closes[-1] - lower) / (upper - lower) * 100 if upper != lower else 50.0

        # RSI(14)
        rsi_w = closes[-15:]
        gains = sum(max(rsi_w[j] - rsi_w[j-1], 0) for j in range(1, len(rsi_w)))
        losses = sum(max(rsi_w[j-1] - rsi_w[j], 0) for j in range(1, len(rsi_w)))
        rsi = 100 - (100 / (1 + gains / max(losses, 0.0001)))

        # down_days: количество дней снижения подряд
        down_days = 0
        for j in range(len(closes)-1, 0, -1):
            if closes[j] < closes[j-1]:
                down_days += 1
            else:
                break

        data = {
            "bb_sma": round(sma_20, 8),
            "bb_upper": round(upper, 8),
            "bb_lower": round(lower, 8),
            "bb_pct": round(bb_pct, 1),
            "bb_rsi": round(rsi, 0),
            "bb_down_days": down_days,
        }
        with _BB_CACHE_LOCK:
            _BB_CACHE[cache_key] = {"data": data, "ts": now}
        return data
    except Exception:
        return None


def _enrich_positions_with_bb(positions: list[dict]) -> list[dict]:
    """Добавляет BB% и RSI к каждой позиции."""
    _load_bb_cache()
    modified = False
    for p in positions:
        sym = p.get("symbol", "")
        if not sym:
            continue
        bb = _get_bb_for_symbol(sym)
        if bb:
            p["bb_pct"] = bb["bb_pct"]
            p["bb_rsi"] = bb["bb_rsi"]
            p["bb_sma"] = bb["bb_sma"]
            p["bb_upper"] = bb["bb_upper"]
            p["bb_lower"] = bb["bb_lower"]
            modified = True
    if modified:
        _save_bb_cache()
    return positions

