"""Walk-forward: арифметика PF и то, что train/test-окна не пересекаются."""

from __future__ import annotations

from bybit_ws.experiments import walkforward as wf


def test_stats_pf_and_wr():
    trades = [{"pnl": 10.0}, {"pnl": -5.0}, {"pnl": 5.0}, {"pnl": -5.0}]
    s = wf.stats(trades)
    assert s["trades"] == 4
    assert s["net"] == 5.0
    assert s["wr"] == 50.0
    assert s["pf"] == 1.5          # 15 выигрыша / 10 проигрыша
    assert wf.stats([])["pf"] == 0.0


def test_walk_forward_windows_do_not_overlap(monkeypatch):
    """train и test окна соседние, а не вложенные: иначе OOS-замер врёт."""
    windows = []

    def fake_run(symbol, start_ms, end_ms, params, interval="D"):
        windows.append((start_ms, end_ms, params.get("rr_ratio")))
        # прибыль зависит только от rr_ratio → выбор параметров всегда найдёт лучший
        return {"trades": 1, "net": float(params.get("rr_ratio", 0)), "wr": 100.0, "pf": 3.0}

    monkeypatch.setattr(wf, "run_window", fake_run)
    rows = wf.walk_forward("TEST", 150, folds=2, train_days=90, test_days=30, verbose=False)

    assert len(rows) == 2
    assert all(r["oos_trades"] == 1 for r in rows)
    n_grid = len(wf.configs())
    # на фолд: сетка на train, затем 1 OOS-прогон, затем сетка на test
    assert len(windows) == 2 * (2 * n_grid + 1)

    per_fold = 2 * n_grid + 1
    for i in range(2):
        chunk = windows[i * per_fold:(i + 1) * per_fold]
        tr_start, tr_end = chunk[0][0], chunk[0][1]
        assert (tr_end - tr_start) == 90 * wf.DAY
        assert all(s == tr_start and e == tr_end for s, e, _ in chunk[:n_grid])
        # OOS-прогон сразу после train и ровно на следующие test_days
        oos_s, oos_e, _ = chunk[n_grid]
        assert oos_s == tr_end and (oos_e - oos_s) == 30 * wf.DAY, "OOS идёт не сразу за train"