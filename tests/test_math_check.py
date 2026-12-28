"""Тесты math_check — формулы «Математика трейдинга» (SanchoDT).

Проверяют счётные свойства (числа из руководства), а не только форму ответа:
WR 40%/RR 1:2 → +0,2R; BE-винрейт 33%/25%; границы нормы ≈31–50% на 100
сделках; серии убытков 98%/49%/20% при WR 40%; восстановление −20% → +25%.
"""

from __future__ import annotations

import math
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from math_check import (
    band_of,
    be_winrate,
    drawdown_recovery,
    expectancy_r,
    net_pnls,
    risk_unit,
    seq_loss_streak,
    streak_limit,
    streak_prob,
    verdict,
    wr_bounds,
)
from stats_validation import Trade


def series(wr: float, n: int, win: float = 2.0, loss: float = -1.0) -> list[float]:
    """Детерминированная выборка с заданным WR (для счёта — порядок не важен)."""
    wins = round(wr * n)
    return [win] * wins + [loss] * (n - wins)


def shuffled(wr: float, n: int, seed: int = 7) -> list[float]:
    """Тот же WR, но в перемешанном порядке (реальная серия, а не блок)."""
    import random
    rng = random.Random(seed)
    vals = series(wr, n)
    rng.shuffle(vals)
    return vals


# ── Базовая арифметика ───────────────────────────────────────────────────────

def test_be_winrate_table():
    assert be_winrate(1.0) == pytest.approx(0.50)
    assert be_winrate(2.0) == pytest.approx(1 / 3, abs=1e-3)
    assert be_winrate(3.0) == pytest.approx(0.25)
    assert be_winrate(4.0) == pytest.approx(0.20)
    assert be_winrate(5.0) == pytest.approx(1 / 6, abs=2e-3)


def test_be_winrate_degenerate():
    assert be_winrate(None) is None
    assert be_winrate(0.0) is None
    assert be_winrate(-1.0) is None


def test_expectancy_manual_example():
    """40% × 2R − 60% × 1R = +0,2R; при риске $100 это +$20 на сделку."""
    pnls = series(0.4, 100, win=200.0, loss=-100.0)
    st = expectancy_r(pnls, risk_usd=100.0)
    assert st['winrate'] == pytest.approx(0.40)
    assert st['rr'] == pytest.approx(2.0)
    assert st['expectancy_r'] == pytest.approx(0.2)
    assert st['expectancy_usd'] == pytest.approx(20.0)
    assert st['be_winrate'] == pytest.approx(1 / 3)


def test_high_winrate_can_lose_money():
    """WR 60% при 0,5R — убыточная (−0,1R): винрейт без RR не значит ничего."""
    pnls = series(0.6, 100, win=0.5, loss=-1.0)
    st = expectancy_r(pnls, risk_usd=1.0)
    assert st['winrate'] == pytest.approx(0.6)
    assert st['expectancy_r'] == pytest.approx(-0.1)
    assert st['edge'] is not None and st['edge'] < 0


def test_low_winrate_high_rr_is_profitable():
    """WR 25% при RR 1:4 → +0,25R (то же преимущество, другой профиль)."""
    pnls = series(0.25, 100, win=4.0, loss=-1.0)
    st = expectancy_r(pnls, risk_usd=1.0)
    assert st['expectancy_r'] == pytest.approx(0.25)
    assert st['band'] == 'устойчивое преимущество'


# ── Риск-единица и издержки ─────────────────────────────────────────────────

def test_risk_unit_median_of_losses():
    assert risk_unit([5.0, -2.0, -4.0, -6.0, 1.0]) == pytest.approx(4.0)


def test_risk_unit_explicit_wins():
    assert risk_unit([-2.0, -4.0], risk_usd=10.0) == pytest.approx(10.0)


def test_risk_unit_no_losses_is_zero():
    assert risk_unit([1.0, 2.0]) == 0.0


def test_expectancy_empty():
    st = expectancy_r([])
    assert st['n'] == 0 and st['expectancy_r'] is None and st['band'] == 'нет данных'


def test_net_pnls_count_open_fee_once_and_funding():
    """pnl — нетто закрытия; вычитаем ТОЛЬКО долю открытия, фандинг со знаком."""
    t = Trade(symbol='X', entry_at=0, closed_at=3600, pnl=10.0, fees=1.0, funding=-0.25)
    assert net_pnls([t])[0] == pytest.approx(10.0 - 0.5 - 0.25)


# ── Границы нормы ────────────────────────────────────────────────────────────

def test_wr_bounds_close_to_table():
    """Бэктест WR 40%: n=100 → ~31–50%, n=300 → ~34–46%, n=1000 → ~37–43%."""
    lo100, hi100 = wr_bounds(0.4, 100)
    assert lo100 == pytest.approx(0.31, abs=0.02)
    assert hi100 == pytest.approx(0.50, abs=0.02)
    lo300, hi300 = wr_bounds(0.4, 300)
    assert lo300 == pytest.approx(34.6 / 100, abs=0.01)
    assert hi300 == pytest.approx(45.6 / 100, abs=0.01)
    lo1000, hi1000 = wr_bounds(0.4, 1000)
    assert lo1000 > 0.36 and hi1000 < 0.44


