"""Маршруты RPC: в do_GET/do_POST нет недостижимых дублей, все обработчики существуют.

01.12: в do_GET было три ветки, до которых нельзя дойти — `/health` (587) и `/metrics`
(593, 599) после более ранних веток с тем же путём. Живой /metrics отдавал Prometheus,
а ветки на _handle_metrics()/повторный prometheus были мёртвым кодом.
"""

from __future__ import annotations

import ast
import pathlib

RPC = pathlib.Path(__file__).resolve().parent.parent / "rpc_auth.py"  # do_GET/do_POST после распила


def _route_paths(func_name: str) -> list[str]:
    tree = ast.parse(RPC.read_text())
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Compare) and len(sub.comparators) == 1
                        and isinstance(sub.comparators[0], ast.Constant)
                        and isinstance(sub.comparators[0].value, str)
                        and isinstance(sub.left, ast.Name) and sub.left.id == "path"):
                    out.append(sub.comparators[0].value)
    return out


def test_no_dead_route_branches():
    for fn in ("do_GET", "do_POST"):
        paths = _route_paths(fn)
        assert paths, f"{fn}: маршруты не найдены — тест сломался раньше кода"
        dupes = {p for p in paths if paths.count(p) > 1}
        assert not dupes, f"{fn}: недостижимые дубли маршрутов: {sorted(dupes)}"


def test_every_handler_exists():
    from bybit_ws.rpc import RPCHandler

    tree = ast.parse(RPC.read_text())
    missing = []
    for fn in ("do_GET", "do_POST"):
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == fn:
                for sub in ast.walk(node):
                    if (isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name)
                            and sub.value.id == "self" and sub.attr.startswith("_handle")
                            and not hasattr(RPCHandler, sub.attr)):
                        missing.append(sub.attr)
    assert not missing, f"маршрут зовёт несуществующий обработчик: {sorted(set(missing))}"