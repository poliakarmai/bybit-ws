"""Интеграция pre-trade гейта в auto_entry_scan (без сети, всё на monkeypatch).

Проверяем ровно контракт вставки:
  * BYBIT_GATE_ENFORCE не задан/'0' → гейт ТОЛЬКО логирует, вход идёт как раньше;
  * '1' + NO-GO → place_order не вызывается;
  * '1' + GO SMALLER → qty берётся из гейта (min(стратегия, гейт));
  * check() бросил исключение → вход не открывается (fail-closed);
  * lock файла символа занят → вход не открывается;
  * реальный гейт на здоровом плане → вход есть, на golden-кейсе (депозит $18.6)
    → NO-GO и place_order не вызывается.

Живой auto_entry_scan тянет ~25 внешних зависимостей; фикстура `scan` ставит их
все заглушками, а тесты меняют только то, что проверяют.

Запуск:
    cd /home/openclaw/bybit-ws && python3 -m pytest tests/test_gate_integration.py -q
"""
import os
import sys

os.environ['BYBIT_LOG_SILENT'] = '1'
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root: пакет bybit_ws

import pytest

SYM = 'SOLUSDT'
PRICE = 0.745          # entry = BB lower * discount(1.0)
BB_LOWER = 0.745
BB_MIDDLE = 0.885
ATR = 0.0421


class _Res:
    """Заглушка ответа bybit для kline / position-list."""

    def __init__(self, payload):
        self.payload = payload

    def get(self, key, default=None):
        return self.payload.get(key, default)

    def __getitem__(self, key):
        return self.payload[key]


def _fake_bybit(method, path, *a, **kw):
    """GET kline → свежие D1-бары; position/list → пусто.

    Время берём реальное: гейт считает возраст ЗАКРЫТОГО бара от его конца
    (`start + tf`), поэтому фикстура с зашитым будущим now_ms давала
    «все бары ещё не закрыты» → fail-closed NO-GO на здоровом плане.
    """
    if 'kline' in path:
        import time as _time
        now_ms = int(_time.time() * 1000)
        return _Res({'retCode': 0, 'result': {'list': [
            [now_ms, '0.75', '0.76', '0.74', '0.745', '1000', '75000000'],
            [now_ms - 86_400_000, '0.74', '0.75', '0.73', '0.74', '900', '67000000'],
            [now_ms - 2 * 86_400_000, '0.73', '0.75', '0.72', '0.74', '800', '60000000'],
        ]}})
    if 'instruments-info' in path:
        return _Res({'retCode': 0, 'result': {'list': [{'lotSizeFilter': {
            'qtyStep': '1', 'minOrderQty': '1', 'minOrderAmt': '5'}}]}})
    return _Res({'retCode': 0, 'result': {'list': []}})


