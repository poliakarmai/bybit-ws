"""Троттлинг лога «депозит < min»: сигнал остаётся, спам — нет.

Инцидент 31.10.2026: 305 строк `💸 Депозит ... входы заблокированы` за 1.5 суток.
16.12.2026 повторилось — 539 строк за 6 часов, потому что `calculate_margin`
зовётся на КАЖДОГО кандидата в цикле, а дедупликации у этого лога не было.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bybit_ws import position_sizing as ps


@pytest.fixture
def captured(monkeypatch):
    """Перехватить log_event и сбросить состояние троттлинга."""
    events: list[str] = []
    monkeypatch.setattr(ps, "log_event", lambda m: events.append(m))
    monkeypatch.setattr(ps, "_DEPOSIT_LAST_LOG_TS", 0.0)
    return events


def test_repeated_blocks_log_once(captured):
    """10 вызовов подряд при низком депозите → ровно одна строка."""
    for _ in range(10):
        ps._log_deposit_block(12.5, 30.0)
    assert len(captured) == 1
    assert "Депозит $12.5 < $30.0" in captured[0]


def test_second_block_after_cooldown_logs_again(captured, monkeypatch):
    """Через час — снова логируем: сигнал не должен исчезнуть навсегда."""
    ps._log_deposit_block(12.5, 30.0)
    assert len(captured) == 1

    # сдвигаем «сейчас» за пределы окна
    real_time = ps.time.time
    monkeypatch.setattr(ps.time, "time", lambda: real_time() + ps.DEPOSIT_LOG_COOLDOWN + 1)
    ps._log_deposit_block(12.4, 30.0)
    assert len(captured) == 2


def test_block_within_cooldown_silent(captured, monkeypatch):
    """Чуть меньше часа — тихо."""
    ps._log_deposit_block(12.5, 30.0)
    real_time = ps.time.time
    monkeypatch.setattr(ps.time, "time", lambda: real_time() + ps.DEPOSIT_LOG_COOLDOWN - 60)
    ps._log_deposit_block(12.0, 30.0)
    assert len(captured) == 1


def test_calculate_margin_returns_zero_when_deposit_low(captured, monkeypatch):
    """Гейт по-прежнему блокирует вход: маржа 0 (троттлинг не должен его отключить)."""
    monkeypatch.setattr(ps, "get_deposit", lambda: 12.5)
    margin = ps.calculate_margin(score=7.0)
    assert margin == 0
    assert len(captured) == 1, "первое срабатывание обязано попасть в лог"


def test_calculate_margin_spam_is_limited(captured, monkeypatch):
    """30 кандидатов за цикл → одна строка, а не 30."""
    monkeypatch.setattr(ps, "get_deposit", lambda: 12.5)
    for _ in range(30):
        assert ps.calculate_margin(score=7.0) == 0
    assert len(captured) == 1