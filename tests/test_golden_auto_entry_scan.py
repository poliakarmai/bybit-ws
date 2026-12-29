"""Golden (characterization) тесты auto_entry_scan.

Фиксируют ТЕКУЩЕЕ поведение `auto_entry.auto_entry_scan` (631 строка) ДО любого
рефакторинга: какая ветка сработала, какие строки ушли в `log_event` и с какими
аргументами вызван `place_order`. Числа в логах маскируются (`<N>`), поэтому
golden не дрейфует от правки конфига; точные значения (qty/price) проверяются
отдельно там, где они — суть сценария (CONC CAP).

Сеть и файлы не трогаются: `bybit`, `place_order`, `_get_bb_ws`, `_ticker_lines_for`,
`margin_for_strategy`, `_live_bid`, `auto_tp._get_qty_limits` — заглушки;
`state_db.db`, `PENDING_ENTRIES`, `ab_test.DB_PATH`, `DATA_DIR`, `COOLDOWN_FILE`,
lock-файлы — в `tmp_path`.
"""
import os
import re
import sys

os.environ.setdefault('BYBIT_LOG_SILENT', '1')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

SYM = 'SOLUSDT'
PRICE = 0.745
BB = {'lower': 0.745, 'middle': 0.885, 'upper': 1.0, 'cur': PRICE}

_NUM = re.compile(r'(?<![A-Za-z0-9])\d+(?:\.\d+)?')


def _mask(value) -> str:
    """Цены/объёмы/score/тайминги → <N>: снапшот лога не зависит от чисел."""
    return _NUM.sub('<N>', str(value))


class _Res(dict):
    """Ответ bybit: dict + доступ через атрибуты (как в test_gate_integration)."""


def _fake_bybit(method, path, *a, **kw):
    # Гейт и chase-guard замоканы отдельно; сюда долетают только
    # position/list, order/realtime и instruments-info — все пустые.
    if 'instruments-info' in path:
        return _Res(retCode=0, result={'list': [{'lotSizeFilter': {
            'qtyStep': '1', 'minOrderQty': '1', 'minOrderAmt': '5'}}]})
    return _Res(retCode=0, result={'list': []})


