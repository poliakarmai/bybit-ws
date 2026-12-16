"""Гейты валидации, которых нет в DSR/PBO: лукапед, Монте-Карло просадки, счётчик триалов.

Три независимых проверки, перенесённые как методология из пакета
`kryhr/26-quant-trading-skills` (skills.sh) и переписанные под наш движок.

  1. **Truncation** — прогон на данных, обрезанных по дате T, обязан давать
     ПОБАЙТОВО те же сделки, что полный прогон, для всех входов до T.
     Расхождение = стратегия читает будущее.

  2. **Future-corruption** — бары после T заменяются мусором; сделки до T
     обязаны остаться идентичными. Дешёвый регресс-тест на каждый коммит.

  3. **Монте-Карло по сделкам** — ресемплинг журнала с реплейсом даёт
     РАСПРЕДЕЛЕНИЕ max drawdown и итогового PnL, а не одну цифру эквити.

Плюс `TrialLog` — журнал испытаний: без честного n_trials DSR/PBO вырождаются
в ритуал (expected_max_SR считается от выдуманного числа).

Запуск:
    python3 -m bybit_ws.experiments.gates truncation --symbol SOLUSDT --days 180
    python3 -m bybit_ws.experiments.gates corruption --symbol SOLUSDT --days 180
    python3 -m bybit_ws.experiments.gates montecarlo --trades path/to/trades.json
    python3 -m bybit_ws.experiments.gates all --symbol SOLUSDT --days 180

Все три возвращают dict с `passed: bool` — годно для CI.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path
from statistics import mean

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bybit_ws.experiments import engine  # noqa: E402

DAY_MS = 86_400_000


# ── 1. Truncation: детектор лукапеда ─────────────────────────────

def truncation_test(symbol: str, interval: str = "240", days: int = 180,
                    cut_frac: float = 0.5, params: dict | None = None,
                    balance: float = 1000.0) -> dict:
    """Прогнать стратегию на полном окне и на обрезанном; сверить сделки до отсечки.

    Решения, принятые до момента T, не могут зависеть от данных после T.
    Поэтому множество входов `(open_time, side, entry)` до T обязано совпасть.

    Args:
        cut_frac: доля окна, на которой ставится отсечка (0.5 = середина).

    Returns:
        dict: passed, n_full_before_cut, n_trunc, only_in_full, only_in_trunc,
              first_divergence (таймстемп первой разошедшейся сделки или None).
    """
    params = params or dict(engine.DEFAULT_PARAMS)
    end = engine.resolve_end_ms(None)
    end = (end // DAY_MS) * DAY_MS          # фиксируем окно по суткам (кэш)
    start = end - days * DAY_MS

    full = engine.fetch_klines(symbol, interval, start, end)
    cut_ts = start + int((end - start) * cut_frac)
    truncated = [k for k in full if k["open_time"] < cut_ts]

    trades_full, _ = engine.simulate(full, symbol, balance, params)
    trades_trunc, _ = engine.simulate(truncated, symbol, balance, params)

    def key(t):
        return (t.get("entry_time"), t.get("side"), round(float(t.get("entry", 0.0)), 10))

    before_cut = {key(t) for t in trades_full if (t.get("entry_time") or 0) < cut_ts}
    in_trunc = {key(t) for t in trades_trunc}

    only_full = sorted(before_cut - in_trunc)
    only_trunc = sorted(in_trunc - before_cut)
    passed = not only_full and not only_trunc

    return {
        "test": "truncation",
        "symbol": symbol, "interval": interval, "days": days,
        "cut_frac": cut_frac,
        "n_full_before_cut": len(before_cut),
        "n_trunc": len(in_trunc),
        "only_in_full": len(only_full),
        "only_in_trunc": len(only_trunc),
        "first_divergence": (only_full[0][0] if only_full else
                             (only_trunc[0][0] if only_trunc else None)),
        "sample_missing": [str(x) for x in only_full[:3]],
        "passed": passed,
    }


# ── 2. Future-corruption: тот же смысл, другая механика ─────────

def corruption_test(symbol: str, interval: str = "240", days: int = 180,
                    corrupt_frac: float = 0.25, params: dict | None = None,
                    balance: float = 1000.0, seed: int = 7) -> dict:
    """Испортить хвост данных и проверить, что сделки ДО него не изменились.

    Truncation ловит зависимость от будущего через «данных ещё нет».
    Corruption ловит её через «данные есть, но они мусор»: если после порчи
    хвоста меняются решения в начале — есть путь чтения будущего, который
    маскировался тем, что реальные данные были правдоподобны.
    """
    params = params or dict(engine.DEFAULT_PARAMS)
    rng = random.Random(seed)
    end = engine.resolve_end_ms(None)
    end = (end // DAY_MS) * DAY_MS
    start = end - days * DAY_MS

    full = engine.fetch_klines(symbol, interval, start, end)
    corrupt_from = start + int((end - start) * (1.0 - corrupt_frac))

    corrupted = []
    for k in full:
        if k["open_time"] < corrupt_from:
            corrupted.append(k)
            continue
        base = k["close"]
        fake = base * (1.0 + rng.uniform(-0.5, 0.5))   # ±50% — заведомая чушь
        corrupted.append({**k, "open": fake, "high": fake * 1.01,
                          "low": fake * 0.99, "close": fake})

    trades_full, _ = engine.simulate(full, symbol, balance, params)
    trades_corrupt, _ = engine.simulate(corrupted, symbol, balance, params)

    def key(t):
        return (t.get("entry_time"), t.get("side"), round(float(t.get("entry", 0.0)), 10))

    before = {key(t) for t in trades_full if (t.get("entry_time") or 0) < corrupt_from}
    after_corrupt = {key(t) for t in trades_corrupt if (t.get("entry_time") or 0) < corrupt_from}
    diff = sorted(before ^ after_corrupt)
    return {
        "test": "future_corruption",
        "symbol": symbol, "interval": interval, "days": days,
        "corrupt_frac": corrupt_frac, "corrupt_from": corrupt_from,
        "n_before": len(before),
        "n_diff": len(diff),
        "sample_diff": [str(x) for x in diff[:3]],
        "passed": not diff,
    }


# ── 3. Монте-Карло: распределение просадки ──────────────────────

def monte_carlo_drawdown(trades: list[dict], n_sims: int = 5000,
                         initial_balance: float = 1000.0,
                         seed: int = 11) -> dict:
    """Ресемплинг журнала сделок с реплейсом → распределение max DD и итогового PnL.

    Одна цифра «макс. просадка 8%» — это ОДИН порядок сделок из factorial(n)
    возможных. Ресемплинг показывает, насколько глубоко счёт провалится
    в неудачном порядке, что и есть реальный риск, а не историческая случайность.

    Args:
        trades: список dict с ключом 'pnl' (в валюте счёта).

    Returns:
        dict: p50/p90/p99 max drawdown, p05/p50/p95 итогового PnL,
              worst_case_dd (максимум по симуляциям), ruin_prob (доля прогонов,
              где DD превысил 50%).
    """
    pnls = [float(t["pnl"]) for t in trades if t.get("pnl") is not None]
    n = len(pnls)
    if n < 10:
        return {"test": "monte_carlo", "n": n,
                "passed": None, "reason": "нужно ≥10 сделок для распределения"}

    rng = random.Random(seed)
    dds, finals = [], []
    for _ in range(n_sims):
        sample = [pnls[rng.randrange(n)] for _ in range(n)]
        eq = initial_balance
        peak = eq
        mdd = 0.0
        for p in sample:
            eq += p
            peak = max(peak, eq)
            if peak > 0:
                mdd = max(mdd, (peak - eq) / peak * 100)
        dds.append(mdd)
        finals.append(eq - initial_balance)

    dds.sort()
    finals.sort()

    def q(arr, p):
        return round(arr[min(len(arr) - 1, int(len(arr) * p))], 2)

    return {
        "test": "monte_carlo",
        "n_trades": n, "n_sims": n_sims,
        "dd_p50": q(dds, 0.50), "dd_p90": q(dds, 0.90), "dd_p99": q(dds, 0.99),
        "dd_worst": round(dds[-1], 2),
        "pnl_p05": q(finals, 0.05), "pnl_p50": q(finals, 0.50),
        "pnl_p95": q(finals, 0.95),
        "ruin_prob": round(sum(1 for d in dds if d > 50.0) / len(dds), 4),
        # Проходит, если даже в 95% сценариев итог не убыточен И хвост просадки < 50%
        "passed": q(finals, 0.05) > 0 and q(dds, 0.99) < 50.0,
    }


# ── 4. Журнал испытаний ─────────────────────────────────────────

class TrialLog:
    """Честный счётчик испытаний: без него DSR/PBO посчитать нельзя.

    Каждый вариант параметров/фильтра регистрируется ДО прогона. `n_trials`
    затем уходит в `validation.deflated_sharpe_ratio(returns, n_trials=...)`.
    Файл append-only JSONL — историю нельзя «почистить» задним числом.
    """

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else (
            Path.home() / ".local" / "share" / "bybit-ws" / "experiments" / "trials.jsonl")

    def record(self, hypothesis: str, params: dict, result: dict | None = None,
               symbol: str | None = None) -> dict:
        entry = {"hypothesis": hypothesis, "symbol": symbol,
                 "params": params, "result": result, "ts": _now_iso()}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def count(self, hypothesis: str | None = None) -> int:
        """Сколько всего испытаний записано (опционально — по одной гипотезе)."""
        if not self.path.exists():
            return 0
        n = 0
        with self.path.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if hypothesis is None or e.get("hypothesis") == hypothesis:
                    n += 1
        return n

    def n_trials_for_dsr(self, hypothesis: str) -> int:
        """n_trials для DSR — только по этой гипотезе, минимум 1."""
        return max(1, self.count(hypothesis))


def _now_iso() -> str:
    from datetime import UTC, datetime
    return datetime.now(UTC).isoformat()


# ── CLI ─────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description="Гейты валидации: лукапед, Монте-Карло, триалы")
    ap.add_argument("test", choices=["truncation", "corruption", "montecarlo", "all"])
    ap.add_argument("--symbol", default="SOLUSDT")
    ap.add_argument("--interval", default="240")
    ap.add_argument("--days", type=int, default=180)
    ap.add_argument("--trades", help="JSON со списком сделок ({pnl: ...}) для montecarlo")
    ap.add_argument("--params", help="JSON с overrides параметров engine")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    params = dict(engine.DEFAULT_PARAMS)
    if a.params:
        params.update(json.loads(a.params))

    results = []
    if a.test in ("truncation", "all"):
        results.append(truncation_test(a.symbol, a.interval, a.days, params=params))
    if a.test in ("corruption", "all"):
        results.append(corruption_test(a.symbol, a.interval, a.days, params=params))
    if a.test in ("montecarlo", "all"):
        if not a.trades:
            print("montecarlo требует --trades <file.json>", file=sys.stderr)
            return 2
        trades = json.loads(Path(a.trades).read_text())
        results.append(monte_carlo_drawdown(trades))

    if a.json:
        print(json.dumps(results, ensure_ascii=False, indent=1))
    else:
        for r in results:
            mark = "PASS" if r.get("passed") else ("N/A" if r.get("passed") is None else "FAIL")
            print(f"[{mark}] {r['test']}: {json.dumps(r, ensure_ascii=False)}")

    return 0 if all(r.get("passed") is not False for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())