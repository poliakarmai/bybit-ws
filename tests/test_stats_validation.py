"""Тесты статистической валидации (stats_validation.py).

Покрывают четыре пункта ТЗ и, отдельно, инварианты из AGENTS.md, на которых
легко ошибиться: издержки вычитаются один раз (закрывающая комиссия уже
внутри `pnl`), а Sharpe считается по НЕЗАВИСИМЫМ наблюдениям, не по строкам БД.
"""

from __future__ import annotations

import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stats_validation import (
    Trade,
    adjusted_alpha,
    advantage_bootstrap,
    advantage_parametric,
    benjamini_hochberg,
    bonferroni,
    decorrelate,
    decorrelation_report,
    derive_window_hours,
    holm,
    hypothesis_count,
    load_trades,
    moments,
    norm_cdf,
    norm_ppf,
    required_trades,
    validate,
    validation_threshold,
)

H = 3600.0


def mk(symbol: str, entry_h: float, hold_h: float, pnl: float,
       fees: float = 0.0, funding: float = 0.0) -> Trade:
    return Trade(symbol=symbol, entry_at=entry_h * H, closed_at=(entry_h + hold_h) * H,
                 pnl=pnl, fees=fees, funding=funding)


# ── Нормальное распределение ─────────────────────────────────────────────────

def test_norm_ppf_matches_known_quantiles():
    assert norm_ppf(0.5) == pytest.approx(0.0, abs=1e-9)
    assert norm_ppf(0.95) == pytest.approx(1.6448536, abs=1e-6)
    assert norm_ppf(0.975) == pytest.approx(1.9599640, abs=1e-6)
    assert norm_ppf(0.8) == pytest.approx(0.8416212, abs=1e-6)


def test_norm_cdf_inverts_norm_ppf():
    for p in (0.01, 0.1, 0.3, 0.5, 0.7, 0.95, 0.999):
        assert norm_cdf(norm_ppf(p)) == pytest.approx(p, abs=1e-6)


def test_norm_ppf_edges():
    assert norm_ppf(0.0) == float('-inf')
    assert norm_ppf(1.0) == float('inf')


# ── П.5: де-корреляция ───────────────────────────────────────────────────────

def test_overlapping_holds_same_symbol_collapse_to_one_setup():
    """Пересекающиеся удержания по одному инструменту — одно наблюдение."""
    trades = [mk('BTCUSDT', 0, 4, 10.0),
              mk('BTCUSDT', 1, 4, -5.0),
              mk('BTCUSDT', 2, 4, 3.0)]
    setups = decorrelate(trades, window_hours=0.0)
    assert len(setups) == 1
    assert setups[0].size == 3
    assert setups[0].net_pnl == pytest.approx(8.0)


def test_entries_inside_window_same_symbol_collapse():
    """Входы с интервалом меньше окна — тот же сетап, даже без пересечения."""
    trades = [mk('ETHUSDT', 0, 0.5, 1.0),
              mk('ETHUSDT', 2, 0.5, 1.0)]   # зазор 1.5ч < окно 4ч
    assert len(decorrelate(trades, window_hours=4.0)) == 1


def test_entries_beyond_window_same_symbol_stay_independent():
    trades = [mk('ETHUSDT', 0, 0.5, 1.0),
              mk('ETHUSDT', 10, 0.5, 1.0)]  # зазор 9.5ч > окно 4ч
    assert len(decorrelate(trades, window_hours=4.0)) == 2


def test_different_symbols_never_collapse():
    trades = [mk('BTCUSDT', 0, 4, 1.0), mk('ETHUSDT', 0, 4, 1.0)]
    assert len(decorrelate(trades, window_hours=4.0)) == 2


def test_window_zero_only_merges_true_overlap():
    trades = [mk('SOLUSDT', 0, 2, 1.0),
              mk('SOLUSDT', 2, 2, 1.0),   # ровно стык, не пересечение
              mk('SOLUSDT', 3, 2, 1.0)]   # пересекается со второй
    setups = decorrelate(trades, window_hours=0.0)
    assert [s.size for s in setups] == [1, 2]