@pytest.fixture()
def scan(monkeypatch, tmp_path):
    """auto_entry_scan с заглушками на всех внешних вызовах.

    `state` — ручки сценария; `logs`/`orders`/`alerts` — то, что фиксирует golden.
    """
    ae = pytest.importorskip('bybit_ws.auto_entry')
    import bybit_ws
    from bybit_ws import (
        ab_test,
        auto_tp,
        chase_guard,
        entry_judge,
        file_utils,
        orderbook_filter,
        position_sizing,
        risk_manager,
        state_db,
        trade_limits,
        volatility_filter,
        volume_filter,
    )
    from bybit_ws.journal import calibration, self_learn

    # Файлы и БД — только в tmp_path (guard tests/test_no_prod_db_writes.py).
    monkeypatch.setattr(state_db, 'db', state_db.StateDB(str(tmp_path / 'state.db')))
    monkeypatch.setattr(ae, 'PENDING_ENTRIES', str(tmp_path / 'pending_entries.json'))
    monkeypatch.setattr(ab_test, 'DB_PATH', str(tmp_path / 'state.db'))
    monkeypatch.setattr(ab_test, 'is_ab_enabled', lambda: False)
    # filelock-каталог file_utils тоже жёстко указывает в боевой DATA_DIR
    monkeypatch.setattr(file_utils, 'LOCK_DIR', str(tmp_path / 'flocks'))
    monkeypatch.setattr(ae, 'DATA_DIR', str(tmp_path), raising=False)
    monkeypatch.setattr(ae, 'COOLDOWN_FILE', str(tmp_path / 'cooldown.json'))
    monkeypatch.setattr(ae, '_LOCK_TMPL', str(tmp_path / 'locks' / '{sym}.lock'))

    logs, orders, alerts, recorded = [], [], [], []
    state = {
        'universe': [SYM],
        'ticker_lines': {SYM: '  1 SOLUSDT $0.745 51,607 $3,819,640,447'},
        'scores': {SYM: {'symbol': SYM, 'score': 40, 'max_score': 55,
                         'bb_pos': 10.0, 'breakdown': 'bb15+vol10',
                         'cur': PRICE, 'rsi': 30}},
        'margin': 100.0,
        'capital': 100_000.0,
        'qty_limits': (1.0, 1.0),
        'ob': (True, ''),
        'bid': PRICE,
    }

    monkeypatch.setattr(ae, 'log_event', lambda msg: logs.append(str(msg)))
    monkeypatch.setattr(ae, 'add_alert', lambda level, msg: alerts.append((level, str(msg))))
    monkeypatch.setattr(ae, 'bybit', _fake_bybit)
    monkeypatch.setattr(bybit_ws, 'REGIME_LONG_ENABLED', True, raising=False)
    monkeypatch.setattr(ae, '_get_regime_params', lambda: (
        {'min_score': 25, 'entry_discount': 1.0, 'aggression': 1.0}, 'RANGE', 0.8))
    monkeypatch.setattr(ae, 'scan_universe', lambda: list(state['universe']))
    monkeypatch.setattr(ae, '_ticker_lines_for', lambda uni: dict(state['ticker_lines']))
    monkeypatch.setattr(ae, '_get_bb_ws', lambda s, i='D': dict(BB))
    monkeypatch.setattr(ae, 'get_bb_data', lambda s, i='D': dict(BB))
    monkeypatch.setattr(
        ae, 'full_score_coin',
        lambda sym, bb, line: (dict(state['scores'][sym])
                               if state['scores'].get(sym) else None))
    monkeypatch.setattr(ae, '_filter_by_mtf_confluence', lambda scored, d: scored)
    monkeypatch.setattr(ae, 'settle_pending_entries', lambda *a, **k: [])
    monkeypatch.setattr(ae, '_load_cooldown', dict)
    monkeypatch.setattr(ae, '_open_entry_symbols', lambda: set())
    monkeypatch.setattr(ae, '_get_symbol_param', lambda sym, key, default: default)
    monkeypatch.setattr(ae, '_calc_rsi', lambda sym, period=14: 30)
    monkeypatch.setattr(ae, '_strategy_leverage', lambda side='Buy': 3)
    monkeypatch.setattr(ae, '_live_bid', lambda sym: state['bid'])
    monkeypatch.setattr(ae, 'apply_entry_leverage', lambda sym, side='Buy': 3)
    monkeypatch.setattr(ae, 'verify_leverage', lambda sym, lev: None)
    monkeypatch.setattr(ae, 'learn_position_idx', lambda sym, idx: None)
    monkeypatch.setattr(ae, 'account_wallet', lambda: {'available': 10_000.0})
    monkeypatch.setattr(ae, '_count_today_entries', lambda: 0)
    monkeypatch.setattr(ae, 'ML_ENABLED', False, raising=False)
    monkeypatch.setattr(ae, 'MAX_POSITION_VALUE', 10**9, raising=False)
    monkeypatch.setattr(ae, '_gate_market_context', lambda *a, **k: {
        'last_close': PRICE, 'data_age_s': 60.0, 'adv_usd': 1e8})
    monkeypatch.setattr(ae, '_gate_check_for_long', lambda sym, price, bb2, ctx=None: (
        {'verdict': 'GO', 'qty': 0.0, 'reasons': ['stub GO'], 'metrics': {}},
        {'stop': PRICE * 0.9, 'target': BB['middle'], 'p_win': 0.5}))
    monkeypatch.setattr(ae, '_gate_day_pnl_pct', lambda: 0.0)

    def _place_order(*a, **k):
        orders.append({'args': a, 'kwargs': dict(k)})
        return {'retCode': 0}

    monkeypatch.setattr(ae, 'place_order', _place_order)
    # SIZING FLOOR: маржа 0 при score ниже порога сайзинга (как _score_multiplier).
    monkeypatch.setattr(
        ae, 'margin_for_strategy',
        lambda strategy, score=5.5, symbol=None, **k: (
            0.0 if score < 5.5 else state['margin']))

    monkeypatch.setattr(auto_tp, '_get_qty_limits', lambda s: state['qty_limits'])
    monkeypatch.setattr(volatility_filter, 'is_high_volatility', lambda s: (False, 1.0, ''))
    monkeypatch.setattr(volatility_filter, 'volatility_scale', lambda s: 1.0)
    monkeypatch.setattr(risk_manager, 'check_symbol_concentration',
                        lambda s, m, p: (True, '', 0.0))
    monkeypatch.setattr(chase_guard, 'is_chasing', lambda closes, pct, look: False)
    monkeypatch.setattr(trade_limits, 'allow_by_daily_count', lambda today, mx: (True, ''))
    monkeypatch.setattr(volume_filter, 'volume_ok', lambda s: (True, ''))
    monkeypatch.setattr(orderbook_filter, 'should_enter_by_imbalance',
                        lambda s, side, r: state['ob'])
    monkeypatch.setattr(orderbook_filter, 'get_orderbook_imbalance', lambda s: 0.42)
    monkeypatch.setattr(entry_judge, 'should_enter', lambda **kw: (True, ''))

    monkeypatch.setattr(position_sizing, 'get_deposit', lambda: state['capital'])
    monkeypatch.setattr(position_sizing, 'get_atr', lambda *a, **k: 0.0421)
    monkeypatch.setattr(position_sizing, '_p',
                        lambda key, default=None, *a, **k: default)

    monkeypatch.setattr(calibration, 'record_call',
                        lambda call: recorded.append(call) or 'stub')
    monkeypatch.setattr(calibration, 'resolved_calls_count', lambda: 0)

    monkeypatch.setattr(self_learn, 'get_streak_status', lambda: {
        'size_multiplier': 1.0, 'blocked': False,
        'consecutive_losses': 0, 'remaining_hours': 0})
    monkeypatch.setattr(self_learn, 'get_canary_param', lambda k, d, **kw: d)
    monkeypatch.setattr(self_learn, 'get_session_modifier', lambda k: 1.0)
    monkeypatch.setattr(self_learn, 'get_symbol_params', lambda sym, k, d: d)
    monkeypatch.setattr(self_learn, 'pick_bandit_params', lambda r: (None, 0))
    monkeypatch.setattr(self_learn, 'should_use_canary', lambda: False)
    monkeypatch.setattr(self_learn, 'mark_canary_entry', lambda *a, **k: None)
    monkeypatch.setattr(self_learn, 'record_arm_assignment', lambda *a, **k: None)

    from types import SimpleNamespace

    def _snapshot(result):
        return {
            'return': [_mask(x) for x in result],
            'logs': [_mask(line) for line in logs],
            'orders': [{
                'args': [_mask(x) for x in o['args']],
                'kwargs': {k: _mask(v) for k, v in o['kwargs'].items()},
            } for o in orders],
        }

    return SimpleNamespace(
        ae=ae, logs=logs, orders=orders, alerts=alerts, recorded=recorded,
        state=state, tmp_path=tmp_path, monkeypatch=monkeypatch,
        run=lambda: _snapshot(ae.auto_entry_scan({})),
        text=lambda: '\n'.join(logs),
    )


