"""Kill switch: cancel-all + верификация + эскалация (аудит #3, 25.10.2026).

Контракты:
  1. emergency_close_all вызывает cancel_all_orders ДО закрытия позиций.
  2. После закрытия — повторный fetch_positions + fetch_orders.
  3. При failed>0 / positions_left>0 / orders_left>0 — add_alert('STOP', ...).
"""
import os
import sys

os.environ['BYBIT_LOG_SILENT'] = '1'
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root: пакет bybit_ws

import pytest


@pytest.fixture(autouse=True)
def _fresh_modules(monkeypatch):
    """Дать тестам чистые модули api/risk_manager/alerts и вернуть снимок после.

    Модули `bybit_ws.*` выкидываются из `sys.modules` и переимпортируются, иначе
    `test_position_idx.py` оставляет в кеше stub. ЛОВУШКА: недостаточно удалить
    только три атрибута пакета — на `bybit_ws` остаются атрибуты-сироты на все
    ранее импортированные подмодули (`bybit_ws.auto_tp`, `partial_tp`, …). Тогда
    следующий тест через `from bybit_ws import auto_tp` патчит СИРОТУ, а код
    внутри `_round_tp_qty_price` делает `from .auto_tp import _get_qty_limits`
    и через sys.modules получает свежий немоканный модуль → в CI без ключей
    лимиты не читаются → fail-open → тест `test_partial_tp_rounding` падал
    `assert 98.4 == 98.0`. Поэтому: снимок пакета целиком, чистка ВСЕХ
    атрибутов-модулей, а в teardown — возврат снимка (чтобы сирот не получали
    и тесты, идущие ПОСЛЕ kill_switch).
    """
    import importlib

    import bybit_ws

    saved_modules = {k: v for k, v in sys.modules.items()
                     if k.startswith('bybit_ws.') and k != 'bybit_ws'}
    saved_attrs = {a: v for a, v in bybit_ws.__dict__.items()
                   if getattr(v, '__name__', '').startswith('bybit_ws.')}
    for k in saved_modules:
        sys.modules.pop(k, None)
    for attr in list(saved_attrs):
        bybit_ws.__dict__.pop(attr, None)

    api_mod = importlib.import_module('bybit_ws.api')
    rm = importlib.import_module('bybit_ws.risk_manager')
    alerts_mod = importlib.import_module('bybit_ws.alerts')
    try:
        yield (api_mod, rm, alerts_mod)
    finally:
        for attr in [a for a, v in list(bybit_ws.__dict__.items())
                     if getattr(v, '__name__', '').startswith('bybit_ws.')]:
            bybit_ws.__dict__.pop(attr, None)
        for k in [k for k in sys.modules if k.startswith('bybit_ws.') and k != 'bybit_ws']:
            sys.modules.pop(k, None)
        sys.modules.update(saved_modules)
        bybit_ws.__dict__.update(saved_attrs)


# ── 1. cancel-all вызывается до закрытия ──────────────────────────────────
def test_kill_switch_cancels_orders_first(monkeypatch, _fresh_modules):
    api_mod, rm, _alerts = _fresh_modules
    calls = []

    def fake_cancel_all():
        calls.append('cancel_all')
        return True, 5

    def fake_bybit(method, path, body=None, **kw):
        calls.append(f'bybit:{path}')
        return {'retCode': 0, 'result': {}}

    def fake_fetch_positions():
        calls.append('fetch_positions')
        return {}

    def fake_fetch_orders():
        calls.append('fetch_orders')
        return {}

    monkeypatch.setattr(api_mod, 'cancel_all_orders', fake_cancel_all)
    monkeypatch.setattr(api_mod, 'fetch_positions', fake_fetch_positions)
    monkeypatch.setattr(api_mod, 'fetch_orders', fake_fetch_orders)
    monkeypatch.setattr(api_mod, 'bybit', fake_bybit)

    rm.emergency_close_all('test')

    assert calls[0] == 'cancel_all', f'cancel-all должен быть первым, а не {calls[0]}'
    assert 'fetch_positions' in calls
    assert 'fetch_orders' in calls


