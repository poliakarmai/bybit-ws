"""Страж wiring: клампинг концентрации обязан стоять ДО расчёта qty.

Дефект жил не в чистой функции, а в call site: `confluence_mult` раздувал маржу
после расчёта сайзинга, и только потом её проверяла концентрация. Тест на одну
функцию такой дефект не ловит, поэтому здесь проверяется порядок вызовов в
AST `auto_entry_scan`.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / 'bybit_ws' / 'auto_entry.py'


def _scan_func():
    tree = ast.parse(SRC.read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == 'auto_entry_scan':
            return node
    raise AssertionError('auto_entry_scan не найден — тест устарел, обнови путь/имя')


def _call_lines(tree, name: str) -> list[int]:
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            fname = getattr(fn, 'id', None) or getattr(fn, 'attr', None)
            if fname == name:
                lines.append(node.lineno)
    return sorted(lines)


def test_cap_called_before_qty_and_concentration_check():
    fn = _scan_func()
    cap = _call_lines(fn, 'cap_margin_by_concentration')
    qty = _call_lines(fn, '_qty_by_step')
    conc = _call_lines(fn, 'check_symbol_concentration')

    assert cap, ('вызов cap_margin_by_concentration удалён из auto_entry_scan — '
                 'CONC BLOCK снова начнёт резать минимальный лот целиком')
    assert qty, 'расчёт qty исчез из auto_entry_scan — тест устарел'
    assert conc, 'вызов check_symbol_concentration исчез — тест устарел'

    # первый расчёт qty идёт уже ОТ урезанной маржи, иначе клампинг бесполезен
    assert min(cap) < min(qty), (
        f'клампинг стоит ПОСЛЕ расчёта qty (cap строка {min(cap)}, '
        f'qty строка {min(qty)}) — маржа урежется, а размер позиции останется старым'
    )
    # и до самой проверки концентрации
    assert min(cap) < min(conc), 'клампинг должен стоять до check_symbol_concentration'