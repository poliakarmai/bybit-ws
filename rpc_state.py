"""Глобальное состояние RPC: rpc_state, update_health, guard паузы.

Вынесено из rpc.py, чтобы миксины маршрутов не импортировали сам rpc.py
(циклический импорт). rpc.py ре-экспортирует имена для совместимости.
"""

import time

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



def update_health(alive=True, cycle_count=0, cycle_duration=0.0):
    """Обновить глобальное состояние RPC (вызывается из main_loop)."""
    rpc_state["alive"] = alive
    rpc_state["cycle_count"] = cycle_count
    rpc_state["last_cycle"] = time.time()
    rpc_state["cycle_duration"] = cycle_duration

