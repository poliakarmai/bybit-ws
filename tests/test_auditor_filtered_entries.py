"""Агрегат отсечённых кандидатов в снимке аудитора.

Прод-дефект: при 0 позициях модель видела `positions: 0` / `signals: 0` и писала
«бот простаивает», хотя входы режут фильтры (imbalance/volume/MTF). Таблица
`counterfactual_entries` копит ровно отсечённых, и в аудиторе появился
`filtered_entries` — но его легко сломать двумя способами:

1. положить агрегат в STABLE → хеш меняется каждый час, модель зовётся впустую;
2. вернуть пустой агрегат при отсутствии таблицы → «блокировок не было» вместо
   «данных нет» (ложь в другую сторону).

Тесты фиксируют оба. БД — своя в `tmp_path`, боевая не трогается.
"""
from __future__ import annotations

import os
import sqlite3
import sys
from datetime import UTC, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from bybit_ws import auditor

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


def _db(tmp_path, rows, table=True):
    """БД с `counterfactual_entries`; rows = [(side, issues, ts), ...]."""
    path = tmp_path / "state.db"
    con = sqlite3.connect(path)
    if table:
        con.execute("CREATE TABLE counterfactual_entries ("
                    "symbol TEXT, side TEXT, score INTEGER, bb_pos REAL,"
                    "entry_price REAL, confidence REAL, issues TEXT, ts INTEGER)")
        con.executemany(
            "INSERT INTO counterfactual_entries (side, issues, ts) VALUES (?,?,?)", rows)
    else:
        con.execute("CREATE TABLE trade_history (closed_at INTEGER)")
    con.commit()
    con.close()
    return str(path)


def test_summary_counts_by_side_and_reason(tmp_path):
    """Два LONG-блока imbalance и один SHORT — считаются раздельно."""
    ts = int((NOW - timedelta(hours=1)).timestamp())
    db = _db(tmp_path, [
        ("Buy", "ob:imbalance: 0.38 < 0.55 (sell pressure — skip LONG, HIGH_VOL)", ts),
        ("Buy", "ob:imbalance: 0.52 < 0.55 (sell pressure — skip LONG, HIGH_VOL)", ts),
        ("Sell", "vol:vol_noise_0.9x", ts),
    ])
    got = auditor.counterfactual_summary(db, since=NOW - timedelta(hours=6))

    assert got["n"] == 3
    assert got["by_side"] == {"Buy": 2, "Sell": 1}
    top = got["top_reasons"][0]
    assert top["count"] == 2
    # цифры вырезаны: разные imbalance не дробят причину на ключи
    assert "0.38" not in top["reason"] and "0.52" not in top["reason"]


def test_summary_side_case_insensitive(tmp_path):
    """В таблице живут и 'Buy', и 'BUY' — регистр не должен терять строки."""
    ts = int((NOW - timedelta(minutes=10)).timestamp())
    db = _db(tmp_path, [("BUY", "ob:imbalance: 0.4 < 0.55", ts)])
    got = auditor.counterfactual_summary(db, since=NOW - timedelta(hours=6))
    assert got["by_side"] == {"Buy": 1, "Sell": 0}, got["by_side"]


def test_summary_respects_window(tmp_path):
    """Строка вне окна не попадает — иначе агрегат копит историю за месяцы."""
    old = int((NOW - timedelta(days=30)).timestamp())
    fresh = int((NOW - timedelta(minutes=5)).timestamp())
    db = _db(tmp_path, [("Buy", "ob:imbalance: 0.4", old), ("Buy", "ob:imbalance: 0.4", fresh)])
    got = auditor.counterfactual_summary(db, since=NOW - timedelta(hours=6))
    assert got["n"] == 1


def test_missing_table_returns_none_not_empty(tmp_path):
    """Нет таблицы → None («данных нет»), а НЕ пустой агрегат («блокировок не было»)."""
    db = _db(tmp_path, [], table=False)
    assert auditor.counterfactual_summary(db, since=NOW - timedelta(hours=6)) is None


def test_missing_db_returns_none(tmp_path):
    assert auditor.counterfactual_summary(str(tmp_path / "nope.db")) is None


def test_filtered_entries_is_context_not_stable(tmp_path):
    """Агрегат обязан жить в контексте: в STABLE он менял бы хеш каждый час."""
    ts = int((NOW - timedelta(minutes=30)).timestamp())
    db_path = tmp_path / "state.db"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE counterfactual_entries ("
                "symbol TEXT, side TEXT, score INTEGER, bb_pos REAL,"
                "entry_price REAL, confidence REAL, issues TEXT, ts INTEGER)")
    con.execute("INSERT INTO counterfactual_entries (side, issues, ts) VALUES (?,?,?)",
                ("Buy", "ob:imbalance: 0.38 < 0.55", ts))
    # build_snapshot читает и trade_history — без неё SnapshotError, не наш предмет
    con.execute("CREATE TABLE trade_history ("
                "closed_at INTEGER, side TEXT, pnl REAL, exit_reason TEXT)")
    con.commit()
    con.close()
    (tmp_path / "events.log").write_text("", encoding="utf-8")

    rpc = {
        "/health": {"alive": True, "last_cycle": NOW.timestamp() - 60},
        "/positions": [], "/orders": [],
        "/balance": {"equity": 85.68},
        "/config": {"strategy": {"long": {"leverage": 10, "max_positions": 12}}, "risk": {}},
        "/signals": {"long": [], "short": []},
    }
    snap = auditor.build_snapshot(
        lambda p: rpc[p], db_path=str(db_path), log_path=str(tmp_path / "events.log"),
        now=NOW, since_hours=6)

    assert snap["context"]["filtered_entries"]["by_side"]["Buy"] == 1
    assert "filtered_entries" not in snap["stable"], (
        "filtered_entries попал в STABLE — хеш будет меняться каждый час и звать модель"
    )