def test_setup_spans_all_trades():
    trades = [mk('BTCUSDT', 0, 1, 1.0), mk('BTCUSDT', 5, 10, 1.0)]
    s = decorrelate(trades, window_hours=10.0)[0]
    assert s.start_at == 0.0
    assert s.end_at == pytest.approx(15 * H)


def test_effective_n_below_raw_is_the_acceptance_criterion():
    """Критерий приёмки ТЗ: effective n строго меньше сырого числа сделок."""
    trades = []
    for i in range(50):
        trades.append(mk('BTCUSDT', i * 0.5, 3.0, 1.0))
    rep = decorrelation_report(trades, window_hours=4.0)
    assert rep['raw_n'] == 50
    assert rep['effective_n'] < rep['raw_n']


def test_empty_input_is_not_a_crash():
    rep = decorrelation_report([], window_hours=4.0)
    assert rep['raw_n'] == 0 and rep['effective_n'] == 0
    assert rep['effective']['sharpe'] == 0.0


def test_derive_window_clamps_and_falls_back():
    few = [mk('BTCUSDT', i, 1.0, 1.0) for i in range(5)]
    win, why = derive_window_hours(few)
    assert win == pytest.approx(4.0) and 'мало данных' in why

    long_holds = [mk('BTCUSDT', i * 100, 500.0, 1.0) for i in range(40)]
    win, _ = derive_window_hours(long_holds)
    assert win == pytest.approx(24.0)  # зажато верхней границей


def test_derive_window_is_between_bounds():
    trades = [mk('BTCUSDT', i * 100, h, 1.0)
              for i, h in enumerate([0.2, 0.5, 1.0, 2.0, 3.0, 4.0, 6.0, 8.0] * 5)]
    win, why = derive_window_hours(trades)
    assert 1.0 <= win <= 24.0
    assert 'p75' in why


# ── Издержки ─────────────────────────────────────────────────────────────────

def test_net_pnl_subtracts_open_fee_and_adds_funding():
    t = mk('BTCUSDT', 0, 1, pnl=10.0, fees=4.0, funding=-1.0)
    # open-fee доля 0.5 → 2.0 вычитаем; закрывающая уже внутри pnl
    assert t.net_pnl() == pytest.approx(10.0 - 2.0 - 1.0)


def test_net_pnl_does_not_double_count_closing_fee():
    """`fees` содержит обе ноги; вычесть целиком = двойной счёт (AGENTS.md)."""
    t = mk('BTCUSDT', 0, 1, pnl=10.0, fees=4.0, funding=0.0)
    whole = 10.0 - 4.0
    assert t.net_pnl(open_fee_share=0.5) > whole


def test_net_pnl_ungated_by_zero_fees():
    t = mk('BTCUSDT', 0, 1, pnl=5.0, fees=0.0, funding=2.0)
    assert t.net_pnl() == pytest.approx(7.0)


def test_costs_are_subtracted_before_moments():
    """П.1: μ отличается, если издержки учтены (иначе edge завышен)."""
    gross = [mk('BTCUSDT', i * 100, 1, 1.0) for i in range(10)]
    loaded = [mk('BTCUSDT', i * 100, 1, 1.0, fees=0.6) for i in range(10)]
    assert moments([t.pnl for t in gross])['mean'] > \
           moments([t.net_pnl() for t in loaded])['mean']


# ── П.3: множественность ─────────────────────────────────────────────────────

def test_hypothesis_count_is_product_of_grid():
    assert hypothesis_count(symbols=4, sides=2, timeframes=3) == 24


def test_hypothesis_count_rejects_empty_dimension():
    with pytest.raises(ValueError):
        hypothesis_count(symbols=2, sides=0)


def test_bonferroni_divides_alpha_by_k():
    assert adjusted_alpha(1, 0.05) == pytest.approx(0.05)
    assert adjusted_alpha(10, 0.05) == pytest.approx(0.005)
    assert adjusted_alpha(48, 0.05) == pytest.approx(0.05 / 48)


