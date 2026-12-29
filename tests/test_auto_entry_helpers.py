"""Юнит-тесты хелперов, вынесенных из auto_entry_scan (T7, extract-method).

Каждый хелпер проверяется двумя сценариями: «проходит» и «блокирует».
Полные сценарии скана (логи, аргументы ордера) фиксирует golden —
tests/test_golden_auto_entry_scan.py, здесь только сам гейт.

Сеть и боевые файлы не трогаются: модули-фильтры и `log_event` — заглушки,
`state_db.db` — в tmp_path.
"""
import os
import sys

os.environ.setdefault('BYBIT_LOG_SILENT', '1')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from bybit_ws.auto_entry import (
    _chase_gate,
    _corr_gate,
    _daily_limit_gate,
    _ensemble_gate,
    _judge_gate,
    _ob_gate,
    _volume_gate,
)

SYM = 'SOLUSDT'
PRICE = 0.745
BB = {'lower': 0.745, 'middle': 0.885, 'upper': 1.0, 'cur': PRICE}
SIG = {'symbol': SYM, 'score': 40, 'bb_pos': 10.0, 'cur': PRICE, 'rsi': 30}


@pytest.fixture()
def ae(monkeypatch, tmp_path):
    """auto_entry с заглушками логов и tmp-БД (счётчик counterfactual)."""
    from bybit_ws import auto_entry, state_db

    logs = []
    monkeypatch.setattr(auto_entry, 'log_event', lambda msg: logs.append(str(msg)))
    monkeypatch.setattr(state_db, 'db', state_db.StateDB(str(tmp_path / 'state.db')))
    return auto_entry, logs


# ── 1. ансамбль RF+LSTM+RL ────────────────────────────────────────────────
def test_ensemble_gate_blocks_on_skip(ae, monkeypatch):
    """Ансамбль сказал «не входить» → skip, лог «Ensemble skip» внутри хелпера."""
    from bybit_ws import ensemble

    ae_mod, logs = ae
    monkeypatch.setattr(ae_mod, 'ML_ENABLED', True, raising=False)
    monkeypatch.setattr(
        ensemble, 'ensemble_should_enter',
        lambda signal, market: (False, 0.2, {'weighted_score': 0.12, 'threshold': 0.3}))

    decision, skip = _ensemble_gate(SYM, dict(SIG), dict(BB), 'RANGE', 0.8)

    assert decision is None and skip is True
    assert any('🤖 Ensemble skip SOLUSDT' in line for line in logs)


def test_ensemble_gate_passes_and_names_decision(ae, monkeypatch):
    """Ансамбль «входить» → skip=False, decision=Ensemble(<conf>)."""
    from bybit_ws import ensemble

    ae_mod, logs = ae
    monkeypatch.setattr(ae_mod, 'ML_ENABLED', True, raising=False)
    monkeypatch.setattr(
        ensemble, 'ensemble_should_enter',
        lambda signal, market: (True, 0.75, {'weighted_score': 0.9, 'threshold': 0.3}))

    decision, skip = _ensemble_gate(SYM, dict(SIG), dict(BB), 'RANGE', 0.8)

    assert skip is False
    assert decision == 'Ensemble(75%)'
    assert logs == []


# ── 2. Orderbook imbalance ────────────────────────────────────────────────
def test_ob_gate_blocks_and_logs_counterfactual(ae, monkeypatch):
    """imbalance ниже порога → False, лог OB BLOCK и запись counterfactual."""
    from bybit_ws import orderbook_filter

    _ae, logs = ae
    monkeypatch.setattr(orderbook_filter, 'should_enter_by_imbalance',
                        lambda sym, side, regime: (False, 'imbalance 0.42 < 0.45'))
    monkeypatch.setattr(orderbook_filter, 'get_orderbook_imbalance', lambda sym: 0.42)

    assert _ob_gate(SYM, dict(SIG), 'RANGE') is False
    assert any('📊 OB BLOCK SOLUSDT: imbalance 0.42 < 0.45' in ln for ln in logs)


def test_ob_gate_passes_without_logs(ae, monkeypatch):
    """imbalance в норме → True, ни одной строки в лог."""
    from bybit_ws import orderbook_filter

    _ae, logs = ae
    monkeypatch.setattr(orderbook_filter, 'should_enter_by_imbalance',
                        lambda sym, side, regime: (True, ''))
    monkeypatch.setattr(orderbook_filter, 'get_orderbook_imbalance', lambda sym: 0.42)

    assert _ob_gate(SYM, dict(SIG), 'RANGE') is True
    assert logs == []


# ── 3. Volume confirmation ────────────────────────────────────────────────
def test_volume_gate_blocks(ae, monkeypatch):
    """volume_ok=False → False, лог VOL BLOCK."""
    from bybit_ws import volume_filter

    _ae, logs = ae
    monkeypatch.setattr(volume_filter, 'volume_ok',
                        lambda sym: (False, 'vol 0.5 < 0.7×SMA'))

    assert _volume_gate(SYM) is False
    assert any('📊 VOL BLOCK SOLUSDT: vol 0.5 < 0.7×SMA' in ln for ln in logs)


def test_volume_gate_passes(ae, monkeypatch):
    """volume_ok=True → True, логов нет."""
    from bybit_ws import volume_filter

    _ae, logs = ae
    monkeypatch.setattr(volume_filter, 'volume_ok', lambda sym: (True, ''))

    assert _volume_gate(SYM) is True
    assert logs == []


