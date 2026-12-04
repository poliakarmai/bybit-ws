"""RPC-сервер bybit-ws — HTTP JSON API для дашборда и внешних потребителей.

Запускается как фоновый поток в main.py.
Порт: 8766 (рядом с дашбордом 8765).
Версия API: v1 (доступна через /v1/* и корневые алиасы).

Endpoints:
    GET  /rpc/all         — все данные одним запросом (позиции, ордера, алерты, метрики, трейды)
    GET  /rpc/dash/{all,risk,signals} — данные дашборда (Bearer, как все /rpc/*)
    GET  /rpc/positions   — открытые позиции
    GET  /rpc/orders      — активные ордера
    GET  /rpc/health      — статус монитора (alive, uptime, cycle_count)
    GET  /rpc/trades      — трейд-лог (trades.jsonl)
    GET  /rpc/alerts      — последние алерты
    GET  /rpc/metrics     — метрики (daily)
    GET  /rpc/signals     — LONG + SHORT сигналы (скоринг, кандидаты)
    GET  /rpc/config      — текущая конфигурация (без секретов)
    GET  /health          — алиас на /rpc/health
    GET  /positions       — алиас на /rpc/positions
    GET  /orders          — алиас на /rpc/orders
    GET  /metrics         — алиас на /rpc/metrics
    GET  /signals         — алиас на /rpc/signals
    GET  /config          — алиас на /rpc/config
    POST /scan            — запустить GridSignal-сканер
    POST /enter           — ручной вход в позицию
    POST /close           — закрыть позицию
    POST /reset-token     — сбросить RPC-токен (генерирует новый UUID)

Все ответы содержат api_version: "v1".
При ошибке: {"error": "...", "detail": "...", "api_version": "v1", "status": код}.
"""

import asyncio
import hmac
import json
import os
import threading
import time
import urllib.request
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from statistics import mean, stdev

from .alerts import add_alert, log_event
from .api import bybit as _bybit_api
from .state_db import db as _db

# ══════════════════════════════════════════════════
# WebSocket-сервер (aiohttp) для real-time дашборда
# ══════════════════════════════════════════════════
_ws_clients = set()
_ws_loop = None
_ws_data = None  # последний снепшот для новых клиентов

async def _ws_handler(request):
    """Обработчик WebSocket-подключений."""
    from aiohttp import web
    ws = web.WebSocketResponse(
        headers={
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET',
        }
    )
    await ws.prepare(request)
    _ws_clients.add(ws)
    try:
        if _ws_data:
            await ws.send_json(_ws_data)
        async for _ in ws:
            pass
    finally:
        _ws_clients.discard(ws)
    return ws

async def _ws_broadcast_async(data):
    """Рассылка JSON-данных всем подключённым клиентам."""
    global _ws_data, _ws_clients
    _ws_data = data
    dead = set()
    for ws in list(_ws_clients):
        try:
            await ws.send_json(data)
        except Exception:
            dead.add(ws)
    _ws_clients -= dead

def ws_broadcast(data):
    """Потокобезопасный вызов broadcast из синхронного кода."""
    if _ws_loop is None:
        return
    try:
        asyncio.run_coroutine_threadsafe(_ws_broadcast_async(data), _ws_loop)
    except Exception as e:
        log_event(f'⚠️ rpc: ws_broadcast from sync code: {type(e).__name__}: {e}')

def start_ws_server(port=8767, bind='127.0.0.1'):
    """Запустить WebSocket-сервер в фоновом потоке. Возвращает поток."""
    global _ws_loop
    _ws_loop = asyncio.new_event_loop()

    def _run():
        from aiohttp import web
        asyncio.set_event_loop(_ws_loop)
        app = web.Application()
        app.router.add_get('/ws', _ws_handler)
        runner = web.AppRunner(app)
        _ws_loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, host=bind, port=port)
        _ws_loop.run_until_complete(site.start())
        _ws_loop.run_forever()

    t = threading.Thread(target=_run, daemon=True, name='bybit-ws-server')
    t.start()
    return t

DATA_DIR = Path.home() / ".local" / "share" / "bybit-ws"
HOME = Path.home()

# Глобальное состояние (обновляется main-потоком)
rpc_state = {
    "alive": False,
    "started_at": time.time(),
    "cycle_count": 0,
    "last_cycle": 0.0,
    "cycle_duration": 0.0,
    "paused": False,
}


def _guard_paused(state: dict) -> str | None:
    """Причина отказа во входе, если торговля на паузе (kill switch / pause). None — можно входить."""
    if state.get("paused"):
        return "Trading paused (%s): new entries blocked. POST /resume to enable." % (
            state.get("paused_reason") or "manual pause")
    return None


# BB-кеш: {symbol: {data, ts}}. Дневные свечи — валидны 24ч.
_BB_CACHE = {}
_BB_CACHE_LOCK = threading.Lock()
_BB_CACHE_FILE = DATA_DIR / "bb_cache.json"


def _load_bb_cache():
    global _BB_CACHE
    try:
        if _BB_CACHE_FILE.exists():
            _BB_CACHE = json.loads(_BB_CACHE_FILE.read_text())
    except Exception:
        _BB_CACHE = {}
_BB_CACHE_LOCK = threading.Lock()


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


# Коды интервалов Bybit kline. Имена из API (/scan, MCP) — '4h','1h','15m','5m';
# биржа такие строки принимает с retCode 0, но отдаёт ПУСТОЙ список свечей →
# BB не считается → /scan на 4h/1h/15m/5m всегда возвращал [].
_BYBIT_KLINE_INTERVAL = {'4h': '240', '1h': '60', '15m': '15', '5m': '5', 'D': 'D', 'W': 'W'}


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

# Rate limiting: per-IP token bucket
_rate_limit_store = defaultdict(lambda: {"tokens": 60, "last": time.time()})
_idem_cache = {}  # Idempotency-Key → {ts, response}

API_VERSION = "v1"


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


class RPCHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # тихий режим

    _OLD_TOKENS = {}  # noqa: RUF012 — класс-кэш токенов
    _JWT_SECRET = None  # cached JWT secret
    _JWT_ALGORITHM = 'HS256'

    @classmethod
    def _get_jwt_secret(cls) -> str:
        if cls._JWT_SECRET is not None:
            return cls._JWT_SECRET
        from .config import Config
        cfg = Config()
        secret = getattr(cfg, 'rpc', None)
        if secret:
            secret = getattr(secret, 'jwt_secret', '')
            if secret and not secret.startswith('${'):
                cls._JWT_SECRET = secret
                return secret
        # Fallback: derive from auth token
        cls._JWT_SECRET = _get_auth_token() + '-jwt'
        return cls._JWT_SECRET

    @classmethod
    def _verify_jwt(cls, token: str) -> dict | None:
        """Verify JWT token. Returns payload dict or None if invalid."""
        try:
            import jwt as pyjwt
            secret = cls._get_jwt_secret()
            payload = pyjwt.decode(token, secret, algorithms=[cls._JWT_ALGORITHM])
            # Check expiry
            exp = payload.get('exp', 0)
            if exp and time.time() > exp:
                return None
            return payload
        except Exception:
            return None

    def _check_auth(self, require_emergency: bool = False) -> bool:
        """Проверить Bearer-токен (legacy UUID) или JWT. Если require_emergency=True — также X-Emergency-Auth."""
        auth = self.headers.get('Authorization', '')
        provided = auth.replace('Bearer ', '', 1) if auth.startswith('Bearer ') else ''
        if not provided:
            return False

        # Try JWT first
        jwt_payload = self._verify_jwt(provided)
        if jwt_payload is not None:
            return True

        # Legacy UUID token
        token = _get_auth_token()
        if not token:
            return False
        # .encode(): hmac.compare_digest(str, str) падает TypeError на не-ASCII,
        # а заголовок Authorization приходит от кого угодно — это был бы 500 вместо 401.
        if hmac.compare_digest(str(provided).encode('utf-8'), str(token).encode('utf-8')):
            pass  # ok
        elif provided and provided in self._OLD_TOKENS and time.time() < self._OLD_TOKENS[provided]:
            pass  # grace period
        else:
            return False
        if require_emergency:
            emergency = os.environ.get('EMERGENCY_TOKEN', '')
            if not emergency:
                log_event('⛔ require_emergency, но EMERGENCY_TOKEN не задан — аварийный эндпоинт отклонён (fail-closed)')
                return False
            if not hmac.compare_digest(
                    str(self.headers.get('X-Emergency-Auth', '')).encode('utf-8'),
                    str(emergency).encode('utf-8')):
                return False
        return True

    def _check_ip_rate(self) -> bool:
        """Проверить rate limit для IP клиента."""
        try:
            from .config import Config
            cfg = Config()
            max_per_min = cfg.rpc.get('rate_limit_per_min', 60)
        except Exception:
            max_per_min = 60
        client_ip = self.client_address[0]
        return _check_rate_limit(client_ip, max_per_min)

    # ── CORS preflight ──────────────────────────────────────────
    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "http://localhost, http://127.0.0.1")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    # ── GET ─────────────────────────────────────────────────────
    def do_GET(self):
        if not self._check_ip_rate():
            return _error(self, 'Rate limit exceeded', 'Too many requests', 429)

        path = self.path.rstrip("/") or "/"
        path = path.split("?")[0]  # strip query string

        # Публичный эндпоинт — только /health (дашборд и /rpc/* требуют Bearer)
        if path == "/health":
            return self._handle_health()

        if not self._check_auth():
            return _error(self, 'Unauthorized', 'Invalid or missing Bearer token', 401)

        # Алиасы (короткие пути). /metrics → Prometheus-формат (так и работало: первая
        # ветка выигрывала, остальные были недостижимы); JSON-метрики — /rpc/metrics.
        if path == "/metrics":
            return self._handle_metrics_prometheus()
        if path == "/positions":
            return self._handle_positions()
        if path == "/orders":
            return self._handle_orders()
        if path == "/risk":
            return self._handle_risk()
        if path == "/balance":
            return self._handle_balance()
        if path == "/signals":
            return self._handle_signals()
        if path == "/config":
            return self._handle_get_config()

        if path == "/rpc/all":
            self._handle_all()
        elif path == "/rpc/positions":
            self._handle_positions()
        elif path == "/rpc/orders":
            self._handle_orders()
        elif path == "/rpc/health":
            self._handle_health()
        elif path == "/rpc/trades":
            self._handle_trades()
        elif path == "/rpc/alerts":
            self._handle_alerts()
        elif path == "/rpc/metrics":
            self._handle_metrics()
        elif path == "/rpc/risk":
            self._handle_risk()
        elif path == "/rpc/signals":
            self._handle_signals()
        elif path == "/rpc/config":
            self._handle_get_config()
        elif path == "/rpc/paths":
            self._handle_paths()
        elif path == "/rpc/dash/all":
            self._handle_all()
        elif path == "/rpc/dash/risk":
            self._handle_risk()
        elif path == "/rpc/dash/signals":
            self._handle_signals()
        elif path == "/dashboard":
            self._handle_dashboard()
        elif path == "/rpc/ab_test_report":
            self._handle_ab_test_report()
        elif path == "/rpc/ab_status":
            self._handle_ab_status()
        elif path == "/rpc/ml_toggle":
            self._handle_ml_toggle()
        elif path == "/rpc/symbol_stats":
            self._handle_symbol_stats()
        elif path == "/rpc/risk_full":
            self._handle_risk_full()
        elif path == "/rpc/circuit_breaker":
            self._handle_circuit_breaker()
        elif path == "/rpc/analyze_history":
            self._handle_analyze_history()
        elif path == "/rpc" or path == "/":
            self._handle_index()
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"error":"not found","api_version":"v1"}')

    # ── POST ────────────────────────────────────────────────────
    def do_POST(self):
        if not self._check_ip_rate():
            return _error(self, 'Rate limit exceeded', 'Too many requests', 429)
        if not self._check_auth():
            return _error(self, 'Unauthorized', 'Invalid or missing Bearer token', 401)

        path = self.path.rstrip("/") or "/"

        # Читаем тело запроса
        content_length = int(self.headers.get('Content-Length', 0))
        body_raw = self.rfile.read(content_length) if content_length > 0 else b''

        try:
            body = json.loads(body_raw) if body_raw else {}
        except json.JSONDecodeError:
            return _error(self, 'Invalid JSON body', '', 400)

        if path == "/scan":
            self._handle_scan(body)
        elif path == "/enter":
            self._handle_enter(body)
        elif path == "/close":
            self._handle_close(body)
        elif path == "/calc_qty":
            self._handle_calc_qty(body)
        elif path == "/move_sl":
            self._handle_move_sl(body)
        elif path == "/emergency_close":
            if not self._check_auth(require_emergency=True):
                return _error(self, 'Unauthorized', 'Bearer + X-Emergency-Auth required', 401)
            self._handle_emergency_close()
        elif path == "/kill_switch":
            if not self._check_auth(require_emergency=True):
                return _error(self, 'Unauthorized', 'Bearer + X-Emergency-Auth required', 401)
            self._handle_kill_switch()
        elif path == "/reload-config":
            self._handle_reload_config()
        elif path == "/pause":
            self._handle_pause()
        elif path == "/resume":
            self._handle_resume()
        elif path == "/logs":
            self._handle_logs(body)
        elif path == "/reset-token":
            self._handle_reset_token(body)
        elif path == "/set-tp":
            self._handle_set_tp(body)
        elif path == "/generate-jwt":
            self._handle_generate_jwt(body)
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"error":"not found","api_version":"v1"}')

    # ═══════════════════════════════════════════════════════════════
    # GET handlers
    # ═══════════════════════════════════════════════════════════════

    def _handle_index(self):
        _json_response(self, {
            "service": "bybit-ws-rpc",
            "api_version": API_VERSION,
            "endpoints": [
                "/rpc/all", "/rpc/positions", "/rpc/orders",
                "/rpc/health", "/rpc/trades", "/rpc/alerts", "/rpc/metrics", "/rpc/risk",
                "/rpc/signals", "/rpc/config", "/rpc/paths", "/rpc/ab_test_report", "/rpc/ab_status",
                "/rpc/risk_full", "/rpc/circuit_breaker",
                "/health", "/positions", "/orders", "/metrics", "/risk", "/signals", "/config",
                "POST /scan", "POST /enter", "POST /close", "POST /calc_qty", "POST /move_sl", "POST /reset-token",
                "POST /reload-config", "POST /pause", "POST /resume", "POST /logs",
            ]
        })

    def _handle_paths(self):
        """GET /rpc/paths — все пути установки bybit-ws для внешних агентов."""
        import os
        paths = {
            "state_db": os.path.expanduser("~/.local/share/bybit-ws/state.db"),
            "events_log": os.path.expanduser("~/.local/share/bybit-ws/events.log"),
            "alerts_log": os.path.expanduser("~/.local/share/bybit-ws/alerts.log"),
            "rpc_port": 8766,
            "rpc_host": "127.0.0.1",
            "repo": os.path.expanduser("~/bybit-ws"),
            "config_file": os.path.expanduser("~/.config/bybit-ws/config.yaml"),
            "service": "bybit-ws-async",
            "restart_command": "systemctl --user restart bybit-ws-async",
            "deploy_command": "bash ~/bybit-ws/deploy.sh",
            "venv": os.path.expanduser("~/bybit-ws/.venv"),
        }
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(paths, indent=2).encode())

    def _handle_ab_test_report(self):
        """GET /rpc/ab_test_report — отчёт A/B-тестирования ML Gate."""
        try:
            from .ab_test import get_report as _ab_report
            report = _ab_report()
            _json_response(self, report)
        except Exception as e:
            _error(self, 'AB test error', str(e), 500)

    def _handle_ab_status(self):
        """GET /rpc/ab_status — текущий статус A/B тестов стратегий."""
        try:
            from .ab_test import get_status as _ab_status
            status = _ab_status()
            _json_response(self, status)
        except Exception as e:
            _error(self, 'AB status error', str(e), 500)

    def _handle_ml_toggle(self):
        """GET /rpc/ml_toggle — статус ML-конвейера (включён/выключен).
        POST /rpc/ml_toggle?enable=0|1 — переключить (требует авторизации)."""
        import os
        if self.command == 'POST':
            length = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(length)) if length > 0 else {}
            enable = body.get('enable', None)
            # Также поддержка query-параметров
            if enable is None:
                from urllib.parse import parse_qs, urlparse
                qs = parse_qs(urlparse(self.path).query)
                enable = qs.get('enable', [None])[0]
            if enable is not None:
                new_val = '1' if str(enable) in ('1', 'true', 'True') else '0'
                os.environ['BYBIT_ML_ENABLED'] = new_val
                _json_response(self, {
                    'ml_enabled': new_val == '1',
                    'note': 'Перезапустите bybit-ws-async для применения',
                    'restart_cmd': 'systemctl --user restart bybit-ws-async'
                })
                return
        # GET — показать текущий статус
        from .auto_entry import ML_ENABLED as _ml
        _json_response(self, {'ml_enabled': _ml, 'env_var': 'BYBIT_ML_ENABLED'})

    # ═══ Фаза 6.7: Risk Manager RPC ═══


    def _handle_symbol_stats(self):
        """GET /rpc/symbol_stats — per-symbol PnL из trade_history."""
        import sqlite3
        db_path = DATA_DIR / "state.db"
        if not db_path.exists():
            _json_response(self, {"error": "no database"})
            return
        db = sqlite3.connect(str(db_path))
        cur = db.cursor()
        cur.execute("""
            SELECT symbol,
                   count(*) as cnt,
                   round(sum(pnl),2) as total_pnl,
                   round(avg(pnl),2) as avg_pnl,
                   round(sum(case when pnl>0 then 1 else 0 end)*100.0/count(*),1) as win_rate
            FROM trade_history
            GROUP BY symbol HAVING cnt>=2
            ORDER BY total_pnl DESC
        """)
        rows = []
        for row in cur.fetchall():
            rows.append({
                "symbol": row[0], "trades": row[1], "total_pnl": row[2],
                "avg_pnl": row[3], "win_rate": row[4]
            })
        db.close()
        _json_response(self, {"symbols": rows})

    def _handle_risk_full(self):
        """GET /rpc/risk_full — полный отчёт risk-менеджера:
        daily PnL, маржа, корреляции, circuit_breaker, max_positions."""
        try:
            from .risk_manager import get_risk_full
            report = get_risk_full()
            _json_response(self, report)
        except Exception as e:
            _error(self, 'Risk full error', str(e), 500)

    def _handle_circuit_breaker(self):
        """GET /rpc/circuit_breaker — статус + сброс.
        POST /rpc/circuit_breaker с {"action": "reset"} — ручной сброс."""
        try:
            from .risk_manager import (
                get_circuit_breaker_status,
                reset_circuit_breaker,
            )
            if self.command == 'POST':
                length = int(self.headers.get('Content-Length', 0))
                body = json.loads(self.rfile.read(length)) if length > 0 else {}
                action = body.get('action', '')
                if action == 'reset':
                    result = reset_circuit_breaker()
                    _json_response(self, result)
                    return
                # Также поддержка query-параметров
                from urllib.parse import parse_qs, urlparse
                qs = parse_qs(urlparse(self.path).query)
                action = qs.get('action', [''])[0]
                if action == 'reset':
                    result = reset_circuit_breaker()
                    _json_response(self, result)
                    return
                return _error(self, 'Invalid action', 'Use action=reset', 400)

            # GET — статус
            status = get_circuit_breaker_status()
            _json_response(self, status)
        except Exception as e:
            _error(self, 'Circuit breaker error', str(e), 500)

    def _handle_analyze_history(self):
        """GET /rpc/analyze_history — анализ торговой истории (Trade Journal)."""
        try:
            from .journal.adapter import load_from_sqlite
            result = load_from_sqlite()
            _json_response(self, result)
        except Exception as e:
            _error(self, 'Journal analysis error', str(e), 500)

    def _handle_get_config(self):
        """GET /rpc/config — текущая конфигурация без секретов."""
        try:
            from .config import get_config
            cfg = get_config()
            # Удаляем секреты
            safe = dict(cfg)
            if 'api' in safe:
                safe['api'] = dict(safe['api'])
                safe['api'].pop('key', None)
                safe['api'].pop('secret', None)
            if 'rpc' in safe and 'auth_token' in safe['rpc']:
                safe['rpc'] = dict(safe['rpc'])
                safe['rpc']['auth_token'] = '***' if safe['rpc']['auth_token'] else ''
            _json_response(self, safe)
        except Exception as e:
            _error(self, 'Config read error', str(e), 500)

    def _handle_all(self):
        """Все данные одним запросом — для дашборда (из SQLite SSOT)."""
        # Позиции из SQLite (SSOT), алерты/метрики из JSON (backup)
        positions_db = _db.get_positions()
        positions_raw = positions_db if positions_db else _load_json(DATA_DIR / "positions.json")
        orders_raw = _load_json(DATA_DIR / "orders.json")
        metrics = _load_json(DATA_DIR / "metrics.json")

        positions = []
        if isinstance(positions_raw, dict):
            for sym, p in positions_raw.items():
                if isinstance(p, dict):
                    p = dict(p)
                    p["symbol"] = sym
                positions.append(p)

        orders = []
        if isinstance(orders_raw, dict):
            for oid, o in orders_raw.items():
                if isinstance(o, dict):
                    o = dict(o)
                    if "symbol" not in o:
                        o["symbol"] = oid.split("_")[0] if "_" in oid else "???"
                orders.append(o)

        alerts = []
        af = DATA_DIR / "new_alerts.txt"
        if af.exists():
            for line in _read_file(af).split("\n"):
                line = line.strip()
                if line:
                    atype = "info"
                    if any(c in line for c in ["🛑", "⚠️", "🚀", "💸"]):
                        atype = "stop"
                    elif any(c in line for c in ["📌", "📈", "📉"]):
                        atype = "entry"
                    elif "🎯" in line:
                        atype = "tp"
                    alerts.append({"type": atype, "msg": line})

        trades = []
        tf = DATA_DIR / "trades.jsonl"
        if tf.exists():
            with open(tf) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            trades.append(json.loads(line))
                        except Exception as e:
                            import logging
                            logging.getLogger('bybit.rpc').warning(f'trade parse: {e}')

        _json_response(self, {
            "positions": positions,
            "orders": orders,
            "alerts": alerts,
            "metrics": metrics,
            "trades": trades,
            "monitor": {
                "alive": rpc_state["alive"],
                "uptime": int(time.time() - rpc_state["started_at"]),
                "cycle_count": rpc_state["cycle_count"],
                "paused": rpc_state["paused"],
            },
        })

    def _handle_positions(self):
        positions_db = _db.get_positions()
        positions = positions_db if positions_db else _load_json(DATA_DIR / "positions.json")
        result = []
        if isinstance(positions, dict):
            for sym, p in positions.items():
                if isinstance(p, dict):
                    p = dict(p)
                    p["symbol"] = sym
                result.append(p)
        result = _enrich_positions_with_bb(result)
        _json_response(self, result)

    def _handle_orders(self):
        orders_raw = _load_json(DATA_DIR / "orders.json")
        result = []
        if isinstance(orders_raw, dict):
            for oid, o in orders_raw.items():
                if isinstance(o, dict):
                    o = dict(o)
                    if "symbol" not in o:
                        o["symbol"] = oid.split("_")[0] if "_" in oid else "???"
                result.append(o)
        _json_response(self, result)

    def _handle_balance(self):
        """GET /balance — стоимость счёта (USD) для linear фьючерсов.

        Уровень СЧЁТА, не монеты USDT: в UTA USDT-баланс отрицательный, когда
        средства в других монетах (30.10.2026: coin −5.58 при equity $500).
        """
        try:
            data = _bybit_api('GET', '/v5/account/wallet-balance?accountType=UNIFIED')
            if data.get('retCode') != 0:
                return _error(self, 'Balance API error', data.get('retMsg', ''), 502)
            acc = (data.get('result', {}).get('list') or [{}])[0]
            balance = float(acc.get('totalWalletBalance') or 0)
            available = float(acc.get('totalAvailableBalance') or 0)
            equity = float(acc.get('totalEquity') or balance)
            _json_response(self, {
                'asset': 'USD',
                'balance': round(balance, 2),
                'available': round(available, 2),
                'equity': round(equity, 2),
            })
        except Exception as e:
            _error(self, 'Balance fetch failed', str(e), 500)

    def _handle_health(self):
        alive = False
        hf = DATA_DIR / "health.txt"
        if hf.exists():
            try:
                alive = time.time() - float(_read_file(hf)) < 180
            except Exception as e:
                import logging
                logging.getLogger('bybit.rpc').warning(f'health parse: {e}')

        # Торговая готовность (#6): пауза или circuit breaker → новые входы запрещены.
        # Импорт локальный: rpc тянет risk_manager лениво, как и остальные хендлеры.
        try:
            from .risk_manager import is_circuit_breaker_active
            cb_active = bool(is_circuit_breaker_active())
        except Exception:
            cb_active = False

        _json_response(self, {
            "status": "alive" if alive else "stale",
            "alive": alive,
            "uptime": int(time.time() - rpc_state["started_at"]),
            "cycle_count": rpc_state["cycle_count"],
            "last_cycle": rpc_state["last_cycle"],
            "cycle_duration": rpc_state["cycle_duration"],
            "paused": rpc_state["paused"],
            "circuit_breaker_active": cb_active,
            "trading_ready": not rpc_state["paused"] and not cb_active,
        })

    def _handle_dashboard(self):
        """Serve the web dashboard HTML."""
        import os as _os
        dash_file = _os.path.join(_os.path.dirname(_os.path.dirname(__file__)), "web", "dashboard.html")
        if not _os.path.exists(dash_file):
            _error(self, "Not found", "Dashboard file missing", 404)
            return
        with open(dash_file) as f:
            html = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(html.encode())

    def _handle_trades(self):
        trades = []
        tf = DATA_DIR / "trades.jsonl"
        if tf.exists():
            with open(tf) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            trades.append(json.loads(line))
                        except Exception as e:
                            import logging
                            logging.getLogger('bybit.rpc').warning(f'trade parse: {e}')

        limit = 100
        if "?limit=" in self.path:
            try:
                limit = int(self.path.split("limit=")[1].split("&")[0])
            except Exception as e:
                import logging
                logging.getLogger('bybit.rpc').warning(f'limit parse: {e}')

        _json_response(self, trades[-limit:])

    def _handle_alerts(self):
        alerts = []
        af = DATA_DIR / "new_alerts.txt"
        if af.exists():
            for line in _read_file(af).split("\n"):
                line = line.strip()
                if line:
                    alerts.append({"msg": line})
        _json_response(self, alerts[-30:])

    def _handle_metrics(self):
        metrics = _load_json(DATA_DIR / "metrics.json")
        _json_response(self, metrics)

    def _handle_metrics_prometheus(self):
        """GET /metrics — Prometheus-совместимый текстовый формат."""
        lines = []
        # Позиции
        positions = _db.get_positions() or _load_json(DATA_DIR / "positions.json")
        if isinstance(positions, dict):
            longs = sum(1 for p in positions.values() if p.get('side') == 'Buy')
            shorts = sum(1 for p in positions.values() if p.get('side') == 'Sell')
            total_upnl = sum(float(p.get('upnl', 0)) for p in positions.values())
            lines.append('# HELP bybit_ws_active_positions Current open positions')
            lines.append('# TYPE bybit_ws_active_positions gauge')
            lines.append(f'bybit_ws_active_positions{{side="long"}} {longs}')
            lines.append(f'bybit_ws_active_positions{{side="short"}} {shorts}')
            lines.append('# HELP bybit_ws_unrealized_pnl Unrealized PnL')
            lines.append('# TYPE bybit_ws_unrealized_pnl gauge')
            lines.append(f'bybit_ws_unrealized_pnl {total_upnl:.2f}')

        # Health
        lines.append('# HELP bybit_ws_uptime_seconds Monitor uptime')
        lines.append('# TYPE bybit_ws_uptime_seconds gauge')
        lines.append(f'bybit_ws_uptime_seconds {int(time.time() - rpc_state["started_at"])}')
        lines.append('# HELP bybit_ws_cycle_duration_seconds Last cycle duration')
        lines.append('# TYPE bybit_ws_cycle_duration_seconds gauge')
        lines.append(f'bybit_ws_cycle_duration_seconds {rpc_state["cycle_duration"]:.3f}')
        lines.append('# HELP bybit_ws_cycle_count Total cycles')
        lines.append('# TYPE bybit_ws_cycle_count counter')
        lines.append(f'bybit_ws_cycle_count {rpc_state["cycle_count"]}')

        # ── Entry Judge (LLM-вето): счётчики «с запуска» ──
        try:
            try:
                from .entry_judge import judge_stats
            except ImportError:
                from entry_judge import judge_stats
            js = judge_stats()
        except Exception:
            js = {}
        if js:
            lines.append('# HELP bybit_ws_judge_calls Entry judge invocations (post-skip)')
            lines.append('# TYPE bybit_ws_judge_calls counter')
            lines.append(f'bybit_ws_judge_calls {js.get("calls", 0)}')
            lines.append('# HELP bybit_ws_judge_verdicts_total Judge verdicts by verdict')
            lines.append('# TYPE bybit_ws_judge_verdicts_total counter')
            lines.append(f'bybit_ws_judge_verdicts_total{{verdict="pass"}} {js.get("pass", 0)}')
            lines.append(f'bybit_ws_judge_verdicts_total{{verdict="revise"}} {js.get("revise", 0)}')
            lines.append('# HELP bybit_ws_judge_errors_total Judge script errors and junk output')
            lines.append('# TYPE bybit_ws_judge_errors_total counter')
            lines.append(f'bybit_ws_judge_errors_total {js.get("errors", 0)}')
            lines.append('# HELP bybit_ws_judge_timeouts_total Judge timeouts')
            lines.append('# TYPE bybit_ws_judge_timeouts_total counter')
            lines.append(f'bybit_ws_judge_timeouts_total {js.get("timeouts", 0)}')
            lines.append('# HELP bybit_ws_judge_breaker_hits_total Times circuit breaker was open')
            lines.append('# TYPE bybit_ws_judge_breaker_hits_total counter')
            lines.append(f'bybit_ws_judge_breaker_hits_total {js.get("breaker_hits", 0)}')
            lines.append('# HELP bybit_ws_judge_fallback_open_total Degraded-mode entries (fail-open)')
            lines.append('# TYPE bybit_ws_judge_fallback_open_total counter')
            lines.append(f'bybit_ws_judge_fallback_open_total {js.get("fallback_open", 0)}')
            lines.append('# HELP bybit_ws_judge_cache_hits_total Verdict cache hits')
            lines.append('# TYPE bybit_ws_judge_cache_hits_total counter')
            lines.append(f'bybit_ws_judge_cache_hits_total {js.get("cache_hits", 0)}')
            lines.append('# HELP bybit_ws_judge_last_latency_ms Last judge call latency')
            lines.append('# TYPE bybit_ws_judge_last_latency_ms gauge')
            lines.append(f'bybit_ws_judge_last_latency_ms {js.get("last_latency_ms", 0.0)}')

        # Daily PnL
        metrics = _load_json(DATA_DIR / "metrics.json")
        today_key = None
        import datetime
        for k in sorted(metrics.keys(), reverse=True):
            if k.startswith("20") and len(k) >= 8:
                try:
                    d = datetime.datetime.strptime(k[:10], "%Y-%m-%d")  # noqa: DTZ007 — дата
                    if d.date() == datetime.datetime.now(datetime.UTC).date():
                        today_key = k
                        break
                except Exception as e:
                    log_event(f'⚠️ rpc: metrics date key parse (daily pnl): {type(e).__name__}: {e}')
        daily_pnl = metrics.get(today_key, {}).get("pnl_total", 0) if today_key else 0
        lines.append('# HELP bybit_ws_daily_pnl Daily realized PnL')
        lines.append('# TYPE bybit_ws_daily_pnl gauge')
        lines.append(f'bybit_ws_daily_pnl {daily_pnl:.2f}')

        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(('\n'.join(lines) + '\n').encode())

    def _handle_risk(self):
        """GET /rpc/risk — risk limits and current usage."""
        metrics = _load_json(DATA_DIR / "metrics.json")
        positions = _load_json(DATA_DIR / "positions.json")

        risk_cfg = _risk_limits()
        max_daily_loss = risk_cfg.get("max_daily_loss", 50)
        max_total_margin = risk_cfg.get("max_total_margin", 300)

        last_trade_date = None
        for date_key, entry in sorted(metrics.items(), reverse=True):
            if date_key.startswith("20") and len(date_key) >= 8:
                try:
                    import datetime
                    d = datetime.datetime.strptime(date_key[:10], "%Y-%m-%d")  # noqa: DTZ007 — дата
                    if d.date() == datetime.datetime.now(datetime.UTC).date():
                        last_trade_date = date_key
                        break
                except Exception as e:
                    log_event(f'⚠️ rpc: metrics date key parse (daily loss): {type(e).__name__}: {e}')

        daily_loss = metrics.get(last_trade_date, {}).get("pnl_total", 0) if last_trade_date else 0
        # Добавляем unrealized PnL из positions.json
        unrealized = sum(float(p.get("upnl", 0) or 0) for p in positions.values()) if positions else 0
        daily_loss = round(daily_loss + unrealized, 2)
        total_margin = sum(float(p.get("margin", 0) or p.get("positionIM", 0)) for p in positions.values())
        position_count = len(positions)

        blocked = daily_loss <= -max_daily_loss or total_margin >= max_total_margin
        reasons = []
        if daily_loss <= -max_daily_loss:
            reasons.append(f"daily_loss (${abs(daily_loss):.2f}) >= max_daily_loss (${max_daily_loss})")
        if total_margin >= max_total_margin:
            reasons.append(f"total_margin (${total_margin:.2f}) >= max_total_margin (${max_total_margin})")

        _json_response(self, {
            "blocked": blocked,
            "reasons": reasons,
            "daily_loss": round(daily_loss, 2),
            "max_daily_loss": max_daily_loss,
            "total_margin": round(total_margin, 2),
            "max_total_margin": max_total_margin,
            "position_count": position_count,
            "remaining_daily_loss": round(max_daily_loss - abs(daily_loss), 2),
            "remaining_margin": round(max_total_margin - total_margin, 2),
        })

    def _handle_signals(self):
        """GET /rpc/signals — сигналы из BB% позиций (мгновенно, без API)."""
        result = {"long": [], "short": []}

        try:
            positions_db = _db.get_positions()
            positions = positions_db if positions_db else _load_json(DATA_DIR / "positions.json")
            if not isinstance(positions, dict):
                positions = {}

            enriched = []
            for sym, p in positions.items():
                if not isinstance(p, dict):
                    continue
                p = dict(p)
                p["symbol"] = sym
                enriched.append(p)

            enriched = _enrich_positions_with_bb(enriched)

            for p in enriched:
                sym = p.get("symbol", "")
                side = p.get("side", "")
                bb_pct = p.get("bb_pct")
                rsi = p.get("bb_rsi")
                mark = p.get("mark")
                entry = p.get("entry")

                if bb_pct is None:
                    continue

                try:
                    bb_pct = float(bb_pct)
                    rsi = float(rsi) if rsi else None
                    mark = float(mark) if mark else 0
                    entry = float(entry) if entry else 0
                except (ValueError, TypeError):
                    continue

                signal = {
                    "symbol": sym,
                    "side": side,
                    "bb_pct": round(bb_pct, 1),
                    "rsi": round(rsi, 0) if rsi else None,
                    "mark": mark,
                    "entry": entry,
                }

                if side == "Buy" and bb_pct < 35:
                    score = round(max(0, (35 - bb_pct) * 0.3 + max(0, 40 - (rsi or 50)) * 0.1, 1))
                    signal["score"] = score
                    signal["signal"] = "LONG"
                    result["long"].append(signal)
                elif side == "Sell" and bb_pct > 65:
                    score = round(max(0, (bb_pct - 65) * 0.3 + max(0, (rsi or 50) - 60) * 0.1, 1))
                    signal["score"] = score
                    signal["signal"] = "SHORT"
                    result["short"].append(signal)

            result["long"].sort(key=lambda s: s["score"], reverse=True)
            result["short"].sort(key=lambda s: s["score"], reverse=True)

        except Exception as e:
            import logging
            logging.getLogger('bybit.rpc').warning(f'Signals error: {e}')

        _json_response(self, result)

    # ═══════════════════════════════════════════════════════════════
    # POST handlers
    # ═══════════════════════════════════════════════════════════════

    def _handle_scan(self, body: dict):
        """POST /scan — Bollinger Grid скан (WS-кеш + параллельный REST).

        Принимает: {"mode": "long|short", "limit": 5, "interval": "D",
                    "symbols": ["BTCUSDT"]}  # опционально: скан конкретных тикеров
        Возвращает: топ-N сигналов за ~5-10 секунд (даже при холодном кеше).

        Без ``symbols`` — как раньше: топ-50 по обороту. С ``symbols`` сканируются
        только запрошенные тикеры, и порог BB% не применяется (запросили конкретный
        тикер — отдаём его состояние даже вне зоны входа, score при этом честный).
        """
        import threading
        from concurrent.futures import ThreadPoolExecutor, as_completed

        mode = body.get('mode', 'long')
        if mode not in ('long', 'short'):
            return _error(self, 'Invalid mode', f'mode must be long/short, got {mode}', 400)

        interval = body.get('interval', 'D')
        if interval not in ('D', 'W', '4h', '1h', '15m', '5m'):
            return _error(self, 'Invalid interval', f'interval={interval}', 400)

        try:
            limit = int(body.get('limit', 5))
        except (ValueError, TypeError):
            return _error(self, 'Invalid limit', 'limit must be an integer', 400)
        if limit < 1 or limit > 20:
            return _error(self, 'Invalid limit', 'limit must be 1-20', 400)

        # Явный список тикеров (для /scan TICKER в ботах): иначе скан идёт по топ-50
        # оборота и запрошенного символа там может не быть вообще.
        symbols = body.get('symbols', body.get('symbol'))
        requested: list[str] = []
        if symbols:
            if isinstance(symbols, str):
                symbols = [symbols]
            if not isinstance(symbols, list):
                return _error(self, 'Invalid symbols', 'symbols must be a list of strings', 400)
            for raw_sym in symbols:
                sym = str(raw_sym).strip().upper()
                if not sym.endswith('USDT') or not sym.isalnum():
                    return _error(self, 'Invalid symbol', f'bad symbol: {raw_sym}',
                                  400, 'invalid_symbol')
                requested.append(sym)
            if len(requested) > 20:
                return _error(self, 'Too many symbols', 'symbols limit is 20', 400)

        try:
            from . import api
            from .ws_client import get_bb

            # Топ-50 тикеров по обороту (один REST-запрос)
            ticker_resp = api.bybit('GET', '/v5/market/tickers?category=linear')
            if ticker_resp.get('retCode') != 0:
                return _error(self, 'API error', ticker_resp.get('retMsg', '?'), 500)

            tickers = ticker_resp.get('result', {}).get('list', [])
            tickers.sort(key=lambda t: float(t.get('turnover24h', 0)), reverse=True)

            # Мемкоины и ETF/акции — НЕ крипта для скан-ботов. ETF-лист расширяемый.
            # Explicit-запрос (/scan SOXLUSDT) всё же разрешён — фильтруется только автоподбор.
            BLACKLIST = {'TRUMPUSDT', 'MELANIAUSDT', 'BONKUSDT', 'FLOKIUSDT', 'WIFUSDT'}
            ETF_SYMBOLS = {'SOXLUSDT', 'SNDKUSDT', 'KORUUSDT', 'SKHYNIXUSDT', 'MSTRUSDT',
                           'SOXSUSDT', 'MUUSDT', 'SKHYUSDT', 'TSLAUSDT', 'NVDAUSDT',
                           'XAUUSDT', 'XAGUSDT', 'AAPLUSDT', 'QQQUSDT', 'MSFTUSDT',
                           'AVGOUSDT', 'GOOGLUSDT', 'SPYUSDT', 'METAUSDT', 'MRVLUSDT',
                           'HOODUSDT', 'COINUSDT', 'TQQQUSDT', 'PLTRUSDT', 'AMZNUSDT',
                           'SNXXUSDT'}

            # Фаза 1: WS-кеш (мгновенно)
            if requested:
                wanted = set(requested)
                have = {t['symbol'] for t in tickers}
                tickers = [t for t in tickers if t['symbol'] in wanted]
                # Тикера может не быть в tickers (делистнут/другая категория) — пробуем напрямую.
                for sym in requested:
                    if sym not in have:
                        tickers.append({'symbol': sym, 'lastPrice': 0, 'turnover24h': 0})
            else:
                # автоподбор: исключить ETF/акции, чтобы пользователи видели крипту
                tickers = [t for t in tickers if t['symbol'] not in ETF_SYMBOLS]

            ws_hits = []
            rest_needed = []
            for t in tickers:
                sym = t['symbol']
                if not sym.endswith('USDT') or sym in BLACKLIST:
                    continue
                bb = get_bb(sym, interval)
                if bb is not None:
                    ws_hits.append((sym, bb, float(t.get('lastPrice', 0)), float(t.get('turnover24h', 0))))
                else:
                    rest_needed.append(sym)
                if not requested and len(ws_hits) + len(rest_needed) >= 50:
                    break

            # Фаза 2: параллельный REST для промахов (10 потоков)
            rest_results = {}
            if rest_needed:
                _load_bb_cache()
                lock = threading.Lock()
                def _fetch_one(sym):
                    bb = _get_bb_for_symbol(sym, interval)
                    with lock:
                        rest_results[sym] = bb
                    return sym

                with ThreadPoolExecutor(max_workers=10) as pool:
                    futures = {pool.submit(_fetch_one, s): s for s in rest_needed}
                    try:
                        for _ in as_completed(futures, timeout=45):
                            pass  # результаты в rest_results
                    except TimeoutError as e:
                        # Часть REST-фетчей не успела (холодный кеш). Раньше это летело в
                        # catch-all → HTTP 500, и потребители (бот) показывали «нет данных».
                        # Теперь отдаём то, что успели собрать.
                        log_event(f'⚠️ rpc: REST fetch timeout (partial results): {type(e).__name__}: {e}')

                _save_bb_cache()

            # Фаза 3: сборка
            candidates = []
            for sym, bb, mark, turnover in ws_hits:
                self._score_candidate(candidates, sym, bb, mark, mode, interval,
                                      turnover=turnover, force=bool(requested))
            ticker_map = {t["symbol"]: float(t.get("turnover24h", 0)) for t in tickers}
            for sym, bb in rest_results.items():
                if bb:
                    # Найти mark из tickers
                    mark = 0.0
                    for t in tickers:
                        if t['symbol'] == sym:
                            mark = float(t.get('lastPrice', 0))
                            break
                    self._score_candidate(candidates, sym, bb, mark, mode, interval,
                                          turnover=ticker_map.get(sym, 0), force=bool(requested))

            candidates.sort(key=lambda s: s['score'], reverse=True)
            _json_response(self, candidates[:limit])

        except Exception as e:
            import logging
            logging.getLogger('bybit.rpc').error(f'Scan error: {e}')
            return _error(self, 'Internal scan error', str(e)[:500], 500)

    def _score_candidate(self, candidates, sym, bb, mark, mode, interval, turnover=0.0,
                         force=False):
        """Добавить кандидата в список если проходит фильтр BB% (force=True — без фильтра)."""
        bb_pct = bb.get('bb_pct', 50)
        if not force:
            if mode == 'long' and bb_pct > 35:
                return
            if mode == 'short' and bb_pct < 65:
                return
        score = round(min(10.0, max(0, (35 - bb_pct) * 0.4) if mode == 'long'
                      else max(0, (bb_pct - 65) * 0.4)), 1)
        candidates.append({
            'symbol': sym,
            'side': 'Buy' if mode == 'long' else 'Sell',
            'score': score,
            'price': mark,
            'bb_pct': round(bb_pct, 1),
            'bb_pos': round(bb_pct, 1),
            'lower_bb': bb.get('bb_lower'),
            'upper_bb': bb.get('bb_upper'),
            'middle_bb': bb.get('bb_sma'),
            'down_days': bb.get('bb_down_days', 0),
            'turnover': turnover,
            'rsi': bb.get('bb_rsi'),
            'mode': mode.upper(),
            'interval': interval,
        })

    def _handle_enter(self, body: dict):
        """POST /enter — ручной вход в позицию.

        Принимает: {"symbol": "XRPUSDT", "side": "Buy|Sell", "qty": 10,
                      "sl": 0.50, "tp": 0.55, "confirm": true}
        Если confirm: true — исполнение. Если false — только превью.
        """
        # ── Пауза (kill switch / pause): новых входов нет, закрывать можно ──
        paused_reason = _guard_paused(rpc_state)
        if paused_reason:
            return _error(self, 'Trading paused', paused_reason, 409, 'paused')

        # ── Идемпотентность ──
        idem_key = self.headers.get('Idempotency-Key', '')
        if idem_key:
            cached = _idem_cache.get(idem_key)
            if cached and time.time() - cached['ts'] < 3600:
                return _json_response(self, cached['response'], 200)
        # ── Валидация ──
        symbol = body.get('symbol', '').strip().upper()
        if not symbol or not symbol.endswith('USDT'):
            return _error(self, 'Invalid symbol', 'symbol must be like XRPUSDT', 400, 'invalid_symbol')

        side = body.get('side', '').strip()
        if side not in ('Buy', 'Sell'):
            return _error(self, 'Invalid side', "side must be 'Buy' (LONG) or 'Sell' (SHORT)", 400, 'invalid_side')

        try:
            qty = float(body.get('qty', 0))
        except (ValueError, TypeError):
            return _error(self, 'Invalid qty', 'qty must be a number', 422, 'invalid_qty')

        if qty <= 0:
            return _error(self, 'Invalid qty', 'qty must be positive', 422, 'invalid_qty')

        sl = body.get('sl')
        if sl is not None:
            try:
                sl = float(sl)
            except (ValueError, TypeError):
                return _error(self, 'Invalid sl', 'sl must be a number', 400)

        tp = body.get('tp')
        if tp is not None:
            try:
                tp = float(tp)
            except (ValueError, TypeError):
                return _error(self, 'Invalid tp', 'tp must be a number', 400)

        # ── Плечо (ручной путь): только явное, без дефолтов из конфига ──
        leverage = body.get('leverage')
        if leverage is not None:
            try:
                leverage = int(leverage)
            except (ValueError, TypeError):
                return _error(self, 'Invalid leverage', 'leverage must be an integer', 400, 'invalid_leverage')
            if leverage < 1 or leverage > 100:
                return _error(self, 'Invalid leverage', 'Must be 1-100', 400, 'invalid_leverage')

        # ── Проверка существующей позиции ──
        existing = _get_position(symbol)
        if existing:
            return _error(self, 'Position already exists',
                          f'{symbol} already has an open {existing["side"]} position of size {existing["size"]}',
                          409, 'position_exists')

        # ── Подтверждение (двухэтапный вход) ──
        confirm = body.get('confirm', False)
        if not confirm:
            # Превью-режим: возвращаем что БУДЕТ сделано
            preview = {
                'symbol': symbol,
                'side': side,
                'qty': qty,
                'leverage': leverage,
                'sl': _round_price(sl) if sl else None,
                'tp': _round_price(tp) if tp else None,
                'confirm_required': True,
                'message': 'Send with confirm: true to execute',
            }
            return _json_response(self, preview)

        # ── Плечо Алексея → биржа (до ордера). Не задал — ничего не навязываем ──
        _apply_manual_leverage(symbol, leverage)

        # ── Размещение ордера ──
        # Валидация qty
        if not isinstance(qty, (int, float)) or qty <= 0:
            return _error(self, 'Invalid qty', 'qty must be a positive number')
        try:
            qty_int = int(qty)
            qty_str = str(qty_int) if qty == qty_int else str(qty)
        except (ValueError, TypeError):
            qty_str = str(qty)

        order_type = body.get('order_type', 'Market')
        limit_price = body.get('price')
        
        if order_type == 'Limit' and limit_price:
            # Limit order
            order_result = _api_call('POST', '/v5/order/create', {
                'category': 'linear',
                'symbol': symbol,
                'side': side,
                'orderType': 'Limit',
                'qty': qty_str,
                'price': str(limit_price),
                'timeInForce': 'GTC',
                'positionIdx': 0,
            })
            # Retry с hedge positionIdx (Sell=2, Buy=1)
            if order_result.get('retCode') != 0 and 'position idx' in order_result.get('retMsg', ''):
                order_result = _api_call('POST', '/v5/order/create', {
                    'category': 'linear',
                    'symbol': symbol,
                    'side': side,
                    'orderType': 'Limit',
                    'qty': qty_str,
                    'price': str(limit_price),
                    'timeInForce': 'GTC',
                    'positionIdx': _hedge_idx(side),
                })
        else:
            # Market order
            order_result = _api_call('POST', '/v5/order/create', {
                'category': 'linear',
                'symbol': symbol,
                'side': side,
                'orderType': 'Market',
                'qty': qty_str,
                'timeInForce': 'IOC',
                'positionIdx': 0,
            })
            # Retry с hedge positionIdx (Sell=2, Buy=1)
            if order_result.get('retCode') != 0 and 'position idx' in order_result.get('retMsg', ''):
                order_result = _api_call('POST', '/v5/order/create', {
                    'category': 'linear',
                    'symbol': symbol,
                    'side': side,
                    'orderType': 'Market',
                    'qty': qty_str,
                    'timeInForce': 'IOC',
                    'positionIdx': _hedge_idx(side),
                })

        if order_result.get('retCode') != 0:
            err_msg = order_result.get('retMsg', 'Unknown error')
            status = 400
            error_code = 'order_failed'
            if 'margin' in err_msg.lower() or 'balance' in err_msg.lower() or 'insufficient' in err_msg.lower():
                status = 402
                error_code = 'insufficient_margin'
                err_msg = f'Insufficient margin: {err_msg}'
            elif '110001' in err_msg:
                status = 422
                error_code = 'invalid_qty'
            elif 'symbol' in err_msg.lower() or 'not found' in err_msg.lower():
                status = 404
                error_code = 'symbol_not_found'
            return _error(self, 'Order failed', err_msg, status, error_code)

        order_id = order_result.get('result', {}).get('orderId', 'unknown')

        result = {
            'status': 'ok',
            'symbol': symbol,
            'side': side,
            'qty': qty,
            'order_id': order_id,
        }

        # ── Ожидание появления позиции (polling) ──
        pos = None
        for _ in range(6):  # до 3 секунд
            time.sleep(0.5)
            pos = _get_position(symbol)
            if pos is not None:
                break

        # ── Пометить как ручную: self-learn исключает, но SL/TP бот ставит сам.
        #    Плечо — фактическое (позиция уже видна), одним вызовом: второй вызов
        #    перезаписал бы note и auto_sltp=True. ──
        actual_lev = pos.get('leverage') if pos else None
        result['leverage'] = actual_lev if actual_lev is not None else leverage
        if leverage is not None:
            result['leverage_requested'] = leverage
        try:
            from .manual_positions import mark_manual_position
            from .state_db import db as _diag_db
            # BB/RSI из кеша скана (24ч) — иначе в trade_history у ручных входов NULL.
            _bb = _get_bb_for_symbol(symbol) or {}
            _reason = (body.get('reason') or 'manual').strip()[:100]
            mark_manual_position(symbol, side=side, note=_reason, auto_sltp=True,
                                 leverage=result['leverage'],
                                 bb_pct=_bb.get('bb_pct'), rsi=_bb.get('bb_rsi'),
                                 margin=pos.get('positionIM') if pos else None)
            # SL/TP «на память»: ручной TP — обычный limit-ордер, в снепшоте его нет,
            # а closed-pnl отдаёт stopLoss/takeProfit=null (exit_reason был по знаку PnL).
            if pos:
                _diag_db.save_position_sltp(symbol, side, sl, tp, entry=pos.get('entry'))
        except Exception as e:
            from .alerts import log_event
            log_event(f'⚠️ mark_manual_position failed for {symbol} {side}: {e}')

        # ── Размещение SL ──
        if sl is not None and sl > 0:
            if pos is None:
                result['sl'] = {'price': _round_price(sl), 'status': 'failed',
                                'detail': 'позиция не появилась за 3с — SL не поставлен'}
            else:
                # Use actual positionIdx (hedge-safe)
                actual_idx = pos.get('positionIdx', 0)
                sl_result = _api_call('POST', '/v5/position/trading-stop', {
                    'category': 'linear',
                    'symbol': symbol,
                    'positionIdx': actual_idx,
                    'stopLoss': str(_round_price(sl)),
                    'slTriggerBy': 'MarkPrice',
                })
                if sl_result.get('retCode') == 0:
                    result['sl'] = {'price': _round_price(sl), 'status': 'placed'}
                else:
                    result['sl'] = {
                        'price': _round_price(sl), 'status': 'failed',
                        'detail': sl_result.get('retMsg', '?')
                    }

        # ── Размещение TP ──
        if tp is not None and tp > 0:
            tp_side = 'Sell' if side == 'Buy' else 'Buy'
            if (side == 'Buy' and tp > sl) or (side == 'Sell' and tp < sl) or sl is None:
                tp_result = _api_call('POST', '/v5/order/create', {
                    'category': 'linear',
                    'symbol': symbol,
                    'side': tp_side,
                    'orderType': 'Limit',
                    'qty': qty_str,
                    'price': str(_round_price(tp)),
                    'positionIdx': pos.get('positionIdx', 0) if pos else 0,
                    'timeInForce': 'GTC',
                    'reduceOnly': True,
                })
                if tp_result.get('retCode') == 0:
                    result['tp'] = {'price': _round_price(tp), 'status': 'placed'}
                else:
                    result['tp'] = {
                        'price': _round_price(tp), 'status': 'failed',
                        'detail': tp_result.get('retMsg', '?')
                    }
            else:
                result['tp'] = {
                    'price': _round_price(tp), 'status': 'skipped',
                    'detail': 'TP price is on wrong side of SL — would be redundant'
                }

        # ── Алерт о входе ──
        direction = '📈 LONG' if side == 'Buy' else '📉 SHORT'
        add_alert('ENTRY', f'{direction} {symbol}: вход {qty} шт. по рынку, SL={_round_price(sl) if sl else "нет"}, TP={_round_price(tp) if tp else "нет"}')

        # ── Кэшировать для идемпотентности ──
        if idem_key:
            _idem_cache[idem_key] = {'ts': time.time(), 'response': result}

        return _json_response(self, result, 200)

    def _handle_calc_qty(self, body: dict):
        """POST /calc_qty — рассчитать размер позиции по % риска.

        Принимает: {symbol, risk_pct, leverage, entry?}
        Возвращает: {qty, min_qty, max_qty, entry_price, message}
        """
        symbol = body.get('symbol', '').strip().upper()
        if not symbol or not symbol.endswith('USDT'):
            return _error(self, 'Invalid symbol', 'symbol must be like XRPUSDT', 400)

        try:
            risk_pct = float(body.get('risk_pct', 5.0))
            leverage = int(body.get('leverage', 3))
        except (ValueError, TypeError):
            return _error(self, 'Invalid params', 'risk_pct and leverage must be numbers', 400)

        if risk_pct <= 0 or risk_pct > 100:
            return _error(self, 'Invalid risk_pct', 'Must be 1-100', 400)
        if leverage < 1 or leverage > 100:
            return _error(self, 'Invalid leverage', 'Must be 1-100', 400)

        # ── Баланс (уровень счёта, не монеты USDT) ──
        try:
            bal_data = _bybit_api('GET', '/v5/account/wallet-balance?accountType=UNIFIED')
            acc = (bal_data.get('result', {}).get('list') or [{}])[0]
            balance = float(acc.get('totalWalletBalance') or acc.get('totalEquity') or 0)
        except Exception:
            balance = 0

        if balance <= 0:
            return _error(self, 'No balance', 'Wallet balance is zero', 402)

        # ── Цена входа ──
        entry = body.get('entry')
        if not entry:
            ticker_data = _bybit_api('GET', f'/v5/market/tickers?category=linear&symbol={symbol}')
            tickers = ticker_data.get('result', {}).get('list', [])
            entry = float(tickers[0].get('lastPrice', 0)) if tickers else 0
        else:
            entry = float(entry)

        if entry <= 0:
            return _error(self, 'No price', 'Cannot determine entry price', 400)

        # ── Мин. лот ──
        try:
            info_data = _bybit_api('GET', f'/v5/market/instruments-info?category=linear&symbol={symbol}')
            instruments = info_data.get('result', {}).get('list', [])
            min_qty = float(instruments[0].get('lotSizeFilter', {}).get('minOrderQty', 1)) if instruments else 1
            qty_step = float(instruments[0].get('lotSizeFilter', {}).get('qtyStep', 1)) if instruments else 1
        except Exception:
            min_qty, qty_step = 1, 1

        # ── Расчёт ──
        risk_amount = balance * (risk_pct / 100)
        position_value = risk_amount * leverage
        qty = position_value / entry

        # Округление до шага лота
        qty = max(min_qty, round(qty / qty_step) * qty_step)
        qty = round(qty, 6)

        _json_response(self, {
            'symbol': symbol,
            'entry_price': round(entry, 6),
            'qty': qty,
            'min_qty': min_qty,
            'risk_amount': round(risk_amount, 2),
            'position_value': round(position_value, 2),
            'balance': round(balance, 2),
            'risk_pct': risk_pct,
            'leverage': leverage,
            'message': f'{risk_pct}% от ${balance:.0f} = ${risk_amount:.0f} ×{leverage} → {qty} {symbol}',
        })

    def _handle_close(self, body: dict):
        """POST /close — закрыть позицию рынком.

        Принимает: {"symbol": "XRPUSDT"}
        """
        symbol = body.get('symbol', '').strip().upper()
        if not symbol or not symbol.endswith('USDT'):
            return _error(self, 'Invalid symbol', 'symbol must be like XRPUSDT', 400)

        pos = _get_position(symbol)
        if not pos:
            return _error(self, 'No position',
                          f'No open position found for {symbol}', 404)

        close_side = 'Sell' if pos['side'] == 'Buy' else 'Buy'
        qty_str = str(int(pos['size'])) if pos['size'] == int(pos['size']) else str(pos['size'])

        close_result = _api_call('POST', '/v5/order/create', {
            'category': 'linear',
            'symbol': symbol,
            'side': close_side,
            'orderType': 'Market',
            'qty': qty_str,
            'positionIdx': pos['positionIdx'],
            'timeInForce': 'IOC',
            'reduceOnly': True,
        })

        if close_result.get('retCode') != 0:
            return _error(self, 'Close failed',
                          close_result.get('retMsg', 'Unknown error'), 400)

        order_id = close_result.get('result', {}).get('orderId', 'unknown')

        # ── Алерт о закрытии ──
        pnl = round((pos['mark'] - pos['entry']) * pos['size'] * (1 if pos['side'] == 'Buy' else -1), 2)
        # -- Фаза 5.3: запись исхода в A/B тест --
        try:
            from .ab_test import record_outcome_for_symbol
            record_outcome_for_symbol(symbol, 'MANUAL', pos['mark'], pnl)
        except Exception as e:
            log_event(f'⚠️ rpc: A/B test outcome record: {type(e).__name__}: {e}')
        direction = '📈 LONG' if pos['side'] == 'Buy' else '📉 SHORT'
        entry_str = str(pos['entry'])
        mark_str = str(pos['mark'])
        add_alert('TP', f'{direction} {symbol}: закрыт, PnL=${pnl}, вход={entry_str}, выход={mark_str}')

        return _json_response(self, {
            'status': 'ok',
            'symbol': symbol,
            'closed_side': pos['side'],
            'size': pos['size'],
            'entry': pos['entry'],
            'mark': pos['mark'],
            'close_side': close_side,
            'order_id': order_id,
        })

    def _handle_move_sl(self, body: dict):
        """POST /move_sl — передвинуть стоп-лосс."""
        symbol = body.get('symbol', '').strip().upper()
        if not symbol or not symbol.endswith('USDT'):
            return _error(self, 'Invalid symbol', 'symbol must be like XRPUSDT', 400)

        new_sl = body.get('stop_loss')
        if new_sl is None:
            return _error(self, 'Invalid stop_loss', 'stop_loss is required', 400)
        try:
            new_sl_float = float(new_sl)
        except (ValueError, TypeError):
            return _error(self, 'Invalid stop_loss', 'Must be a valid number', 400)
        if new_sl_float <= 0:
            return _error(self, 'Invalid stop_loss', 'Must be > 0', 400)
        new_sl = new_sl_float  # дальше используем float

        pos = _get_position(symbol)
        if not pos:
            return _error(self, 'No position',
                          f'No open position for {symbol}', 404)

        old_sl = pos.get('stopLoss', 'none')
        result = _api_call('POST', '/v5/position/trading-stop', {
            'category': 'linear',
            'symbol': symbol,
            'positionIdx': pos.get('positionIdx', 0),
            'stopLoss': str(new_sl),
            'slTriggerBy': 'MarkPrice',
            'tpslMode': 'Full',
        })

        if result is None:
            return _error(self, 'SL update failed', 'API call returned no response', 502)
        if result.get('retCode') == 0:
            add_alert('SL', f'{symbol}: SL {old_sl} → {new_sl}')
            return _json_response(self, {
                'status': 'ok',
                'symbol': symbol,
                'old_sl': old_sl,
                'new_sl': new_sl,
            })
        else:
            return _error(self, 'SL update failed',
                          result.get('retMsg', 'Unknown'), 400)

    def _handle_reload_config(self):
        """POST /reload-config — перечитать config.yaml без рестарта."""
        try:
            from .config import reload_config
            reload_config()
            _json_response(self, {"status": "ok", "message": "config reloaded"})
        except Exception as e:
            _error(self, 'Config reload error', str(e), 500)

    def _handle_pause(self):
        """POST /pause — приостановить торговлю."""
        rpc_state["paused"] = True
        _json_response(self, {"status": "ok", "paused": True})

    def _handle_resume(self):
        """POST /resume — возобновить торговлю."""
        rpc_state["paused"] = False
        _json_response(self, {"status": "ok", "paused": False})

    def _handle_logs(self, body: dict):
        """GET /logs?lines=100 — последние строки events.log."""
        import os
        lines = int(body.get("lines", 100)) if body else 100
        log_path = os.path.expanduser("~/.local/share/bybit-ws/events.log")
        try:
            with open(log_path) as f:
                all_lines = f.readlines()
                last = all_lines[-lines:] if len(all_lines) > lines else all_lines
                _json_response(self, {"lines": len(last), "log": "".join(last)})
        except FileNotFoundError:
            _error(self, 'Log file not found', str(log_path), 404)

    def _handle_reset_token(self, body: dict):
        """POST /reset-token — сбросить RPC-токен (генерирует новый UUID).

        MONITOR.md §7: генерация/сброс токена через UUID.
        Требует действующий токен для авторизации.
        """
        import uuid
        old_token = _get_auth_token()
        new_token = str(uuid.uuid4())
        try:
            from .state_db import db
            db.set_kv('rpc_auth_token', new_token)
            # Grace period: old token работает ещё 5 минут
            if old_token:
                __class__._OLD_TOKENS[old_token] = time.time() + 300
            _json_response(self, {
                'status': 'ok',
                'message': 'Token reset. Old token valid for 5 more minutes.',
                'new_token': new_token,
            })
        except Exception as e:
            _error(self, 'Token reset failed', str(e), 500)

    def _handle_set_tp(self, body: dict):
        """POST /set-tp — установить Take Profit для позиции."""
        symbol = body.get('symbol', '')
        tp_price = float(body.get('tp_price', 0))
        if not symbol or tp_price <= 0:
            _json_response(self, {'success': False, 'error': 'symbol and tp_price required'}, 400)
            return

        # Fetch current position
        from .main_async import get_positions
        positions = get_positions() if callable(get_positions) else {}
        pos = positions.get(symbol)
        if not pos:
            _json_response(self, {'success': False, 'error': f'No position for {symbol}'}, 404)
            return

        side = pos.get('side', 'Buy')
        idx = pos.get('positionIdx', 0)
        qty = float(pos.get('size', 0))
        if qty <= 0:
            _json_response(self, {'success': False, 'error': 'Position has 0 size'}, 400)
            return

        try:
            from .api import place_take_profit
            place_take_profit(symbol, idx, side, qty, tp_price)
            _json_response(self, {
                'success': True,
                'symbol': symbol,
                'tp_price': tp_price,
                'side': side,
            })
        except Exception as e:
            _json_response(self, {'success': False, 'error': str(e)}, 500)

    def _handle_generate_jwt(self, body: dict):
        """POST /generate-jwt — сгенерировать JWT токен для Android-приложения."""
        try:
            import jwt as pyjwt
        except ImportError:
            _json_response(self, {'success': False, 'error': 'PyJWT not installed. Run: pip install pyjwt'}, 500)
            return

        secret = self._get_jwt_secret()
        expiry_hours = int(body.get('expiry_hours', 24 * 30))  # default 30 days
        payload = {
            'sub': 'android-app',
            'iat': int(time.time()),
            'exp': int(time.time() + expiry_hours * 3600),
            'scope': 'rpc',
        }
        token = pyjwt.encode(payload, secret, algorithm=self._JWT_ALGORITHM)
        _json_response(self, {
            'success': True,
            'token': token,
            'expires_in_seconds': expiry_hours * 3600,
            'algorithm': self._JWT_ALGORITHM,
        })

    # ═══════════════════════════════════════════════════════════════
    # Emergency handlers
    # ═══════════════════════════════════════════════════════════════

    def _handle_emergency_close(self):
        """Emergency close: MARKET close ALL positions. Use: POST /emergency_close"""
        try:
            from .api import fetch_positions
            from .risk_manager import emergency_close_all
            positions = fetch_positions()
            if not positions:
                _json_response(self, {"status": "ok", "closed": 0, "message": "No open positions"})
                return
            result = emergency_close_all("MANUAL via RPC /emergency_close", positions)
            _json_response(self, {"status": "ok", **result})
        except Exception as e:
            _json_response(self, {"status": "error", "message": str(e)}, 500)

    def _handle_kill_switch(self):
        """Kill switch: MARKET close ALL + pause bot. Use: POST /kill_switch"""
        from .rpc import rpc_state
        rpc_state['paused'] = True
        rpc_state['paused_at'] = time.time()
        rpc_state['paused_reason'] = 'kill_switch activated'
        self._handle_emergency_close()


def start_rpc_server(port=8766, bind='127.0.0.1'):
    """Запустить RPC-сервер в фоновом потоке."""
    server = ThreadingHTTPServer((bind, port), RPCHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="bybit-rpc")
    thread.start()
    return server


def update_health(alive=True, cycle_count=0, cycle_duration=0.0):
    """Обновить глобальное состояние RPC (вызывается из main_loop)."""
    rpc_state["alive"] = alive
    rpc_state["cycle_count"] = cycle_count
    rpc_state["last_cycle"] = time.time()
    rpc_state["cycle_duration"] = cycle_duration

