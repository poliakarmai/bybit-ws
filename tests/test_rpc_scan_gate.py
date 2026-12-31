"""Тесты RPC /scan v5.1: полный скоринг + гейт-вердикты.

Без сети: ws_client/api monkeypatch'ятся. Проверяются контракты:
- уровни гейт-плана == конвенции, которые бот показывает юзеру;
- fail-closed ATR (нет свечей → NO-GO с причиной, а не выдуманный ATR);
- авто-пропуски скоринга (tier E, BB вне зоны, оборот);
- gate-поле у каждого сигнала топ-N.
"""

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bybit_ws.rpc_trade as rt

# ВАЖНО: ws_client/api резолвим ВНУТРИ тестов, не на уровне модуля:
# test_kill_switch / test_position_idx пилят sys.modules['bybit_ws.*'] —
# ранняя привязка может указывать на осиротевший объект, а rt._fetch_atr_and_age
# резолвит `.ws_client` заново на каждом вызове (full-run: patch мимо →
# настоящие BTC-клайны → ATR ~3942 вместо 2).


# ── build_scan_gate_plan: конвенции уровней ──

def test_plan_long_levels_match_bot_convention():
    """LONG: entry=lower*0.97, stop=lower*0.93 (auto_sl), target=middle."""
    s = {'mode': 'LONG', 'lower_bb': 100.0, 'middle_bb': 120.0,
         'upper_bb': 140.0, 'price': 110.0, 'turnover': 5e8}
    plan = rt.build_scan_gate_plan(s, capital=500.0, tf_seconds=86400.0,
                                   atr=5.0, data_age_s=100.0,
                                   day_pnl_pct=0.0, resolved_calls=0)
    assert plan['side'] == 'long'
    assert plan['entry'] == pytest.approx(97.0)      # 100 * 0.97
    assert plan['stop'] == pytest.approx(93.0)       # 100 * 0.93
    assert plan['target'] == 120.0
    assert plan['atr'] == 5.0
    assert plan['capital'] == 500.0
    assert plan['last_close'] == plan['entry']       # лимитный вход: погоня структурно ноль


def test_plan_short_stop_deterministic_by_tier():
    """SHORT: stop=entry*(1+5% C/D, 7% S/A/B), entry=price*1.02."""
    s_c = {'mode': 'SHORT', 'price': 50.0, 'middle_bb': 40.0, 'tier': 'C'}
    plan_c = rt.build_scan_gate_plan(s_c, 500.0, 86400.0, 1.0, 100.0, 0.0, 0)
    assert plan_c['side'] == 'short'
    assert plan_c['entry'] == pytest.approx(51.0)    # 50 * 1.02
    assert plan_c['stop'] == pytest.approx(51.0 * 1.05)

    s_a = {'mode': 'SHORT', 'price': 50.0, 'middle_bb': 40.0, 'tier': 'A'}
    plan_a = rt.build_scan_gate_plan(s_a, 500.0, 86400.0, 1.0, 100.0, 0.0, 0)
    assert plan_a['stop'] == pytest.approx(51.0 * 1.07)


def test_plan_atr_none_is_nan_fail_closed():
    s = {'mode': 'LONG', 'lower_bb': 100.0, 'middle_bb': 120.0, 'price': 110.0}
    plan = rt.build_scan_gate_plan(s, 500.0, 86400.0, None, 100.0, 0.0, 0)
    assert math.isnan(plan['atr'])                   # гейт → NO-GO 'atr отсутствует'


def test_plan_levels_pass_gate_sanity():
    """Здоровый LONG-план (stop<entry<target) проходит уровневое правило гейта."""
    from bybit_ws import gate
    s = {'mode': 'LONG', 'lower_bb': 100.0, 'middle_bb': 130.0,
         'upper_bb': 160.0, 'price': 110.0, 'turnover': 5e8, 'funding': 0.0}
    plan = rt.build_scan_gate_plan(s, 1000.0, 86400.0, atr=4.0,
                                   data_age_s=60.0, day_pnl_pct=-0.5,
                                   resolved_calls=0)
    res = gate.check(plan)
    assert res['verdict'] in ('GO', 'GO SMALLER')    # не NO-GO на здоровом плане


# ── _score_candidate: полный скоринг с monkeypatch кеша ──

def test_score_candidate_tier_e_skipped(monkeypatch):
    import bybit_ws.ws_client as wc
    monkeypatch.setattr(wc, 'get_bb', lambda sym, tf='D': None)
    monkeypatch.setattr(wc, 'get_kline', lambda sym, tf='D': None)
    cands = []
    rt.RpcTradeMixin()._score_candidate(
        cands, 'NOSUCHUSDT', {'bb_pct': 20.0, 'bb_lower': 10.0,
                              'bb_upper': 30.0, 'bb_sma': 20.0},
        20.0, 'long', 'D', turnover=5e8)
    assert cands == []                               # tier E → авто-пропуск