# ── 4. Cross-model entry judge ────────────────────────────────────────────
def test_judge_gate_blocks(ae, monkeypatch):
    """Судья завернул вход → False + лог ENTRY JUDGE BLOCK."""
    from bybit_ws import entry_judge

    _ae, logs = ae
    monkeypatch.setattr(entry_judge, 'should_enter',
                        lambda **kw: (False, 'SL не с той стороны'))

    assert _judge_gate(SYM, dict(SIG), PRICE, dict(BB), 'RANGE') is False
    assert any('🧑‍⚖️ ENTRY JUDGE BLOCK SOLUSDT: SL не с той стороны' in ln
               for ln in logs)


def test_judge_gate_fails_closed_on_error(ae, monkeypatch):
    """Ошибка импорта/вызова судьи → False (fail-closed) и строка в логе."""
    from bybit_ws import entry_judge

    _ae, logs = ae

    def _boom(**kw):
        raise RuntimeError('judge down')

    monkeypatch.setattr(entry_judge, 'should_enter', _boom)

    assert _judge_gate(SYM, dict(SIG), PRICE, dict(BB), 'RANGE') is False
    assert any('⚠️ entry_judge SOLUSDT: judge down' in ln for ln in logs)


def test_judge_gate_passes(ae, monkeypatch):
    """Судья разрешил → True, логов нет."""
    from bybit_ws import entry_judge

    _ae, logs = ae
    monkeypatch.setattr(entry_judge, 'should_enter', lambda **kw: (True, ''))

    assert _judge_gate(SYM, dict(SIG), PRICE, dict(BB), 'RANGE') is True
    assert logs == []


# ── 5. Correlation-adjusted sizing ────────────────────────────────────────
def test_corr_gate_blocks_on_high_corr(ae, monkeypatch):
    """r > 0.85 → -1 (блок) + лог CORR BLOCK."""
    from bybit_ws import correlation

    _ae, logs = ae
    monkeypatch.setattr(correlation, 'max_corr_with_open',
                        lambda sym, positions: (0.91, 'BTCUSDT'))

    assert _corr_gate(SYM, {'BTCUSDT': {'size': 1}}) == -1
    assert any('🔗 CORR BLOCK SOLUSDT' in ln and '0.91' in ln for ln in logs)


def test_corr_gate_halves_size_on_mid_corr(ae, monkeypatch):
    """0.70 < r ≤ 0.85 → 0.5."""
    from bybit_ws import correlation

    _ae, _logs = ae
    monkeypatch.setattr(correlation, 'max_corr_with_open',
                        lambda sym, positions: (0.75, 'BTCUSDT'))

    assert _corr_gate(SYM, {'BTCUSDT': {'size': 1}}) == 0.5


def test_corr_gate_passes_without_positions(ae, monkeypatch):
    """Открытых позиций нет → 1.0 без обращения к корреляции."""
    from bybit_ws import correlation

    _ae, logs = ae

    def _boom(sym, positions):
        raise AssertionError('max_corr_with_open не должен вызываться')

    monkeypatch.setattr(correlation, 'max_corr_with_open', _boom)

    assert _corr_gate(SYM, {}) == 1.0
    assert logs == []


# ── 6. Anti-chasing ───────────────────────────────────────────────────────
def test_chase_gate_blocks(ae, monkeypatch):
    """Рост > CHASE_PCT за lookback свечей → False + лог CHASE BLOCK."""
    from bybit_ws import chase_guard

    ae_mod, logs = ae
    monkeypatch.setattr(chase_guard, 'is_chasing', lambda closes, pct, look: True)
    monkeypatch.setattr(ae_mod, 'bybit', lambda method, path, *a, **k: {
        'retCode': 0, 'result': {'list': [[0, 0, 0, 0, '1.0']]}})

    assert _chase_gate(SYM) is False
    assert any('⛔ CHASE BLOCK SOLUSDT' in ln for ln in logs)


def test_chase_gate_passes(ae, monkeypatch):
    """Не разогналась → True."""
    from bybit_ws import chase_guard

    ae_mod, logs = ae
    monkeypatch.setattr(chase_guard, 'is_chasing', lambda closes, pct, look: False)
    monkeypatch.setattr(ae_mod, 'bybit', lambda method, path, *a, **k: {
        'retCode': 0, 'result': {'list': [[0, 0, 0, 0, '1.0']]}})

    assert _chase_gate(SYM) is True
    assert logs == []


# ── 7. Дневной лимит входов ───────────────────────────────────────────────
def test_daily_limit_gate_blocks(ae, monkeypatch):
    """Лимит исчерпан → False + лог DAILY LIMIT."""
    from bybit_ws import trade_limits

    ae_mod, logs = ae
    monkeypatch.setattr(ae_mod, '_count_today_entries', lambda: 6)
    monkeypatch.setattr(trade_limits, 'allow_by_daily_count',
                        lambda today, mx: (False, 'daily_limit'))

    assert _daily_limit_gate(SYM) is False
    assert any('⛔ DAILY LIMIT SOLUSDT: daily_limit (6/6)' in ln for ln in logs)


def test_daily_limit_gate_passes(ae, monkeypatch):
    """Лимит не исчерпан → True, логов нет."""
    from bybit_ws import trade_limits

    ae_mod, logs = ae
    monkeypatch.setattr(ae_mod, '_count_today_entries', lambda: 0)
    monkeypatch.setattr(trade_limits, 'allow_by_daily_count',
                        lambda today, mx: (True, ''))

    assert _daily_limit_gate(SYM) is True
    assert logs == []
