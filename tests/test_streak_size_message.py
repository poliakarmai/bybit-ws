"""STREAK SIZE: причина пропуска входа обязана печатать числа (29.12.2026).

Лог 29.12: `⚠️ STREAK SIZE BTCUSDT: урезанный размер << minOrderQty — вход
пропущен`. По такой строке нельзя отличить «урезал множитель серии» от
«базовый размер и так ниже minOrderQty» и нельзя восстановить, какие были
маржа/плечо/цена/шаг. Размер вверх не клампим (решение владельца) — только
различаем причину: `STREAK SIZE` (резал mult) vs `SIZING FLOOR` (пол не пройден
даже без множителя). Префиксы сохранены, чтобы греп по логу не менялся.
"""

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / 'bybit_ws' / 'auto_entry.py'


@pytest.fixture()
def ae():
    return pytest.importorskip('bybit_ws.auto_entry')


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


def test_streak_skip_message_prints_numbers(ae):
    msg = ae._streak_skip_message(
        'BTCUSDT', qty=0.0005, min_qty=0.001, margin=5.0, lev=10,
        mult=0.5, price=48379.12, step=0.001,
    )
    assert msg.startswith('⚠️ STREAK SIZE BTCUSDT:'), msg
    for token in ('0.0005', '0.001', 'minOrderQty', '5.00', 'leverage',
                  '0.5', '48379.1200', 'step'):
        assert token in msg, f'в сообщении нет {token!r}: {msg}'


def test_sizing_floor_message_prints_numbers(ae):
    msg = ae._sizing_floor_message('BTCUSDT', margin=5.0, lev=10, price=48379.12)
    assert msg.startswith('⚠️ SIZING FLOOR BTCUSDT:'), msg
    for token in ('margin', '5.00', 'leverage', 'price', '48379.1200',
                  'notional', '50.00'):
        assert token in msg, f'в сообщении нет {token!r}: {msg}'


def test_streak_message_not_reached_when_mult_is_one():
    """Негатив: без урезания (mult == 1.0) метки STREAK SIZE в логе быть не может."""
    fn = _scan_func()
    calls = _call_lines(fn, '_streak_skip_message')
    assert calls, 'вызов _streak_skip_message исчез из auto_entry_scan'

    guarded = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.If) and 'mult' in ast.dump(node.test):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Call):
                    fname = (getattr(inner.func, 'id', None)
                             or getattr(inner.func, 'attr', None))
                    if fname == '_streak_skip_message':
                        guarded.add(inner.lineno)
    assert set(calls) <= guarded, (
        f'_streak_skip_message вызван вне ветки `if mult < 1.0` '
        f'(строки {sorted(set(calls) - guarded)}) — метка врала бы при mult=1.0'
    )


def test_wiring_streak_and_floor_messages_in_scan():
    fn = _scan_func()
    streak = _call_lines(fn, '_streak_skip_message')
    floor = _call_lines(fn, '_sizing_floor_message')
    assert streak, ('вызов _streak_skip_message удалён из auto_entry_scan — '
                    'пропуск по STREAK SIZE снова станет без чисел')
    assert floor, ('вызов _sizing_floor_message удалён из auto_entry_scan — '
                   'пол сайзинга снова смешается со streak')
    assert min(floor) < min(streak), (
        f'SIZING FLOOR (строка {min(floor)}) должен проверяться ДО STREAK SIZE '
        f'(строка {min(streak)}), иначе причина путается'
    )
