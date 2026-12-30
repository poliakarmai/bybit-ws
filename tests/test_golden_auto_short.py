"""Golden (characterization) тесты `auto_short.check_auto_short`.

Фиксируют ТЕКУЩЕЕ поведение 517-строчной функции ДО рефакторинга: какая ветка
сработала, какие строки ушли в `log_event`/`add_alert` и с какими аргументами
вызван `bybit('POST', '/v5/order/create', ...)`. Числа в снапшоте маскируются
(`<N>`), поэтому golden не дрейфует от правки конфига.

Сеть и боевые файлы не трогаются: `bybit`, `fetch_orders`, `account_wallet`,
`set_leverage`, `verify_leverage`, `_get_bb_ws`, `_check_short_mtf`,
`margin_for_strategy`, `log_event`, `add_alert` — заглушки; `SHORT_STATE_FILE`,
`state_db.db`, `file_utils.LOCK_DIR`, `shadow_logger.log_candidate` — в `tmp_path`.
"""
import os
import re
import sys

os.environ.setdefault('BYBIT_LOG_SILENT', '1')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

SYM_A = 'SOLUSDT'      # Tier A, живой кандидат
SYM_BANNED = 'EULUSDT'   # в risk.banned_symbols (config.yaml)
SYM_ONE_WAY = 'XRPUSDT'  # в tiers.one_way
SYM_LIVE = 'LTCUSDT'     # уже в positions
PRICE = 118.0
BB = {'lower': 100.0, 'middle': 110.0, 'upper': 120.0, 'bb_width': 5.0}
FIXED_TS = 1_800_000_000.0

_NUM = re.compile(r'(?<![A-Za-z0-9])\d+(?:\.\d+)?')


def _mask(value) -> str:
    """Цены/объёмы/score/таймстемпы → <N>: снапшот не зависит от чисел."""
    return _NUM.sub('<N>', str(value))


def _ticker(sym, *, turnover='600000000', last='118', chg='0.01', funding='-0.0003'):
    return {
        'symbol': sym, 'turnover24h': turnover, 'lastPrice': last,
        'price24hPcnt': chg, 'fundingRate': funding,
    }


def _weekly(up: bool):
    """Недельные свечи (новые первыми) для WK10-гейта.

    up=True → последняя закрытая неделя >= SMA10 предыдущих → недельный бык
    (SHORT заблокирован). up=False → не бык (гейт пропускает).
    """
    base_ts = 1_700_000_000_000
    if up:
        closes = [120.0, 120.0] + [90.0] * 10
    else:
        closes = [90.0, 90.0] + [120.0] * 10
    return [[base_ts - i * 604_800_000, '0', '0', '0', str(c), '0', '0']
            for i, c in enumerate(closes)]


