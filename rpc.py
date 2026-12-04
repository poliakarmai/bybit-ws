"""RPC-сервер bybit-ws — HTTP JSON API для дашборда и внешних потребителей.

Точка входа и сборка MRO. Сам код разложен по модулям:
    rpc_state.py      — rpc_state / update_health / guard паузы
    rpc_transport.py  — константы, JSON-ответы, REST-обёртки, BB-кеш
    rpc_auth.py       — JWT-авторизация, rate limit, do_GET/do_POST
    rpc_read.py       — GET-эндпоинты (позиции, метрики, сигналы, health…)
    rpc_trade.py      — торговые POST (scan, enter, close, move_sl, set_tp, kill_switch)
    rpc_admin.py      — админские POST (pause/resume, logs, config, токены, ML)

Порт: 8766 (рядом с дашбордом 8765). Версия API: v1 (/v1/* и корневые алиасы).
Все ответы содержат api_version: "v1".
При ошибке: {"error": "...", "detail": "...", "api_version": "v1", "status": код}.
"""

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .alerts import log_event
from .rpc_admin import RpcAdminMixin
from .rpc_auth import RpcAuthMixin
from .rpc_read import RpcReadMixin
from .rpc_state import _guard_paused, rpc_state, update_health  # noqa: F401
from .rpc_trade import RpcTradeMixin
from .rpc_transport import (  # noqa: F401
    ERROR_CODES,
    _enrich_positions_with_bb,
    _get_bb_for_symbol,
    _hedge_idx,
    _risk_limits,
    _tick_size,
    verify_state_consistency,
)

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


class RPCHandler(RpcAuthMixin, RpcReadMixin, RpcTradeMixin, RpcAdminMixin,
                 BaseHTTPRequestHandler):
    """Сборка маршрутов из миксинов; своего кода здесь нет."""



def start_rpc_server(port=8766, bind='127.0.0.1'):
    """Запустить RPC-сервер в фоновом потоке."""
    server = ThreadingHTTPServer((bind, port), RPCHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="bybit-rpc")
    thread.start()
    return server