# ── 1. пустой рынок / пустой список кандидатов ────────────────────────────
def test_empty_universe_gives_no_entry(scan):
    """Универсум пуст → ни скоринга, ни логов «Авто-вход», возврат []."""
    scan.state['universe'] = []
    snap = scan.run()

    assert snap['return'] == []
    assert snap['orders'] == []
    assert not any('Авто-вход' in line for line in scan.logs)
    assert snap == {
        'return': [],
        'logs': ['⏱ scan timings: score=<N>s confluence=<N>s (<N> симв)'],
        'orders': [],
    }


def test_symbol_without_ticker_line_is_not_scored(scan):
    """Символ без строки тикера → ни скоринга, ни ордера (golden)."""
    scan.state['ticker_lines'] = {}
    snap = scan.run()

    assert snap == {
        'return': [],
        'logs': ['⏱ scan timings: score=<N>s confluence=<N>s (<N> симв)'],
        'orders': [],
    }


# ── 2. SCORE FLOOR: маржа 0 из-за низкого score ───────────────────────────
def test_score_floor_logs_once_and_skips(scan):
    """score 26/55 проходит min_score режима (25), но нормализованный 5.2 < 5.5."""
    scan.state['scores'][SYM] = {
        'symbol': SYM, 'score': 26, 'max_score': 55, 'bb_pos': 10.0,
        'breakdown': 'bb15+vol10', 'cur': PRICE, 'rsi': 30,
    }
    snap = scan.run()

    assert snap['return'] == []
    assert snap['orders'] == []
    floor_lines = [line for line in scan.logs if 'SCORE FLOOR' in line]
    assert len(floor_lines) == 1, scan.text()
    assert snap == {
        'return': [],
        'logs': [
            '⏱ scan timings: score=<N>s confluence=<N>s (<N> симв)',
            ('🎯 SCORE FLOOR SOLUSDT: score=<N>/<N> (< <N> норм. порога сайзинга) '
             '— маржа <N>, вход пропущен'),
        ],
        'orders': [],
    }