@pytest.fixture()
def scan(monkeypatch, tmp_path):
    """auto_entry_scan с заглушками на всех внешних вызовах.

    Возвращает namespace с местом под логи, вызовы place_order и ручками
    (stub_gate / set_capital), которыми тесты задают сценарий.
    """
    ae = pytest.importorskip('bybit_ws.auto_entry')
    import bybit_ws
    import bybit_ws.auto_tp as auto_tp
    import bybit_ws.chase_guard as chase_guard
    import bybit_ws.entry_judge as entry_judge
    import bybit_ws.orderbook_filter as orderbook_filter
    import bybit_ws.position_sizing as position_sizing
    import bybit_ws.risk_manager as risk_manager
    import bybit_ws.trade_limits as trade_limits
    import bybit_ws.volume_filter as volume_filter
    import bybit_ws.volatility_filter as volatility_filter
    from bybit_ws.journal import self_learn

    # БД — во временном каталоге: auto_entry.py импортирует `db` внутри функции
    # (`from bybit_ws.state_db import db as sync_db`), поэтому подмена атрибута
    # модуля перекрывает боевой синглтон. Без подмены полный успешный путь входа
    # (place_order — заглушка) писал «фантомные открытые позиции» в боевую
    # state.db мимо tmp_path: +7 строк на прогон файла.
    from bybit_ws import state_db
    monkeypatch.setattr(state_db, 'db', state_db.StateDB(str(tmp_path / 'state.db')))
    # pending-входы (постановка лимитки) — тоже в tmp: без подмены успешный
    # путь входа писал боевой pending_entries.json (SOLUSDT 0.745 из фикстуры).
    monkeypatch.setattr(ae, 'PENDING_ENTRIES', str(tmp_path / 'pending_entries.json'))
    # A/B-трекер открывает СВОЁ соединение по bybit_ws.ab_test.DB_PATH (не через
    # синглтон state_db.db) — без подмены успешный путь входа добавлял строку
    # в боевую ab_results (+28 840 байт WAL на прогон).
    import bybit_ws.ab_test as ab_test
    monkeypatch.setattr(ab_test, 'DB_PATH', str(tmp_path / 'state.db'))

    logs = []
    orders = []
    state = {'capital': 500.0}

    monkeypatch.setattr(ae, 'log_event', lambda msg: logs.append(str(msg)))
    monkeypatch.setattr(ae, 'bybit', _fake_bybit)
    monkeypatch.setattr(ae, 'REGIME_LONG_ENABLED', True, raising=False)
    monkeypatch.setattr(bybit_ws, 'REGIME_LONG_ENABLED', True, raising=False)
    monkeypatch.setattr(ae, '_get_regime_params',
                        lambda: ({'min_score': 25, 'entry_discount': 1.0,
                                  'aggression': 1.0}, 'RANGE', 0.8))
    monkeypatch.setattr(ae, 'scan_universe', lambda: [SYM])
    monkeypatch.setattr(ae, 'safe_run', lambda *a, **k: type('R', (), {
        'returncode': 0,
        'stdout': f'  1 {SYM}      $0.745   51,607 $3,819,640,447\n',
    })())
    monkeypatch.setattr(ae, '_get_bb_ws', lambda s, i='D': {
        'lower': BB_LOWER, 'middle': BB_MIDDLE, 'upper': 1.0})
    # bb2 в auto_entry приходит из get_bb_data (живой кеш/API) — фиксируем,
    # иначе тест меряет реальную цену SOL и гейт честно ловит «погоню»
    monkeypatch.setattr(ae, 'get_bb_data', lambda s, i='D': {
        'lower': BB_LOWER, 'middle': BB_MIDDLE, 'upper': 1.0, 'cur': PRICE})
    monkeypatch.setattr(ae, 'full_score_coin', lambda sym, bb, line: {
        'symbol': sym, 'score': 40, 'max_score': 55, 'bb_pos': 10.0,
        'breakdown': 'bb15+vol10', 'cur': PRICE, 'rsi': 30,
    })
    monkeypatch.setattr(ae, '_filter_by_mtf_confluence', lambda scored, d: scored)
    monkeypatch.setattr(ae, '_load_cooldown', lambda: {})
    monkeypatch.setattr(ae, '_open_entry_symbols', lambda: set())
    monkeypatch.setattr(ae, '_get_symbol_param', lambda sym, key, default: default)
    monkeypatch.setattr(ae, '_calc_rsi', lambda sym, period=14: 30)
    monkeypatch.setattr(ae, '_strategy_leverage', lambda side='Buy': 3)
    monkeypatch.setattr(ae, '_qty_by_step', lambda sym, qty: float(int(qty)))
    monkeypatch.setattr(ae, '_gate_limits', lambda sym: (5.0, 1.0), raising=False)
    monkeypatch.setattr(ae, 'apply_entry_leverage', lambda sym, side='Buy': 3)
    monkeypatch.setattr(ae, 'MAX_POSITION_VALUE', 10**9, raising=False)
    monkeypatch.setattr(ae, 'ML_ENABLED', False, raising=False)
    monkeypatch.setattr(ae, 'place_order', lambda *a, **k: orders.append(a) or {'retCode': 0})
    monkeypatch.setattr(ae, 'account_wallet', lambda: {'available': 10_000.0})
    monkeypatch.setattr(ae, 'verify_leverage', lambda sym, lev: None)
    monkeypatch.setattr(ae, 'learn_position_idx', lambda sym, idx: None)
    monkeypatch.setattr(ae, 'margin_for_strategy', lambda *a, **k: 100.0)

    monkeypatch.setattr(auto_tp, '_get_qty_limits', lambda s: (1.0, 1.0))
    monkeypatch.setattr(volatility_filter, 'is_high_volatility',
                        lambda s: (False, 1.0, ''))
    monkeypatch.setattr(volatility_filter, 'volatility_scale', lambda s: 1.0)
    monkeypatch.setattr(risk_manager, 'check_symbol_concentration',
                        lambda s, m, p: (True, '', 0.0))
    monkeypatch.setattr(chase_guard, 'is_chasing', lambda closes, pct, look: False)
    monkeypatch.setattr(trade_limits, 'allow_by_daily_count', lambda today, mx: (True, ''))
    monkeypatch.setattr(volume_filter, 'volume_ok', lambda s: (True, ''))
    monkeypatch.setattr(orderbook_filter, 'should_enter_by_imbalance',
                        lambda s, side, r: (True, ''))
    monkeypatch.setattr(orderbook_filter, 'get_orderbook_imbalance', lambda s: 0.5)
    monkeypatch.setattr(entry_judge, 'should_enter',
                        lambda **kw: (True, ''))
    monkeypatch.setattr(self_learn, 'get_streak_status',
                        lambda: {'size_multiplier': 1.0, 'blocked': False,
                                 'consecutive_losses': 0, 'remaining_hours': 0})
    monkeypatch.setattr(self_learn, 'get_canary_param', lambda k, d, **kw: d)
    monkeypatch.setattr(self_learn, 'get_session_modifier', lambda k: 1.0)
    monkeypatch.setattr(self_learn, 'get_symbol_params', lambda sym, k, d: d)
    monkeypatch.setattr(self_learn, 'pick_bandit_params', lambda r: (None, 0))

    # гейт: реальный модуль нужен для проверки сборки плана; состояние — правками
    import bybit_ws.gate as gate
    monkeypatch.setenv('TRADE_GATE_KILL_SWITCH', str(tmp_path / 'KILL'))
    monkeypatch.setattr(position_sizing, 'get_atr', lambda sym, iv='D', **k: ATR)
    monkeypatch.setattr(position_sizing, 'get_deposit', lambda: state['capital'])
    # дневной PnL: в тесте — фиксированный 0.0, иначе читается живой risk_manager
    monkeypatch.setattr(ae, '_gate_day_pnl_pct', lambda: 0.0)

    # журнал калибровки: путь в tmp, чтобы не писать в боевой DATA_DIR
    from bybit_ws.journal import calibration
    monkeypatch.setattr(calibration, 'DATA_DIR', str(tmp_path), raising=False)
    recorded = []
    real_record = calibration.record_call
    monkeypatch.setattr(calibration, 'record_call',
                        lambda call: recorded.append(call) or 'stub')

    from types import SimpleNamespace

    def stub_gate(verdict, qty=0.0):
        monkeypatch.setattr(gate, 'check', lambda plan: {
            'verdict': verdict, 'qty': qty, 'reasons': [f'stub {verdict}'],
            'metrics': {}})

    return SimpleNamespace(
        ae=ae, gate=gate, calibration=calibration, logs=logs, orders=orders,
        recorded=recorded, state=state, tmp_path=tmp_path,
        real_record=real_record, monkeypatch=monkeypatch,
        text=lambda: '\n'.join(logs),
        stub_gate=stub_gate,
        set_capital=lambda v: state.__setitem__('capital', v),
    )


