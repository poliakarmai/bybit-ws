"""Тесты гейтов валидации: truncation, future-corruption, Монте-Карло, TrialLog.

Проверяем не «отчёт красивый», а что каждый детектор СПОСОБЕН упасть:
на чистой стратегии — PASS, на специально лукапедной — FAIL. Гейт, который
никогда не падает, хуже отсутствия гейта.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bybit_ws.experiments import engine, gates


def _bars(n=300, seed=3):
    """Синтетические свечи без сети: рост до 60%, затем падение.

    Пик в середине нужен, чтобы «будущее» на отсечке (cut=0.5) и в конце окна
    различалось: иначе монотонность делает любой лукапед неотличимым от чистого
    прогона, и тест на детектор становится бессмысленным.
    """
    import random
    rng = random.Random(seed)
    out, px = [], 100.0
    peak = int(n * 0.6)
    for i in range(n):
        px += 0.5 if i < peak else -0.5
        px += rng.uniform(-0.2, 0.2)
        out.append({"open_time": 1_700_000_000_000 + i * 86_400_000,
                    "open": px, "high": px + 1, "low": px - 1,
                    "close": px, "volume": 1000.0, "turnover": 1000.0 * px})
    return out


# ── truncation ──────────────────────────────────────────────────

def test_truncation_passes_on_deterministic_strategy():
    """Чистая стратегия (решение только по текущему бару) — расхождений нет."""
    kl = _bars()

    def clean(klines, symbol, balance, params):
        trades = [{"entry_time": k["open_time"], "side": "Buy",
                   "entry": k["close"], "pnl": 1.0}
                  for k in klines[:-1:40]]
        return trades, [balance]

    orig = gates.engine.simulate
    orig_fetch, orig_end = gates.engine.fetch_klines, gates.engine.resolve_end_ms
    gates.engine.simulate = clean
    gates.engine.fetch_klines = lambda *a, **k: kl
    gates.engine.resolve_end_ms = lambda x=None: kl[-1]["open_time"]
    try:
        r = gates.truncation_test("TESTUSDT", "240", days=300)
    finally:
        gates.engine.simulate, gates.engine.fetch_klines, gates.engine.resolve_end_ms = \
            orig, orig_fetch, orig_end

    assert r["passed"] is True
    assert r["only_in_full"] == 0 and r["only_in_trunc"] == 0
    assert r["n_full_before_cut"] > 0, "тест должен видеть сделки до отсечки"


def test_truncation_catches_lookahead():
    """Лукапедная стратегия (читает последний бар массива) обязана провалиться."""
    kl = _bars()

    def leaky(klines, symbol, balance, params):
        fut = klines[-1]["close"]
        return ([{"entry_time": k["open_time"],
                  "side": "Buy" if fut > k["close"] else "Sell",
                  "entry": k["close"], "pnl": 1.0}
                 for k in klines[:-1:40]], [balance])

    orig = gates.engine.simulate
    orig_fetch, orig_end = gates.engine.fetch_klines, gates.engine.resolve_end_ms
    gates.engine.simulate = leaky
    gates.engine.fetch_klines = lambda *a, **k: kl
    gates.engine.resolve_end_ms = lambda x=None: kl[-1]["open_time"]
    try:
        r = gates.truncation_test("TESTUSDT", "240", days=300)
    finally:
        gates.engine.simulate, gates.engine.fetch_klines, gates.engine.resolve_end_ms = \
            orig, orig_fetch, orig_end

    assert r["passed"] is False, "детектор обязан ловить чтение будущего"
    assert r["first_divergence"] is not None


# ── corruption ─────────────────────────────────────────────────

def test_corruption_passes_on_clean_strategy():
    kl = _bars()

    def clean(klines, symbol, balance, params):
        return ([{"entry_time": k["open_time"], "side": "Buy",
                  "entry": k["close"], "pnl": 1.0} for k in klines[:-1:40]], [balance])

    orig = gates.engine.simulate
    orig_fetch, orig_end = gates.engine.fetch_klines, gates.engine.resolve_end_ms
    gates.engine.simulate = clean
    gates.engine.fetch_klines = lambda *a, **k: kl
    gates.engine.resolve_end_ms = lambda x=None: kl[-1]["open_time"]
    try:
        r = gates.corruption_test("TESTUSDT", "240", days=300)
    finally:
        gates.engine.simulate, gates.engine.fetch_klines, gates.engine.resolve_end_ms = \
            orig, orig_fetch, orig_end

    assert r["passed"] is True
    assert r["n_before"] > 0


def test_corruption_catches_lookahead():
    kl = _bars()

    def leaky(klines, symbol, balance, params):
        fut = klines[-1]["close"]
        return ([{"entry_time": k["open_time"],
                  "side": "Buy" if fut > k["close"] else "Sell",
                  "entry": k["close"], "pnl": 1.0}
                 for k in klines[:-1:40]], [balance])

    orig = gates.engine.simulate
    orig_fetch, orig_end = gates.engine.fetch_klines, gates.engine.resolve_end_ms
    gates.engine.simulate = leaky
    gates.engine.fetch_klines = lambda *a, **k: kl
    gates.engine.resolve_end_ms = lambda x=None: kl[-1]["open_time"]
    try:
        r = gates.corruption_test("TESTUSDT", "240", days=300)
    finally:
        gates.engine.simulate, gates.engine.fetch_klines, gates.engine.resolve_end_ms = \
            orig, orig_fetch, orig_end

    assert r["passed"] is False


# ── Монте-Карло ────────────────────────────────────────────────

def test_monte_carlo_needs_enough_trades():
    r = gates.monte_carlo_drawdown([{"pnl": 1.0}] * 5)
    assert r["passed"] is None
    assert "≥10" in r["reason"]


def test_monte_carlo_profitable_series_no_ruin():
    trades = [{"pnl": 2.0}] * 40 + [{"pnl": -1.0}] * 10
    r = gates.monte_carlo_drawdown(trades, n_sims=500)
    assert r["pnl_p05"] > 0
    assert r["dd_p99"] < 50
    assert r["passed"] is True


def test_monte_carlo_losing_series_fails():
    trades = [{"pnl": 1.0}] * 10 + [{"pnl": -3.0}] * 40
    r = gates.monte_carlo_drawdown(trades, n_sims=500)
    assert r["passed"] is False, "убыточная серия не должна проходить гейт"
    assert r["pnl_p95"] < 0


def test_monte_carlo_distribution_is_ordered():
    import random
    rng = random.Random(5)
    trades = [{"pnl": rng.gauss(0.5, 3.0)} for _ in range(60)]
    r = gates.monte_carlo_drawdown(trades, n_sims=800)
    assert r["dd_p50"] <= r["dd_p90"] <= r["dd_p99"] <= r["dd_worst"]
    assert r["pnl_p05"] <= r["pnl_p50"] <= r["pnl_p95"]


# ── TrialLog ───────────────────────────────────────────────────

def test_trial_log_counts_and_persists(tmp_path):
    log = gates.TrialLog(tmp_path / "trials.jsonl")
    assert log.count() == 0
    log.record("закол-лонг", {"sl": 1.0, "tp": 2.0}, symbol="BTCUSDT")
    log.record("закол-лонг", {"sl": 1.5, "tp": 2.0}, symbol="BTCUSDT")
    log.record("закол-шорт", {"sl": 1.0, "tp": 2.0}, symbol="ETHUSDT")
    assert log.count() == 3
    assert log.count("закол-лонг") == 2
    assert log.n_trials_for_dsr("закол-лонг") == 2
    assert log.n_trials_for_dsr("несуществующая") == 1, "минимум 1, иначе DSR делит на ноль"

    # append-only: переоткрытие файла видит всё
    assert gates.TrialLog(tmp_path / "trials.jsonl").count() == 3


def test_trial_log_survives_corrupt_line(tmp_path):
    p = tmp_path / "trials.jsonl"
    log = gates.TrialLog(p)
    log.record("h", {"a": 1})
    with p.open("a") as f:
        f.write("{битый json\n")
    log.record("h", {"a": 2})
    assert log.count() == 2, "битая строка не должна ломать счётчик"