def test_score_candidate_long_scored(monkeypatch):
    import bybit_ws.ws_client as wc
    monkeypatch.setattr(wc, 'get_bb', lambda sym, tf='D': None)
    monkeypatch.setattr(wc, 'get_kline', lambda sym, tf='D': None)
    cands = []
    rt.RpcTradeMixin()._score_candidate(
        cands, 'BTCUSDT',
        {'bb_pct': 15.0, 'bb_lower': 90.0, 'bb_upper': 130.0,
         'bb_sma': 110.0, 'bb_width': 36.4, 'bb_rsi': 25.0,
         'bb_down_days': 4},
        100.0, 'long', 'D', turnover=5e8, funding=0.00001)
    assert len(cands) == 1
    c = cands[0]
    assert c['score'] >= 3.5                         # порог long-скоринга
    assert c['tier'] == 'S'
    assert c['down_days'] == 4
    assert c['rsi'] == 25.0
    assert c['mode'] == 'LONG'


def test_score_candidate_autoskip_overheated_long(monkeypatch):
    """BB > 80% → авто-пропуск LONG-кандидата (даже при force)."""
    import bybit_ws.ws_client as wc
    monkeypatch.setattr(wc, 'get_bb', lambda sym, tf='D': None)
    monkeypatch.setattr(wc, 'get_kline', lambda sym, tf='D': None)
    cands = []
    rt.RpcTradeMixin()._score_candidate(
        cands, 'BTCUSDT', {'bb_pct': 85.0, 'bb_sma': 100.0},
        120.0, 'long', 'D', turnover=5e8, force=True)
    assert cands == []


# ── _fetch_atr_and_age: fail-closed ──

def test_fetch_atr_fail_closed_no_klines(monkeypatch):
    import bybit_ws.ws_client as wc
    monkeypatch.setattr(wc, 'get_kline', lambda sym, tf='D': None)

    class _Api:
        @staticmethod
        def bybit(method, path, **kw):
            return {'retCode': -1, 'retMsg': 'offline'}

    import bybit_ws.api as api_mod
    monkeypatch.setattr(api_mod, 'bybit', _Api.bybit)
    atr, age = rt._fetch_atr_and_age('BTCUSDT', 'D', 86400.0)
    assert atr is None
    assert math.isinf(age)                           # гейт → NO-GO, не выдумка


def test_fetch_atr_from_cache(monkeypatch):
    """ATR считается по кешу; возраст — от конца последнего закрытого бара."""
    import time as _t

    import bybit_ws.ws_client as wc
    now_ms = _t.time() * 1000
    day_ms = 86_400_000
    # 20 закрытых дневных баров: high=close+1, low=close-1 → TR=2.
    # Сдвиг на полдня: последний бар закрыт ~0.5×TF назад — возраст
    # детерминированно в (0, TF), без хрупкой границы «ровно сейчас».
    klines = [[now_ms - (20 - i) * day_ms - day_ms // 2,
               99.0, 101.0, 99.0, 100.0, 1000.0]
              for i in range(20)]
    monkeypatch.setattr(wc, 'get_kline', lambda sym, tf='D': klines)
    atr, age = rt._fetch_atr_and_age('BTCUSDT', 'D', 86400.0)
    assert atr == pytest.approx(2.0)                 # TR = max(2, 2, 2) = 2
    assert 0 < age < 86400                           # закрытый бар, возраст < TF


# ── _attach_gate_verdicts: gate-поле у сигналов ──

def test_attach_gate_verdicts_shape(monkeypatch, tmp_path):
    monkeypatch.setattr(rt, '_fetch_atr_and_age',
                        lambda sym, interval, tf: (4.0, 60.0))
    monkeypatch.setattr('bybit_ws.journal.calibration.resolved_calls_count',
                        lambda: 0)
    import bybit_ws.auto_entry as ae
    monkeypatch.setattr(ae, '_gate_day_pnl_pct', lambda: -0.5)
    monkeypatch.setenv('TRADE_GATE_KILL_SWITCH', str(tmp_path / 'KILL'))

    cands = [{'symbol': 'BTCUSDT', 'mode': 'LONG', 'lower_bb': 90.0,
              'middle_bb': 110.0, 'price': 100.0, 'turnover': 5e8}]
    rt._attach_gate_verdicts(cands, 'D', {'capital': 500})
    g = cands[0]['gate']
    assert g['verdict'] in ('GO', 'GO SMALLER', 'NO-GO')
    assert isinstance(g['reasons'], list)
    assert isinstance(g['qty'], float)
    assert g['qty'] == 0.0 if g['verdict'] == 'NO-GO' else g['qty'] > 0