# ── 2. Позиции закрываются, потом верификация ──────────────────────────────
def test_kill_switch_closes_and_verifies(monkeypatch, _fresh_modules):
    api_mod, rm, _alerts = _fresh_modules
    calls = []

    def fake_cancel_all():
        calls.append('cancel_all')
        return True, 3

    def fake_bybit(method, path, body=None, **kw):
        if path == '/v5/order/create':
            calls.append(f'close:{body["symbol"]}')
        return {'retCode': 0, 'result': {}}

    pos_calls = [0]
    def fake_fetch_positions():
        pos_calls[0] += 1
        if pos_calls[0] == 1:
            return {'BTCUSDT': {'size': '0.001', 'side': 'Buy', 'positionIdx': 0}}
        return {}  # после закрытия — пусто

    def fake_fetch_orders():
        return {}

    monkeypatch.setattr(api_mod, 'cancel_all_orders', fake_cancel_all)
    monkeypatch.setattr(api_mod, 'fetch_positions', fake_fetch_positions)
    monkeypatch.setattr(api_mod, 'fetch_orders', fake_fetch_orders)
    monkeypatch.setattr(api_mod, 'bybit', fake_bybit)

    result = rm.emergency_close_all('test')

    assert result['closed'] == 1
    assert result['failed'] == 0
    assert result['orders_cancelled'] == 3
    assert result['positions_left'] == 0
    assert result['orders_left'] == 0


# ── 3. Эскалация при failed>0 ──────────────────────────────────────────────
def test_kill_switch_escalates_on_failure(monkeypatch, _fresh_modules):
    api_mod, rm, alerts_mod = _fresh_modules
    alerts = []

    def fake_cancel_all():
        return True, 0

    def fake_bybit(method, path, body=None, **kw):
        if path == '/v5/order/create':
            return {'retCode': 10001, 'retMsg': 'position idx not match'}
        return {'retCode': 0, 'result': {}}

    def fake_fetch_positions():
        return {'ETHUSDT': {'size': '1.0', 'side': 'Sell', 'positionIdx': 0}}

    def fake_fetch_orders():
        return {}

    def fake_add_alert(level, msg):
        alerts.append((level, msg))

    monkeypatch.setattr(api_mod, 'cancel_all_orders', fake_cancel_all)
    monkeypatch.setattr(api_mod, 'fetch_positions', fake_fetch_positions)
    monkeypatch.setattr(api_mod, 'fetch_orders', fake_fetch_orders)
    monkeypatch.setattr(api_mod, 'bybit', fake_bybit)
    monkeypatch.setattr(alerts_mod, 'add_alert', fake_add_alert)

    result = rm.emergency_close_all('test')

    assert result['failed'] == 1
    assert len(alerts) == 1
    assert alerts[0][0] == 'STOP'
    assert 'KILL SWITCH VERIFY FAILED' in alerts[0][1]


# ── 4. Эскалация при оставшихся ордерах ────────────────────────────────────
def test_kill_switch_escalates_on_orders_left(monkeypatch, _fresh_modules):
    api_mod, rm, alerts_mod = _fresh_modules
    alerts = []

    def fake_cancel_all():
        return True, 2

    def fake_fetch_positions():
        return {}

    def fake_fetch_orders():
        return {'XRPUSDT_123': {'symbol': 'XRPUSDT', 'kind': 'LIMIT_ENTRY'}}

    def fake_add_alert(level, msg):
        alerts.append((level, msg))

    monkeypatch.setattr(api_mod, 'cancel_all_orders', fake_cancel_all)
    monkeypatch.setattr(api_mod, 'fetch_positions', fake_fetch_positions)
    monkeypatch.setattr(api_mod, 'fetch_orders', fake_fetch_orders)
    monkeypatch.setattr(alerts_mod, 'add_alert', fake_add_alert)

    result = rm.emergency_close_all('test')

    assert result['orders_left'] == 1
    assert len(alerts) == 1
    assert 'KILL SWITCH VERIFY' in alerts[0][1]


def test_fresh_modules_leaves_no_orphan_attrs():
    """Страж split-brain: атрибут пакета обязан совпадать с sys.modules.

    Дефект, который это ловит: фикстура чистила sys.modules, но оставляла на
    `bybit_ws` атрибуты-сироты. Тогда `from bybit_ws import auto_tp` отдавал
    сироту, monkeypatch бил по ней, а код (`from .auto_tp import …`) получал
    из sys.modules свежий немоканный модуль → `test_partial_tp_rounding`
    падал в CI `assert 98.4 == 98.0` (лимиты не читались, fail-open).
    """
    import importlib
    import sys

    import bybit_ws

    for name in ('auto_tp', 'partial_tp', 'protections'):
        mod = getattr(bybit_ws, name, None) or importlib.import_module(f'bybit_ws.{name}')
        assert sys.modules.get(f'bybit_ws.{name}') is mod, (
            f'bybit_ws.{name} — сирота: атрибут пакета не равен sys.modules')

