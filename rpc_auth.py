"""RpcAuthMixin: часть HTTP-API bybit-ws (распил rpc.py).

Тела методов перенесены вербатим из монолита; MRO собирается в rpc.RPCHandler."""

import hmac
import json
import os
import time

from . import rpc_transport as _rt
from .alerts import log_event


class RpcAuthMixin:
    """Аутентификация HTTP-API: Bearer/JWT-токены, rate-limit по IP, маршрутизация OPTIONS/GET/POST."""
    _OLD_TOKENS = {}  # noqa: RUF012 — класс-кэш токенов
    _JWT_SECRET = None  # cached JWT secret
    _JWT_ALGORITHM = 'HS256'

    def log_message(self, format, *args):
        """Заглушает журнал каждого запроса (переопределение BaseHTTPRequestHandler.log_message)."""
        # тихий режим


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
        cls._JWT_SECRET = _rt._get_auth_token() + '-jwt'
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
        token = _rt._get_auth_token()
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
        return _rt._check_rate_limit(client_ip, max_per_min)


    def do_OPTIONS(self):
        """CORS-preflight: разрешает GET/POST/OPTIONS с localhost с заголовками Content-Type и Authorization."""
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "http://localhost, http://127.0.0.1")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()


    def do_GET(self):
        """Маршрутизация GET: rate-limit, затем /health публичный, остальное требует Bearer.

        Короткие алиасы (/positions, /metrics — формат Prometheus) и эндпоинты /rpc/*.
        """
        if not self._check_ip_rate():
            return _rt._error(self, 'Rate limit exceeded', 'Too many requests', 429)

        path = self.path.rstrip("/") or "/"
        path = path.split("?")[0]  # strip query string

        # Публичный эндпоинт — только /health (дашборд и /rpc/* требуют Bearer)
        if path == "/health":
            return self._handle_health()

        if not self._check_auth():
            return _rt._error(self, 'Unauthorized', 'Invalid or missing Bearer token', 401)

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
        elif path == "/rpc/onchain":
            self._handle_onchain()
        elif path == "/rpc/analyze_history":
            self._handle_analyze_history()
        elif path == "/rpc" or path == "/":
            self._handle_index()
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"error":"not found","api_version":"v1"}')


    def do_POST(self):
        """Маршрутизация POST: rate-limit + Bearer--auth; читает JSON-тело и диспатчит обработчикам
        (/scan, /enter, /close, /move_sl, /pause, /resume и др.).

        /emergency_close и /kill_switch дополнительно требуют X-Emergency-Auth.
        """
        if not self._check_ip_rate():
            return _rt._error(self, 'Rate limit exceeded', 'Too many requests', 429)
        if not self._check_auth():
            return _rt._error(self, 'Unauthorized', 'Invalid or missing Bearer token', 401)

        path = self.path.rstrip("/") or "/"

        # Читаем тело запроса
        content_length = int(self.headers.get('Content-Length', 0))
        body_raw = self.rfile.read(content_length) if content_length > 0 else b''

        try:
            body = json.loads(body_raw) if body_raw else {}
        except json.JSONDecodeError:
            return _rt._error(self, 'Invalid JSON body', '', 400)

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
                return _rt._error(self, 'Unauthorized', 'Bearer + X-Emergency-Auth required', 401)
            self._handle_emergency_close()
        elif path == "/kill_switch":
            if not self._check_auth(require_emergency=True):
                return _rt._error(self, 'Unauthorized', 'Bearer + X-Emergency-Auth required', 401)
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