# ── 3. OB BLOCK: стакан блокирует вход ────────────────────────────────────
def test_orderbook_imbalance_block(scan):
    """score проходит, но OB-фильтр режет (imbalance ниже порога) → ордера нет."""
    scan.state['ob'] = (False, 'imbalance 0.42 < 0.45')
    snap = scan.run()

    assert snap['return'] == []
    assert snap['orders'] == []
    ob_lines = [line for line in scan.logs if 'OB BLOCK' in line]
    assert len(ob_lines) == 1, scan.text()
    assert any('📊 OB BLOCK SOLUSDT: imbalance <N> < <N>' in ln for ln in snap['logs'])
    assert snap == {
        'return': [],
        'logs': [
            '⏱ scan timings: score=<N>s confluence=<N>s (<N> симв)',
            '📊 OB BLOCK SOLUSDT: imbalance <N> < <N>',
        ],
        'orders': [],
    }


# ── 4. CONC CAP: маржа урезана бюджетом концентрации ──────────────────────
def test_conc_cap_trims_margin_and_qty(scan):
    """equity $500 → бюджет 5% = $25; маржа $100 урезана до $25, qty от неё."""
    scan.state['capital'] = 500.0
    snap = scan.run()

    assert len(snap['orders']) == 1, scan.text()
    conc_lines = [line for line in scan.logs if 'CONC CAP' in line]
    assert len(conc_lines) == 1, scan.text()
    assert any('CONC CAP SOLUSDT: маржа $<N> → $<N>' in ln for ln in snap['logs'])

    # Точные аргументы ордера: маржа $25 × плечо 3 / цена $0.745 = 100.67
    # → floor по шагу 1.0 = 100.0 (вход PostOnly, idx 0).
    call = scan.orders[0]
    assert call['args'] == (SYM, 'Buy', 'Limit', 100.0, PRICE)
    assert call['kwargs'] == {
        'position_idx': 0, 'time_in_force': 'PostOnly',
        'order_link_id': call['kwargs']['order_link_id'],
    }
    assert call['kwargs']['order_link_id'].startswith('ae_solusdt_')
    assert snap == {
        'return': [('🤖 Авто-вход SOLUSDT @ $<N> — <N> шт, плечо <N>x '
                    '(score=<N>/<N> BB=<N>% bb15+vol10 | рынок: 📊 RANGE)')],
        'logs': [
            '⏱ scan timings: score=<N>s confluence=<N>s (<N> симв)',
            '✂️ CONC CAP SOLUSDT: маржа $<N> → $<N> (бюджет <N>% от $<N>)',
            '🧮 GATE [log] SOLUSDT: GO — stub GO',
            'Авто-вход SOLUSDT @ $<N> score=<N> BB=<N>%',
        ],
        'orders': [{
            'args': [SYM, 'Buy', 'Limit', '<N>', '<N>'],
            'kwargs': {'position_idx': '<N>', 'time_in_force': 'PostOnly',
                       'order_link_id': 'ae_solusdt_<N>'},
        }],
    }


# ── 5. SIZING FLOOR: базовый размер ниже minOrderQty ──────────────────────
def test_sizing_floor_below_min_order_qty(scan):
    """minOrderQty 1000 > qty 100 → ордер не ставится, в логе SIZING FLOOR."""
    scan.state['qty_limits'] = (1.0, 1000.0)
    snap = scan.run()

    assert snap['return'] == []
    assert snap['orders'] == []
    floor_lines = [line for line in scan.logs if 'SIZING FLOOR' in line]
    assert len(floor_lines) == 1, scan.text()
    assert snap == {
        'return': [],
        'logs': [
            '⏱ scan timings: score=<N>s confluence=<N>s (<N> симв)',
            ('⚠️ SIZING FLOOR SOLUSDT: margin=$<N> × leverage=<N>x = notional $<N> '
             'при price=$<N> — базовый размер < minOrderQty, вход пропущен '
             '(streak не при чём)'),
        ],
        'orders': [],
    }