def _run(c):
    return c.ae.auto_entry_scan({})


# ── 1. режим «только лог» ────────────────────────────────────────────────
def test_log_mode_does_not_block_entry(scan, monkeypatch):
    """BYBIT_GATE_ENFORCE не задан → NO-GO гейта пишется в лог, вход идёт."""
    monkeypatch.delenv('BYBIT_GATE_ENFORCE', raising=False)
    scan.stub_gate('NO-GO')
    _run(scan)
    assert len(scan.orders) == 1, scan.text()
    assert 'GATE [log]' in scan.text()


def test_explicit_zero_is_log_mode(scan, monkeypatch):
    monkeypatch.setenv('BYBIT_GATE_ENFORCE', '0')
    scan.stub_gate('NO-GO')
    _run(scan)
    assert len(scan.orders) == 1, scan.text()
    assert 'GATE [log]' in scan.text()


# ── 2. enforce + NO-GO блокирует ─────────────────────────────────────────
def test_enforce_no_go_blocks_order(scan, monkeypatch):
    monkeypatch.setenv('BYBIT_GATE_ENFORCE', '1')
    scan.stub_gate('NO-GO')
    _run(scan)
    assert scan.orders == [], 'NO-GO при enforce=1 не должен ставить ордер'


# ── 3. enforce + GO SMALLER режет qty ────────────────────────────────────
def test_enforce_go_smaller_caps_qty(scan, monkeypatch):
    monkeypatch.setenv('BYBIT_GATE_ENFORCE', '1')
    scan.stub_gate('GO SMALLER', qty=2.0)   # меньше стратегийных 5.0 — должен урезать
    _run(scan)
    assert len(scan.orders) == 1, scan.text()
    assert scan.orders[0][3] == 2.0, f'qty не урезан гейтом: {scan.orders[0][3]}'