def test_sidak_is_less_conservative_than_bonferroni():
    b = adjusted_alpha(48, 0.05, 'bonferroni')
    s = adjusted_alpha(48, 0.05, 'sidak')
    assert b < s < 0.05


def test_adjusted_alpha_rejects_bad_input():
    with pytest.raises(ValueError):
        adjusted_alpha(0)
    with pytest.raises(ValueError):
        adjusted_alpha(5, alpha=1.5)
    with pytest.raises(ValueError):
        adjusted_alpha(5, method='fdr')


def test_bonferroni_threshold_shrinks_with_more_hypotheses():
    assert adjusted_alpha(100) < adjusted_alpha(10) < adjusted_alpha(1)


def test_bonferroni_flags():
    res = bonferroni([0.001, 0.02, 0.5], alpha=0.05)
    assert res['threshold'] == pytest.approx(0.05 / 3)
    assert res['significant'] == [True, False, False]


def test_holm_is_at_least_as_powerful_as_bonferroni():
    """Holm step-down: 2-й p сверяется с α/(k−1)=0.025, а не α/k=0.0167."""
    pvals = [0.001, 0.02, 0.5]
    h = holm(pvals, alpha=0.05)
    b = bonferroni(pvals, alpha=0.05)
    assert b['significant'] == [True, False, False]
    assert h['significant'] == [True, True, False]
    assert sum(h['significant']) >= sum(b['significant'])


def test_holm_step_down_stops_at_first_failure():
    # второй p не проходит → хвост тоже не значим, даже если его p меньше
    res = holm([0.001, 0.04, 0.049], alpha=0.05)
    assert res['significant'][0] is True
    assert res['significant'][2] is False


def test_benjamini_hochberg_more_powerful_than_holm():
    pvals = [0.01, 0.02, 0.03, 0.04]
    assert sum(benjamini_hochberg(pvals, 0.05)['significant']) >= \
           sum(holm(pvals, 0.05)['significant'])


def test_benjamini_hochberg_flags_none_when_all_large():
    assert benjamini_hochberg([0.4, 0.6, 0.9], 0.05)['any_significant'] is False


# ── П.1: порог валидации ─────────────────────────────────────────────────────

def test_required_trades_matches_formula():
    alpha, power, sharpe = 0.05, 0.8, 0.5
    z_a = norm_ppf(1 - alpha)
    z_b = norm_ppf(power)
    assert required_trades(sharpe, alpha, power) == pytest.approx(
        (z_a + z_b) ** 2 / sharpe ** 2)


def test_required_trades_grows_as_edge_shrinks():
    assert required_trades(0.05) > required_trades(0.2) > required_trades(0.5)


def test_required_trades_infinite_for_nonpositive_edge():
    assert required_trades(0.0) == float('inf')
    assert required_trades(-0.3) == float('inf')


def test_required_trades_stricter_alpha_needs_more_data():
    assert required_trades(0.2, alpha=0.01) > required_trades(0.2, alpha=0.05)


def test_required_trades_higher_power_needs_more_data():
    assert required_trades(0.2, power=0.95) > required_trades(0.2, power=0.8)


def test_required_trades_rejects_invalid_params():
    with pytest.raises(ValueError):
        required_trades(0.2, alpha=0.0)
    with pytest.raises(ValueError):
        required_trades(0.2, power=1.0)


def test_validation_threshold_handles_negative_edge():
    res = validation_threshold(-0.1, available_n=400)
    assert res['validated'] is False
    assert res['required_n_adjusted'] == float('inf')


def test_validation_threshold_accepts_enough_data():
    res = validation_threshold(0.30, available_n=500, k=1)
    assert res['validated'] is True
    assert res['shortfall'] == 0.0


def test_validation_threshold_rejects_thin_data():
    res = validation_threshold(0.05, available_n=50, k=1)
    assert res['validated'] is False
    assert res['shortfall'] > 0