@pytest.fixture()
def short(monkeypatch, tmp_path):
    """check_auto_short с заглушками на всех внешних вызовах."""
    import bybit_ws
    import bybit_ws.auto_entry as aentry
    import bybit_ws.auto_short as ashort
    from bybit_ws import (
        correlation,
        entry_judge,
        file_utils,
        risk_manager,
        shadow_logger,
        state_db,
        symbol_blacklist,
        volatility_filter,
        volume_filter,
    )
    from bybit_ws.journal import self_learn

    # Все файлы и БД — только в tmp_path (guard tests/test_no_prod_db_writes.py).
    monkeypatch.setattr(ashort, 'SHORT_STATE_FILE', str(tmp_path / 'short_positions.json'))
    monkeypatch.setattr(ashort, 'db', state_db.StateDB(str(tmp_path / 'state.db')))
    monkeypatch.setattr(state_db, 'db', state_db.StateDB(str(tmp_path / 'state_db2.db')))
    monkeypatch.setattr(file_utils, 'LOCK_DIR', str(tmp_path / 'flocks'))

    logs, alerts, posts, get_calls, order_calls = [], [], [], [], []
    state = {
        'tickers': [],
        'weekly_up': False,
        'bb': dict(BB),
        'positions': {},
        'available': 1000.0,
        'order_resp': {'retCode': 0, 'result': {'orderId': 'o1'}},
        'ts_resp': {'retCode': 0, 'result': {}},
        'size_limits': (1.0, 1.0),
        'score': None,
    }

    def fake_bybit(method, path, body=None, *a, **kw):
        if method == 'GET':
            get_calls.append(path)
        if 'tickers' in path:
            return {'retCode': 0, 'result': {'list': [dict(t) for t in state['tickers']]}}
        if 'kline' in path:
            return {'retCode': 0, 'result': {'list': _weekly(state['weekly_up'])}}
        if 'instruments-info' in path:
            return {'retCode': 0, 'result': {'list': [{'lotSizeFilter': {
                'qtyStep': str(state['size_limits'][0]),
                'minOrderQty': str(state['size_limits'][1])}}]}}
        if path == '/v5/order/create':
            order_calls.append({'body': body, 'kwargs': dict(kw)})
            posts.append(('order', body))
            return dict(state['order_resp'])
        if 'trading-stop' in path:
            posts.append(('trading-stop', body))
            return dict(state['ts_resp'])
        return {'retCode': 0, 'result': {'list': []}}

    class _FakeTime:
        @staticmethod
        def time():
            return FIXED_TS

    monkeypatch.setattr(ashort, 'time', _FakeTime)
    monkeypatch.setattr(ashort, 'log_event', lambda msg: logs.append(str(msg)))
    monkeypatch.setattr(ashort, 'add_alert', lambda level, msg: alerts.append(
        (level, str(msg))))
    monkeypatch.setattr(ashort, 'bybit', fake_bybit)
    monkeypatch.setattr(ashort, '_get_bb_ws', lambda sym, interval='D': dict(state['bb']))
    monkeypatch.setattr(ashort, '_check_short_mtf', lambda sym: None)
    monkeypatch.setattr(ashort, 'margin_for_strategy', lambda *a, **k: 10.0)
    monkeypatch.setattr(ashort, 'fetch_orders', dict)
    monkeypatch.setattr(ashort, 'account_wallet', lambda: {'available': state['available']})
    monkeypatch.setattr(ashort, 'set_leverage', lambda sym, lev: True)
    monkeypatch.setattr(ashort, 'verify_leverage', lambda sym, lev: None)
    monkeypatch.setattr(ashort, 'learn_position_idx', lambda sym, idx: None)
    monkeypatch.setattr(ashort, '_count_up_days', lambda sym: 5)

    monkeypatch.setattr(bybit_ws, 'REGIME_SHORT_ENABLED', True, raising=False)
    monkeypatch.setattr(aentry, '_get_regime_params', lambda: (
        {'min_score': 25, 'entry_discount': 1.0, 'aggression': 1.0}, 'RANGE', 0.8))
    monkeypatch.setattr(aentry, '_calc_rsi', lambda sym, period=14: 30)

    monkeypatch.setattr(volatility_filter, 'is_high_volatility', lambda s: (False, 1.0, ''))
    monkeypatch.setattr(volatility_filter, 'volatility_scale', lambda s: 1.0)
    monkeypatch.setattr(volume_filter, 'volume_ok', lambda s: (True, ''))
    monkeypatch.setattr(entry_judge, 'should_enter', lambda **kw: (True, ''))
    monkeypatch.setattr(risk_manager, 'check_symbol_concentration',
                        lambda s, m, p: (True, '', 0.0))
    monkeypatch.setattr(correlation, 'max_corr_with_open', lambda s, p: (0.0, ''))
    monkeypatch.setattr(symbol_blacklist, 'is_blacklisted', lambda sym, path=None: False)
    monkeypatch.setattr(shadow_logger, 'log_candidate', lambda *a, **k: None)

    monkeypatch.setattr(self_learn, 'get_canary_param', lambda k, d, **kw: d)
    monkeypatch.setattr(self_learn, 'get_symbol_params', lambda sym, k, d: d)
    monkeypatch.setattr(self_learn, 'should_use_canary', lambda: False)
    monkeypatch.setattr(self_learn, 'mark_canary_entry', lambda *a, **k: None)

    from types import SimpleNamespace

    def _snapshot(result):
        return {
            'return': [_mask(x) for x in result],
            'logs': [_mask(line) for line in logs],
            'alerts': [(level, _mask(msg)) for level, msg in alerts],
            'posts': [(kind, {k: _mask(v) for k, v in (body or {}).items()})
                      for kind, body in posts],
        }

    return SimpleNamespace(
        ashort=ashort, logs=logs, alerts=alerts, posts=posts,
        get_calls=get_calls, order_calls=order_calls,
        state=state, tmp_path=tmp_path, monkeypatch=monkeypatch,
        run=lambda: _snapshot(ashort.check_auto_short(state['positions'])),
        text=lambda: '\n'.join(logs),
    )


