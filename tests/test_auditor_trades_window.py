"""Окно по времени для сделок аудитора и трейлинг-стоп отдельно от убыточного SL.

Прод-дефект: `recent_trades` отдавал последние 5 закрытых сделок без фильтра по
возрасту, и модель читала сделки двухнедельной давности как живую картину. Второй
дефект: `exit_reason='SL'` бывает и профитным (трейлинг-стоп), поэтому по одному
`exit_reason` серию убытков не восстановить — нужен `summarize_trades`.

БД — своя в `tmp_path` с минимальной схемой, боевая `state.db` не трогается.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import UTC, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root

import pytest

from bybit_ws import auditor

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


@pytest.fixture
def db_path(tmp_path):
    """БД с минимальной `trade_history`: одна сделка внутри окна, одна — снаружи."""
    path = tmp_path / "state.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE trade_history ("
                "closed_at INTEGER, side TEXT, pnl REAL, exit_reason TEXT)")
    con.executemany(
        "INSERT INTO trade_history VALUES (?,?,?,?)",
        [
            (int((NOW - timedelta(days=15)).timestamp()), "Sell", -3.5, "SL"),   # вне окна
            (int((NOW - timedelta(hours=2)).timestamp()), "Buy", -5.0, "TP"),    # внутри окна
        ],
    )
    con.commit()
    con.close()
    return str(path)


def test_trade_older_than_window_excluded(db_path):
    """Сделка 15-дневной давности при окне 6 часов в выборку не попадает."""
    since = NOW - timedelta(hours=auditor.DEFAULT_SINCE_HOURS)
    trades = auditor.recent_trades(db_path, since=since)
    assert len(trades) == 1
    assert trades[0]["pnl"] == -5.0
    assert trades[0]["exit_reason"] == "TP"


def test_trade_inside_window_included(db_path):
    """Свежая сделка (2 часа назад) попадает в выборку; фильтр по epoch тоже работает."""
    fresh = auditor.recent_trades(db_path, since=(NOW - timedelta(hours=6)).timestamp())
    assert [t["exit_reason"] for t in fresh] == ["TP"]

    stale = auditor.recent_trades(db_path, since=(NOW - timedelta(days=30)).timestamp())
    assert len(stale) == 2


def test_summarize_trades_separates_trailing_sl():
    """SL с pnl=-7.2 → sl_negative; SL с pnl=+1.07 (трейлинг) → sl_positive; TP — ни туда, ни туда."""
    trades = [
        {"pnl": -7.2, "exit_reason": "SL"},
        {"pnl": 1.07, "exit_reason": "SL"},
        {"pnl": 4.0, "exit_reason": "TP"},
    ]
    assert auditor.summarize_trades(trades) == {
        "n": 3,
        "sl_negative": 1,
        "sl_positive": 1,
        "pnl_sum": pytest.approx(-2.13),
    }


def test_summarize_trades_empty_input():
    """Пустой вход — все нули, `pnl_sum` ровно 0.0 (не None и не float-шум)."""
    summary = auditor.summarize_trades([])
    assert summary == {"n": 0, "sl_negative": 0, "sl_positive": 0, "pnl_sum": 0.0}
    assert isinstance(summary["pnl_sum"], float)


def test_build_snapshot_actually_applies_window(tmp_path):
    """Интеграционный: `build_snapshot` ОБЯЗАН передать окно в `recent_trades`.

    Без этого теста снятие окна в `build_snapshot` (одна строка) оставляет все
    юнит-тесты зелёными: они зовут `recent_trades(since=...)` напрямую и проверяют
    только формулу. Прод-дефект живёт именно в wiring, поэтому фикстура БД здесь
    содержит старую сделку, а снимок не должен её показать.
    """
    db_path = tmp_path / "state.db"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE trade_history ("
                "closed_at INTEGER, side TEXT, pnl REAL, exit_reason TEXT)")
    con.executemany(
        "INSERT INTO trade_history VALUES (?,?,?,?)",
        [
            (int((NOW - timedelta(days=15)).timestamp()), "Sell", -7.2, "SL"),   # вне окна
            (int((NOW - timedelta(hours=2)).timestamp()), "Buy", 1.07, "SL"),     # трейлинг
        ],
    )
    con.commit()
    con.close()

    log_path = tmp_path / "events.log"
    log_path.write_text("", encoding="utf-8")   # tail_lines ждёт существующий файл

    rpc = {
        "/health": {"alive": True, "last_cycle": NOW.timestamp() - 60},
        "/positions": [],
        "/orders": [],
        "/balance": {"equity": 85.68},
        "/config": {"strategy": {"long": {"leverage": 10, "max_positions": 12}}, "risk": {}},
        "/signals": {"long": [], "short": []},
    }
    snapshot = auditor.build_snapshot(
        lambda path: rpc[path], db_path=str(db_path), log_path=str(tmp_path / "events.log"),
        now=NOW, since_hours=6,
    )
    ctx = snapshot["context"]

    assert ctx["trades_window_hours"] == 6
    assert [t["pnl"] for t in ctx["recent_trades"]] == [1.07], (
        "build_snapshot потерял окно: 15-дневная сделка снова в контексте модели"
    )
    assert ctx["trades_summary"] == {
        "n": 1, "sl_negative": 0, "sl_positive": 1, "pnl_sum": 1.07,
    }
    # STABLE не должен поехать от контекстных полей — иначе хеш меняется каждый час
    assert "recent_trades" not in snapshot["stable"]
    assert "trades_summary" not in snapshot["stable"]