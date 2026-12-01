"""Страж от «проглоченных» исключений в денежных путях.

`except ...: pass` без следа в логе — это молчание бота там, где теряются деньги
(вход, выход, риск, RPC). Тест разбирает AST четырёх модулей и падает, если
найден ExceptHandler, чьё тело состоит ровно из одного `pass`.

Запуск:
    cd /home/openclaw/bybit-ws && python3 -m pytest tests/test_no_silent_except.py -q
"""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MONEY_PATH_FILES = ('main_async.py', 'auto_entry.py', 'rpc.py', 'risk_manager.py')


def _silent_handlers(path):
    """Строки ExceptHandler'ов, тело которых — ровно один `pass`."""
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.ExceptHandler)
        and len(node.body) == 1
        and isinstance(node.body[0], ast.Pass)
    ]


def test_no_silent_except_in_money_paths():
    offenders = []
    for name in MONEY_PATH_FILES:
        path = ROOT / name
        assert path.exists(), f'нет файла {path}'
        offenders += [f'{name}:{lineno}' for lineno in _silent_handlers(path)]
    assert not offenders, (
        'except ...: pass в денежных путях — заменить на log_event: '
        + ', '.join(offenders)
    )