def test_go_smaller_never_increases_qty(scan, monkeypatch):
    """Гейт может только ужесточить: qty гейта больше стратегии — берём меньшее."""
    monkeypatch.setenv('BYBIT_GATE_ENFORCE', '1')
    scan.stub_gate('GO SMALLER', qty=10_000.0)
    _run(scan)
    assert len(scan.orders) == 1, scan.text()
    assert scan.orders[0][3] < 10_000.0


# ── 4. исключение в гейте → fail-closed ──────────────────────────────────
def test_gate_exception_blocks_order(scan, monkeypatch):
    monkeypatch.delenv('BYBIT_GATE_ENFORCE', raising=False)

    def boom(plan):
        raise RuntimeError('boom')
    monkeypatch.setattr(scan.gate, 'check', boom)
    _run(scan)
    assert scan.orders == [], 'исключение гейта обязано блокировать вход'
    assert 'GATE ERROR' in scan.text()


# ── 5. занятый lock символа ──────────────────────────────────────────────
def test_busy_symbol_lock_blocks_order(scan, monkeypatch):
    import fcntl
    monkeypatch.delenv('BYBIT_GATE_ENFORCE', raising=False)
    locks = scan.tmp_path / 'locks'
    locks.mkdir(parents=True, exist_ok=True)
    lock_path = locks / f'{SYM}.lock'
    scan.monkeypatch.setattr(scan.ae, '_gate_lock_path',
                             lambda sym: str(lock_path), raising=False)
    with open(lock_path, 'w') as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _run(scan)
    assert scan.orders == [], 'занятый lock должен блокировать вход'
    assert 'GATE' in scan.text()


# ── 6. реальный гейт: GO на здоровом счёте, NO-GO на golden-кейсе ────────
def test_real_gate_go_on_healthy_account(scan, monkeypatch):
    monkeypatch.setenv('BYBIT_GATE_ENFORCE', '1')
    _run(scan)
    assert len(scan.orders) == 1, scan.text()
    assert scan.orders[0][3] > 0


def test_real_gate_golden_case_no_go(scan, monkeypatch):
    """Депозит $18.6 → минимальный лот $5 не влезает в 1% риска → NO-GO."""
    monkeypatch.setenv('BYBIT_GATE_ENFORCE', '1')
    scan.set_capital(18.6)
    _run(scan)
    assert scan.orders == [], scan.text()
    assert 'GATE' in scan.text()


# ── 7. журнал пишется при GO независимо от режима ────────────────────────
def test_calibration_call_recorded_on_go(scan, monkeypatch):
    monkeypatch.delenv('BYBIT_GATE_ENFORCE', raising=False)
    scan.stub_gate('GO', qty=12.0)
    _run(scan)
    assert scan.recorded, 'при GO прогноз должен попасть в журнал калибровки'
    call = scan.recorded[0]
    for key in ('symbol', 'side', 'entry', 'stop', 'target', 'p_win',
                'gate_verdict', 'qty'):
        assert key in call, f'в записи журнала нет {key}'
    assert call['p_win'] == pytest.approx(0.5)


def test_calibration_failure_does_not_block_entry(scan, monkeypatch):
    """Ошибка записи журнала не должна отменять вход."""
    monkeypatch.delenv('BYBIT_GATE_ENFORCE', raising=False)
    scan.stub_gate('GO', qty=12.0)

    def boom(call):
        raise OSError('disk full')
    monkeypatch.setattr(scan.calibration, 'record_call', boom)
    _run(scan)
    assert len(scan.orders) == 1, scan.text()