def test_multiplicity_makes_threshold_stricter():
    one = validation_threshold(0.15, 100, k=1)
    many = validation_threshold(0.15, 100, k=100)
    assert many['required_n_adjusted'] > one['required_n_adjusted']
    assert many['adjusted_alpha'] < one['adjusted_alpha']


# ── П.2: advantage ───────────────────────────────────────────────────────────

def test_advantage_parametric_improves_with_data():
    small = advantage_parametric(0.2, n=10)
    large = advantage_parametric(0.2, n=400)
    assert large['PS'] > small['PS']
    assert large['advantage'] > small['advantage']


def test_advantage_parametric_pf_equals_alpha():
    assert advantage_parametric(0.1, n=50, alpha=0.05)['PF'] == pytest.approx(0.05)


def test_advantage_parametric_no_edge_has_no_advantage():
    res = advantage_parametric(0.0, n=50)
    assert res['PS'] == pytest.approx(0.05, abs=1e-9)
    assert res['advantage'] == pytest.approx(0.0, abs=1e-9)


def test_advantage_bootstrap_requires_planted_mu():
    """В live ground truth нет — PS невычислим, молчаливый дефолт запрещён."""
    with pytest.raises(ValueError, match='planted_mu'):
        advantage_bootstrap([0.1, -0.1], n=10, planted_mu=None)


def test_advantage_bootstrap_detects_planted_edge():
    base = [0.5, -0.5, 0.4, -0.4, 0.3, -0.3, 0.2, -0.2]
    res = advantage_bootstrap(base, n=60, planted_mu=0.5, n_sims=300, seed=7)
    assert res['PS'] > res['PF']
    assert res['advantage'] > 0.5
    assert res['PS'] <= 1.0 and res['PF'] >= 0.0


def test_advantage_bootstrap_centered_null_has_low_false_positive():
    base = [0.5, -0.5, 0.4, -0.4, 0.3, -0.3, 0.2, -0.2]
    res = advantage_bootstrap(base, n=40, planted_mu=0.0, n_sims=400, seed=3)
    assert res['PF'] <= 0.15   # около α=0.05, не выше
    assert res['advantage'] < 0.2


def test_advantage_bootstrap_rejects_short_input():
    with pytest.raises(ValueError):
        advantage_bootstrap([1.0], n=10, planted_mu=0.1)


# ── Загрузка из SSOT ────────────────────────────────────────────────────────