# ── 1. режимный флаг SHORT выключен ───────────────────────────────────────
def test_regime_short_disabled_returns_empty(short, monkeypatch):
    """REGIME_SHORT_ENABLED=False → сразу [], тикеры не запрашиваются."""
    import bybit_ws

    monkeypatch.setattr(bybit_ws, 'REGIME_SHORT_ENABLED', False)
    short.state['tickers'] = [_ticker(SYM_A)]
    snap = short.run()

    assert snap == {
        'return': [],
        'logs': ['🚫 REGIME_AUTO: SHORT отключён по режиму рынка'],
        'alerts': [],
        'posts': [],
    }
    assert short.get_calls == [], 'при выключенном флаге не должно быть запросов'


# ── 2. лимит одновременных SHORT исчерпан ─────────────────────────────────
def test_max_shorts_reached_no_tickers_request(short):
    """3 открытых SHORT (MAX_SHORTS=3) → [] ДО запроса тикеров."""
    short.state['positions'] = {
        'AAAUSDT': {'side': 'Sell'}, 'BBBUSDT': {'side': 'Sell'},
        'CCCUSDT': {'side': 'Sell'},
    }
    short.state['tickers'] = [_ticker(SYM_A)]
    snap = short.run()

    assert snap == {'return': [], 'logs': [], 'alerts': [], 'posts': []}
    assert short.get_calls == [], 'при исчерпанном лимите тикеры не запрашиваются'


# ── 3. фильтр кандидатов: BANNED / live_syms / ONE_WAY ────────────────────
def test_candidates_exclude_banned_live_and_one_way(short):
    """Все кандидаты отфильтрованы (banned / позиция / one-way) → []."""
    short.state['positions'] = {SYM_LIVE: {'side': 'Buy'}}
    short.state['tickers'] = [
        _ticker(SYM_BANNED, turnover='900000000'),
        _ticker(SYM_LIVE, turnover='800000000'),
        _ticker(SYM_ONE_WAY, turnover='700000000'),
    ]
    snap = short.run()

    assert snap == {'return': [], 'logs': [], 'alerts': [], 'posts': []}
    ticker_calls = [p for p in short.get_calls if 'tickers' in p]
    assert ticker_calls == ['/v5/market/tickers?category=linear']


# ── 4. WK10-гейт: недельный бык блокирует SHORT Tier A/B ──────────────────
def test_wk10_gate_blocks_weekly_bull(short):
    """Перегретый A/B-кандидат в недельном быке → блок + сводка WK10."""
    short.state['weekly_up'] = True
    short.state['tickers'] = [_ticker(SYM_A)]
    snap = short.run()

    assert snap['return'] == []
    assert snap['posts'] == []
    assert snap == {
        'return': [],
        'logs': [('🌙 WK10: <N> перегретых A/B-кандидатов лишились SHORT '
                  '(недельный бык): SOLUSDT')],
        'alerts': [],
        'posts': [],
    }
    # dry-spell штраф ушёл в state-файл в tmp (не в боевой short_positions.json)
    saved = (short.tmp_path / 'short_positions.json')
    assert saved.exists() and 'SOLUSDT' in saved.read_text()


# ── 5. отсев по скору (оборот ниже порога скоринга) ───────────────────────
def test_low_turnover_gives_low_score_and_skip(short):
    """Оборот < $1M → short_score_coin=None → score 35 < min_score 40 → пропуск."""
    short.state['tickers'] = [_ticker(SYM_A, turnover='500000')]
    snap = short.run()

    assert snap['return'] == []
    assert snap['posts'] == []
    assert snap == {
        'return': [],
        'logs': ['🚫 auto_short: SOLUSDT score=<N> < <N> — пропускаю (overtrading)'],
        'alerts': [],
        'posts': [],
    }


