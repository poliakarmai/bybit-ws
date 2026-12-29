"""Страж от «проглоченных» исключений в денежных путях.

`except ...: pass` без следа в логе — это молчание бота там, где теряются деньги
(вход, выход, риск, RPC). Тест разбирает AST четырёх модулей и падает, если
найден ExceptHandler, чьё тело состоит ровно из одного `pass`.
Единственное исключение — явно легитимный fail-open, помеченный в теле handler
маркером-комментарием `# silent-ok: <причина>`; для новых файлов по умолчанию
запрещено — только `log_event(...)`.

Запуск:
    cd /home/openclaw/bybit-ws && python3 -m pytest tests/test_no_silent_except.py -q
"""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MONEY_PATH_FILES = (
    'main_async.py', 'auto_entry.py', 'rpc.py', 'risk_manager.py',
    'position_sizing.py', 'api.py', 'trailing_sl.py', 'auto_short.py', 'unified_sl.py',
)
SILENT_OK_MARKER = '# silent-ok:'


def _is_bare_pass(node):
    """ExceptHandler, тело которого — ровно один `pass`."""
    return (
        isinstance(node, ast.ExceptHandler)
        and len(node.body) == 1
        and isinstance(node.body[0], ast.Pass)
    )


def _has_silent_ok(node, lines):
    """В диапазоне строк handler'а есть маркер `# silent-ok: <причина>`."""
    body = '\n'.join(lines[node.lineno - 1:node.end_lineno])
    return SILENT_OK_MARKER in body


def _silent_handlers(path):
    """Строки ExceptHandler'ов, тело которых — ровно один `pass` без маркера."""
    source = path.read_text(encoding='utf-8')
    lines = source.splitlines()
    tree = ast.parse(source, filename=str(path))
    silents = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        if _is_bare_pass(node) and not _has_silent_ok(node, lines):
            silents.append(node.lineno)
    return silents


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


def test_silent_ok_marker_skips_handler(tmp_path):
    """Маркер `# silent-ok: причина` в теле handler'а — осознанный fail-open."""
    marked = tmp_path / 'marked.py'
    marked.write_text(
        'def f():\n'
        '    try:\n'
        '        return 1\n'
        '    except Exception:  # silent-ok: телеметрия, цикл важнее\n'
        '        pass\n',
        encoding='utf-8',
    )
    plain = tmp_path / 'plain.py'
    plain.write_text(
        'def f():\n    try:\n        return 1\n    except Exception:\n        pass\n',
        encoding='utf-8',
    )
    assert _silent_handlers(marked) == []
    assert _silent_handlers(plain) == [4]