def test_wr_bounds_widen_with_smaller_n():
    w = [wr_bounds(0.4, n) for n in (10, 100, 1000)]
    assert (w[0][1] - w[0][0]) > (w[1][1] - w[1][0]) > (w[2][1] - w[2][0])


# ── Серии убытков ────────────────────────────────────────────────────────────

def test_streak_prob_table_wr40():
    """WR 40% за 100 сделок: 5+ ~98%, 8+ ~49%, 10+ ~20%."""
    assert streak_prob(100, 0.6, 5) == pytest.approx(0.98, abs=0.01)
    assert streak_prob(100, 0.6, 8) == pytest.approx(0.49, abs=0.02)
    assert streak_prob(100, 0.6, 10) == pytest.approx(0.20, abs=0.02)


def test_streak_prob_wr60():
    assert streak_prob(100, 0.4, 5) == pytest.approx(0.46, abs=0.03)


def test_streak_prob_edge_cases():
    assert streak_prob(0, 0.5, 3) == 0.0
    assert streak_prob(5, 0.5, 6) == 0.0
    assert streak_prob(5, 0.0, 2) == 0.0
    assert streak_prob(5, 1.0, 2) == pytest.approx(1.0)


def test_streak_limit_uses_alpha():
    """Предел — наибольшее k с P ≤ 1%: при WR 40%, n=100 это 16."""
    assert streak_limit(100, 0.4) == 16
    k = streak_limit(100, 0.4)
    assert streak_prob(100, 0.6, k) <= 0.01
    assert streak_prob(100, 0.6, k - 1) > 0.01
    assert streak_limit(200, 0.45) == 16


def test_seq_loss_streak():
    assert seq_loss_streak([1, -1, -1, -1, 2, -1]) == 3
    assert seq_loss_streak([1, 2, 3]) == 0
    assert seq_loss_streak([]) == 0


# ── Просадка ─────────────────────────────────────────────────────────────────

def test_drawdown_recovery_asymmetry():
    assert drawdown_recovery(0.20) == pytest.approx(0.25)
    assert drawdown_recovery(0.50) == pytest.approx(1.0)
    assert drawdown_recovery(0.0) == 0.0
    assert math.isinf(drawdown_recovery(1.0))


# ── Полный разбор ────────────────────────────────────────────────────────────

def test_verdict_passes_on_good_system():
    """WR 45% / RR 1:2 на 200 сделках: E=+0,35R, WR > BE → система проходит."""
    pnls = shuffled(0.45, 200)
    res = verdict(pnls, risk_usd=1.0)
    assert res['checks']['journal_100'] is True
    assert res['checks']['expectancy_positive'] is True
    assert res['checks']['winrate_above_breakeven'] is True
    assert res['checks']['dispersion_normal'] is True
    assert res['ok'] is True


def test_verdict_fails_on_negative_edge():
    pnls = series(0.4, 200, win=0.5, loss=-1.0)
    res = verdict(pnls, risk_usd=1.0)
    assert res['checks']['expectancy_positive'] is False
    assert res['checks']['winrate_above_breakeven'] is False
    assert res['ok'] is False


def test_verdict_needs_100_trades():
    pnls = series(0.45, 50, win=2.0, loss=-1.0)
    res = verdict(pnls, risk_usd=1.0)
    assert res['checks']['journal_100'] is False
    assert res['ok'] is False


def test_verdict_dispersion_flags_too_long_streak():
    """Серия 20 убытков при WR 45% и n=200 — за пределом нормы."""
    body = shuffled(0.45, 200)
    pnls = body[:80] + [2.0] + [-1.0] * 20 + [2.0] + body[82:]
    res = verdict(pnls, risk_usd=1.0)
    assert res['observed_streak'] == 20
    assert res['checks']['dispersion_normal'] is False


def test_band_boundaries():
    assert band_of(-0.01) == 'убыточна'
    assert band_of(0.1) == 'преимущество минимально (съедят комиссии)'
    assert band_of(0.2) == 'устойчивое преимущество'
    assert band_of(0.5) == 'устойчивое преимущество'
    assert band_of(0.51).startswith('выше +0.5R')
    assert band_of(None) == 'нет данных'


def test_expectancy_round_trip_with_fees():
    """Издержки реально уменьшают E: тот же WR/RR, но дороже вход — E ниже."""
    gross = expectancy_r(series(0.45, 100, win=2.0, loss=-1.0), risk_usd=1.0)
    net = expectancy_r([p - 0.05 for p in series(0.45, 100, win=2.0, loss=-1.0)],
                       risk_usd=1.0)
    assert net['expectancy_r'] < gross['expectancy_r']