# ── 6. успешный шорт Tier A/B: форма ордера и action ──────────────────────
def test_successful_short_tier_ab_order_shape(short):
    """Полный успешный путь: лимитка Sell PostOnly + trading-stop + action."""
    short.state['tickers'] = [_ticker(SYM_A)]
    snap = short.run()

    assert snap['return'] == [SYM_A]
    order_posts = [b for kind, b in short.posts if kind == 'order']
    assert len(order_posts) == 1, short.text()
    body = order_posts[0]
    assert body == {
        'category': 'linear',
        'symbol': SYM_A,
        'side': 'Sell',
        'orderType': 'Limit',
        'qty': '1.0',
        'price': '120.4',
        'positionIdx': 0,
        'timeInForce': 'PostOnly',
        'orderLinkId': 'as_solusdt_1800000000',
    }

    ts_posts = [b for kind, b in short.posts if kind == 'trading-stop']
    assert len(ts_posts) == 1, short.text()
    assert ts_posts[0]['category'] == 'linear'
    assert ts_posts[0]['symbol'] == SYM_A
    assert ts_posts[0]['stopLoss'] == '121.5'      # 118 × 1.03 → tick 0.1
    assert ts_posts[0]['takeProfit'] == '110.0'    # middle BB
    assert ts_posts[0]['slTriggerBy'] == 'MarkPrice'
    assert ts_posts[0]['tpTriggerBy'] == 'MarkPrice'

    assert snap == {
        'return': ['SOLUSDT'],
        'logs': [('🔴 SHORT SOLUSDT: вход $<N> лимит $<N> ×<N> (<N>x) | score=<N> '
                  'BB=<N>% | SL $<N> (+<N>%) | TP $<N>')],
        'alerts': [('ENTRY', ('🔴 SHORT SOLUSDT: вход $<N> лимит $<N> ×<N> (<N>x) | '
                              'score=<N> BB=<N>% | SL $<N> (+<N>%) | TP $<N>'))],
        'posts': [
            ('order', {'category': 'linear', 'symbol': 'SOLUSDT', 'side': 'Sell',
                       'orderType': 'Limit', 'qty': '<N>', 'price': '<N>',
                       'positionIdx': '<N>', 'timeInForce': 'PostOnly',
                       'orderLinkId': 'as_solusdt_<N>'}),
            ('trading-stop', {'category': 'linear', 'symbol': 'SOLUSDT',
                              'positionIdx': '<N>', 'takeProfit': '<N>',
                              'tpTriggerBy': 'MarkPrice', 'stopLoss': '<N>',
                              'slTriggerBy': 'MarkPrice'}),
        ],
    }
    saved = (short.tmp_path / 'short_positions.json')
    assert saved.exists() and 'SOLUSDT' in saved.read_text()


# ── 7. отказ биржи на trading-stop: no_sl в state, вход всё равно записан ─
def test_trading_stop_reject_marks_no_sl(short):
    """trading-stop retCode!=0 → no_sl=True, алерт SL, но action всё равно есть."""
    short.state['tickers'] = [_ticker(SYM_A)]
    short.state['ts_resp'] = {'retCode': 10001, 'retMsg': 'rejected'}
    snap = short.run()

    assert snap['return'] == [SYM_A]
    assert any('TRADING-STOP SOLUSDT' in line for line in snap['logs'])
    assert any(level == 'SL' for level, _ in snap['alerts'])
    state = short.ashort._load_state()
    assert state[SYM_A]['no_sl'] is True


def test_vol_block_short(short):
    """VOL BLOCK: volume_ok=False → ордер не выставляется."""
    from bybit_ws import volume_filter

    short.state['tickers'] = [_ticker(SYM_A)]
    short.monkeypatch.setattr(volume_filter, 'volume_ok', lambda s: (False, 'turnover_ok'))
    snap = short.run()

    assert snap['return'] == []
    assert snap['posts'] == []
    assert short.order_calls == []
    assert any('📊 VOL BLOCK' in line for line in snap['logs'])


def test_entry_judge_block_short(short):
    """ENTRY JUDGE BLOCK: should_enter=False → ордер не выставляется."""
    from bybit_ws import entry_judge

    short.state['tickers'] = [_ticker(SYM_A)]
    short.monkeypatch.setattr(entry_judge, 'should_enter', lambda **kw: (False, 'revise'))
    snap = short.run()

    assert snap['return'] == []
    assert snap['posts'] == []
    assert short.order_calls == []
    assert any('🧑‍⚖️ ENTRY JUDGE BLOCK SHORT' in line for line in snap['logs'])


def test_conc_block_short(short):
    """CONC BLOCK: check_symbol_concentration=False → ордер не выставляется."""
    from bybit_ws import risk_manager

    short.state['tickers'] = [_ticker(SYM_A)]
    short.monkeypatch.setattr(risk_manager, 'check_symbol_concentration',
                              lambda s, m, p: (False, 'concat', 0.0))
    snap = short.run()

    assert snap['return'] == []
    assert snap['posts'] == []
    assert short.order_calls == []
    assert any('⚠️ CONC BLOCK SHORT' in line for line in snap['logs'])


def test_corr_block_short(short):
    """CORR BLOCK: max_corr_with_open > 0.85 → ордер не выставляется."""
    from bybit_ws import correlation

    short.state['tickers'] = [_ticker(SYM_A)]
    short.state['positions'] = {'BTCUSDT': {'side': 'Buy'}}
    short.monkeypatch.setattr(correlation, 'max_corr_with_open', lambda s, p: (0.95, 'BTCUSDT'))
    snap = short.run()

    assert snap['return'] == []
    assert snap['posts'] == []
    assert short.order_calls == []
    assert any('🔗 CORR SHORT' in line for line in snap['logs'])
