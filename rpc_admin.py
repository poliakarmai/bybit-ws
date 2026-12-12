"""RpcAdminMixin: часть HTTP-API bybit-ws (распил rpc.py).

Тела методов перенесены вербатим из монолита; MRO собирается в rpc.RPCHandler."""

import json
import time

from . import rpc_transport as _rt
from .rpc_state import rpc_state


class RpcAdminMixin:
    """Административные эндпоинты HTTP-API (POST): перезагрузка конфига, пауза/возобновление торговли,
    аварийное закрытие, kill-switch, сброс токена.
    """
    def _handle_reload_config(self):
        """POST /reload-config — перечитать config.yaml без рестарта."""
        try:
            from .config import reload_config
            reload_config()
            _rt._json_response(self, {"status": "ok", "message": "config reloaded"})
        except Exception as e:
            _rt._error(self, 'Config reload error', str(e), 500)


    def _handle_pause(self):
        """POST /pause — приостановить торговлю."""
        rpc_state["paused"] = True
        _rt._json_response(self, {"status": "ok", "paused": True})


    def _handle_resume(self):
        """POST /resume — возобновить торговлю."""
        rpc_state["paused"] = False
        _rt._json_response(self, {"status": "ok", "paused": False})


    def _handle_logs(self, body: dict):
        """GET /logs?lines=100 — последние строки events.log."""
        import os
        lines = int(body.get("lines", 100)) if body else 100
        log_path = os.path.expanduser("~/.local/share/bybit-ws/events.log")
        try:
            with open(log_path) as f:
                all_lines = f.readlines()
                last = all_lines[-lines:] if len(all_lines) > lines else all_lines
                _rt._json_response(self, {"lines": len(last), "log": "".join(last)})
        except FileNotFoundError:
            _rt._error(self, 'Log file not found', str(log_path), 404)


    def _handle_reset_token(self, body: dict):
        """POST /reset-token — сбросить RPC-токен (генерирует новый UUID).

        MONITOR.md §7: генерация/сброс токена через UUID.
        Требует действующий токен для авторизации.
        """
        import uuid
        old_token = _rt._get_auth_token()
        new_token = str(uuid.uuid4())
        try:
            from .state_db import db
            db.set_kv('rpc_auth_token', new_token)
            # Grace period: old token работает ещё 5 минут
            if old_token:
                __class__._OLD_TOKENS[old_token] = time.time() + 300
            _rt._json_response(self, {
                'status': 'ok',
                'message': 'Token reset. Old token valid for 5 more minutes.',
                'new_token': new_token,
            })
        except Exception as e:
            _rt._error(self, 'Token reset failed', str(e), 500)


    def _handle_generate_jwt(self, body: dict):
        """POST /generate-jwt — сгенерировать JWT токен для Android-приложения."""
        try:
            import jwt as pyjwt
        except ImportError:
            _rt._json_response(self, {'success': False, 'error': 'PyJWT not installed. Run: pip install pyjwt'}, 500)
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
        _rt._json_response(self, {
            'success': True,
            'token': token,
            'expires_in_seconds': expiry_hours * 3600,
            'algorithm': self._JWT_ALGORITHM,
        })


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
                _rt._json_response(self, {
                    'ml_enabled': new_val == '1',
                    'note': 'Перезапустите bybit-ws-async для применения',
                    'restart_cmd': 'systemctl --user restart bybit-ws-async'
                })
                return
        # GET — показать текущий статус
        from .auto_entry import ML_ENABLED as _ml
        _rt._json_response(self, {'ml_enabled': _ml, 'env_var': 'BYBIT_ML_ENABLED'})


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
                    _rt._json_response(self, result)
                    return
                # Также поддержка query-параметров
                from urllib.parse import parse_qs, urlparse
                qs = parse_qs(urlparse(self.path).query)
                action = qs.get('action', [''])[0]
                if action == 'reset':
                    result = reset_circuit_breaker()
                    _rt._json_response(self, result)
                    return
                return _rt._error(self, 'Invalid action', 'Use action=reset', 400)

            # GET — статус
            status = get_circuit_breaker_status()
            _rt._json_response(self, status)
        except Exception as e:
            _rt._error(self, 'Circuit breaker error', str(e), 500)

