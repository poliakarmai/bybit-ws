"""Walk-forward: конфиг выбирается на train-окне, результат меряется на следующем (OOS).

Метод (как в freqtrade/passivbot): не «лучший конфиг на всей истории», а честная
проверка — работает ли выбор параметров вне окна подбора. Никаких новых зависимостей:
тот же engine.simulate и тот же кэш свечей.

  python3 -m bybit_ws.experiments.walkforward --symbol SOLUSDT --days 540 --folds 4
"""
from __future__ import annotations

import argparse
import itertools
import statistics
from typing import Any

from . import engine

DAY = 86_400_000

# ponytail: маленькая сетка руками; расширять, когда walk-forward покажет, что выбор
# параметров вообще переносится OOS — иначе это перебор по пустому месту.
GRID: dict[str, list[Any]] = {
    "trail_tight_pct": [2.0, 3.0, 4.0],
    "trail_gap": [0.005, 0.01, 0.02],
    "rr_ratio": [1.5, 2.0, 3.0],
}
BASE = {"risk_pct": 5.0, "sl_pct": 0.05, "min_score": 20, "trail": True}


def stats(trades: list[dict]) -> dict[str, float]:
    """PF / WR / net по списку сделок движка."""
    pnl = [t["pnl"] for t in trades]
    wins = sum(p for p in pnl if p > 0)
    losses = -sum(p for p in pnl if p < 0)
    gross_win, gross_loss = wins, losses
    return {
        "trades": len(pnl),
        "net": round(sum(pnl), 2),
        "wr": round(100 * sum(1 for p in pnl if p > 0) / len(pnl), 1) if pnl else 0.0,
        "pf": round(gross_win / gross_loss, 2) if gross_loss > 0 else (float("inf") if gross_win else 0.0),
    }


def configs() -> list[dict]:
    """Развернуть `GRID` в полный декартов список конфигов.

    Возвращает `list[dict]`, где каждый элемент — `BASE`, перекрытый одной
    комбинацией из `itertools.product(*(GRID[k] ...))` в порядке ключей `GRID`;
    размер списка = произведение длин осей сетки (3×3×3 = 27). Чистая функция,
    порядок обхода детерминирован, дубликатов не отбрасывает.
    """
    keys = list(GRID)
    return [{**BASE, **dict(zip(keys, combo))} for combo in itertools.product(*(GRID[k] for k in keys))]


def run_window(symbol: str, start_ms: int, end_ms: int, params: dict, interval: str = "D") -> dict[str, float]:
    """Прогнать один конфиг на окне `[start_ms, end_ms)` и вернуть его метрики.

    Свечи берёт через `engine.fetch_klines` (дисковый кэш, при промахе REST
    Bybit), сделки — `engine.simulate` с балансом 1000.0 и
    `{**engine.DEFAULT_PARAMS, **params}`; возвращает `stats(trades)`, то есть
    `dict` с ключами `trades`, `net`, `wr`, `pf`. Если свечей нет — возвращает
    нулевую заглушку `{"trades": 0, "net": 0.0, "wr": 0.0, "pf": 0.0}`, не
    бросая исключение; сеть ходит только за кэш-промахами.
    """
    klines = engine.fetch_klines(symbol, interval, start_ms, end_ms)
    if not klines:
        return {"trades": 0, "net": 0.0, "wr": 0.0, "pf": 0.0}
    trades, _ = engine.simulate(klines, symbol, 1000.0, {**engine.DEFAULT_PARAMS, **params})
    return stats(trades)


def walk_forward(symbol: str, days: int, folds: int, train_days: int, test_days: int,
                 verbose: bool = True) -> list[dict]:
    """Каждый фолд: лучший по net на train → его net/PF на следующем test-окне."""
    end = engine.resolve_end_ms(None)
    span = train_days + folds * test_days
    start = end - span * DAY
    grid = configs()
    rows = []
    for i in range(folds):
        tr_start = start + i * test_days * DAY
        tr_end = tr_start + train_days * DAY
        te_end = tr_end + test_days * DAY

        trained = [(run_window(symbol, tr_start, tr_end, p)["net"], p) for p in grid]
        trained.sort(key=lambda x: x[0], reverse=True)
        best_net, best = trained[0]
        all_train = statistics.fmean(n for n, _ in trained)

        oos = run_window(symbol, tr_end, te_end, best)
        oos_all = statistics.fmean(run_window(symbol, tr_end, te_end, p)["net"] for p in grid)
        row = {
            "fold": i + 1,
            "best_train_net": round(best_net, 2),
            "train_mean_net": round(all_train, 2),
            "oos_net": oos["net"],
            "oos_pf": oos["pf"],
            "oos_wr": oos["wr"],
            "oos_trades": oos["trades"],
            "oos_net_flat": round(oos_all, 2),
            "params": {k: best[k] for k in GRID},
        }
        rows.append(row)
        if verbose:
            p = row["params"]
            print(f"фолд {row['fold']}: train лучший {row['best_train_net']:+.2f} "
                  f"(средний по сетке {row['train_mean_net']:+.2f}) → OOS {row['oos_net']:+.2f} "
                  f"PF {row['oos_pf']} WR {row['oos_wr']}% (n={row['oos_trades']}) "
                  f"· без выбора {row['oos_net_flat']:+.2f} · "
                  f"tight {p['trail_tight_pct']} gap {p['trail_gap']} rr {p['rr_ratio']}")
    return rows


def main() -> None:
    """CLI walk-forward по сетке: выбор конфига на train, замер на следующем OOS.

    Данные: свечи `--symbol` за `--days` через `engine.fetch_klines` внутри
    `walk_forward` (кэш на диске, иначе REST Bybit), сделки — `engine.simulate`
    в памяти; сама `main` только разбирает аргументы. Печатает построчный
    прогресс фолдов и сводку «выбор на train vs средний конфиг», либо JSON при
    `--json`. Возвращает `None`; в state.db, файлы и ордера не пишет — весь
    вывод в stdout, live-код и сервис не трогаются.
    """
    ap = argparse.ArgumentParser(description="Walk-forward по сетке параметров")
    ap.add_argument("--symbol", default="SOLUSDT")
    ap.add_argument("--days", type=int, default=540, help="вся история под фолды")
    ap.add_argument("--folds", type=int, default=4)
    ap.add_argument("--train-days", type=int, default=120)
    ap.add_argument("--test-days", type=int, default=30)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    rows = walk_forward(a.symbol, a.days, a.folds, a.train_days, a.test_days)
    import json
    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    oos = [r["oos_net"] for r in rows]
    flat = [r["oos_net_flat"] for r in rows]
    pf = [r["oos_pf"] for r in rows]
    print(f"\n=== {a.symbol}: {len(rows)} фолдов, train {a.train_days}д / test {a.test_days}д, сетка {len(configs())} конфигов ===")
    print(f"выбор на train → OOS: сумма {sum(oos):+.2f}, средний PF {statistics.fmean(pf):.2f}, "
          f"фолдов в плюс {sum(1 for x in oos if x > 0)}/{len(oos)}")
    print(f"без выбора (средний конфиг) OOS: сумма {sum(flat):+.2f}, "
          f"фолдов в плюс {sum(1 for x in flat if x > 0)}/{len(flat)}")
    print(f"выигрыш выбора над «без выбора»: {sum(oos) - sum(flat):+.2f}")


if __name__ == "__main__":
    main()