@pytest.fixture()
def demo_db(tmp_path):
    db = tmp_path / 'state.db'
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE trade_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, side TEXT,
            strategy TEXT, entry_price REAL, exit_price REAL, size REAL,
            pnl REAL, fees REAL DEFAULT 0, entry_at INTEGER, closed_at INTEGER,
            hold_hours REAL, manual INTEGER DEFAULT 0);
        CREATE TABLE funding_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT,
            cash_flow REAL NOT NULL, ts INTEGER NOT NULL, external_id TEXT);
    """)
    # две коррелированные сделки BTC + одна независимая, плюс ручная
    conn.execute("INSERT INTO trade_history (symbol,side,strategy,pnl,fees,entry_at,closed_at,manual)"
                 " VALUES ('BTCUSDT','Sell','auto',10.0,1.0,1000,2000,0)")
    conn.execute("INSERT INTO trade_history (symbol,side,strategy,pnl,fees,entry_at,closed_at,manual)"
                 " VALUES ('BTCUSDT','Sell','auto',-2.0,1.0,1100,2600,0)")
    conn.execute("INSERT INTO trade_history (symbol,side,strategy,pnl,fees,entry_at,closed_at,manual)"
                 " VALUES ('ETHUSDT','Sell','auto',4.0,1.0,90000,91000,0)")
    conn.execute("INSERT INTO trade_history (symbol,side,strategy,pnl,fees,entry_at,closed_at,manual)"
                 " VALUES ('SOLUSDT','Buy','manual',99.0,1.0,90000,91000,1)")
    conn.execute("INSERT INTO trade_history (symbol,side,strategy,pnl,fees,entry_at,closed_at,manual)"
                 " VALUES ('XRPUSDT','Sell','auto',5.0,1.0,50000,NULL,0)")  # открыта
    # фандинг попадает в окно первой сделки BTC, второй — нет
    conn.execute("INSERT INTO funding_log (symbol,cash_flow,ts) VALUES ('BTCUSDT',-0.5,1500)")
    conn.execute("INSERT INTO funding_log (symbol,cash_flow,ts) VALUES ('ETHUSDT',-0.25,90500)")
    conn.commit()
    conn.close()
    return str(db)


def test_load_trades_reads_closed_only(demo_db):
    trades = load_trades(demo_db)
    assert len(trades) == 4          # строка с closed_at IS NULL пропущена
    assert all(t.closed_at > 0 for t in trades)


def test_load_trades_attributes_funding_by_window(demo_db):
    trades = {t.symbol: t for t in load_trades(demo_db) if t.symbol != 'BTCUSDT'
              or t.entry_at == 1000}
    assert trades['BTCUSDT'].funding == pytest.approx(-0.5)
    assert trades['ETHUSDT'].funding == pytest.approx(-0.25)
    assert trades['SOLUSDT'].funding == pytest.approx(0.0)


def test_load_trades_filters(demo_db):
    assert len(load_trades(demo_db, exclude_manual=True)) == 3
    assert [t.symbol for t in load_trades(demo_db, strategy='manual')] == ['SOLUSDT']


def test_load_trades_missing_db_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_trades(str(tmp_path / 'nope.db'))


def test_load_trades_dbs_without_funding_log(tmp_path):
    db = tmp_path / 'plain.db'
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE trade_history (id INTEGER PRIMARY KEY, symbol TEXT,"
                 " side TEXT, strategy TEXT, pnl REAL, fees REAL, entry_at INTEGER,"
                 " closed_at INTEGER, manual INTEGER DEFAULT 0)")
    conn.execute("INSERT INTO trade_history (symbol,side,strategy,pnl,fees,entry_at,"
                 "closed_at) VALUES ('BTCUSDT','Sell','auto',1.0,0.0,1,2)")
    conn.commit()
    conn.close()
    trades = load_trades(str(db))
    assert len(trades) == 1 and trades[0].funding == 0.0


# ── Сквозной прогон ─────────────────────────────────────────────────────────

def test_validate_end_to_end_on_demo_db(demo_db):
    res = validate(load_trades(demo_db, exclude_manual=True), k=48,
                   window_hours=1.0)
    assert res['effective_n'] <= res['raw_n']
    assert res['threshold']['k'] == 48
    assert res['threshold']['adjusted_alpha'] == pytest.approx(0.05 / 48)
    assert isinstance(res['threshold']['validated'], bool)


def test_validate_reports_window_derivation():
    trades = [mk('BTCUSDT', i * 100, 2.0, 1.0) for i in range(30)]
    res = validate(trades)
    assert 'p75' in res['window_reason']
    res2 = validate(trades, window_hours=7.0)
    assert res2['window_hours'] == pytest.approx(7.0)
    assert res2['window_reason'] == 'задано явно'


def test_validate_positive_edge_on_independent_trades_is_validated():
    """Сильный edge на действительно независимых сетапах проходит порог."""
    trades = [mk('BTCUSDT', i * 100, 1.0, 10.0 if i % 4 else -3.0)
              for i in range(120)]
    res = validate(trades, k=1, window_hours=1.0)
    assert res['effective_n'] == 120
    assert res['effective']['sharpe'] > 0.5
    assert res['threshold']['validated'] is True


def test_correlated_repeats_do_not_fake_significance():
    """Ключевая мысль ТЗ: один и тот же вход, повторённый 100 раз, — не 100 наблюдений."""
    trades = [mk('BTCUSDT', i * 0.1, 5.0, 2.0) for i in range(100)]
    res = validate(trades, window_hours=6.0)
    assert res['effective_n'] == 1
    assert res['effective']['sharpe'] == 0.0    # n=1 → σ не определена
    assert res['threshold']['validated'] is False