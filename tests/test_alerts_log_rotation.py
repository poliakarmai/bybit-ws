"""Ротация alerts.log: отдельный файл от events.log, у него свой вызов.

Инцидент 17.12.2026: `_rotate_if_needed` жил только в `log_event`, поэтому
`events.log` ротировался, а `alerts.log` дорос до 24 МБ и не ротировался бы
никогда — вызов из `add_alert` отсутствовал. Тест закрепляет обе половины:
порог срабатывает и файл уезжает в `.1`, а свежий остаётся пустым.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bybit_ws import alerts as al


@pytest.fixture
def logfile(tmp_path, monkeypatch):
    """Изолированный лог-путь: боевой ALERTS_LOG не трогаем."""
    p = tmp_path / "alerts.log"
    monkeypatch.setattr(al, "ALERTS_LOG", str(p))
    monkeypatch.setattr(al, "ALERTS", [])
    # Внешние эффекты add_alert: пуш, telegram, events.log.
    monkeypatch.setattr(al, "log_event", lambda m: None)
    monkeypatch.setattr(al, "send_push", None, raising=False)
    return p


def test_rotate_when_over_limit(logfile, monkeypatch):
    """Файл больше лимита → уезжает в .1, рабочий становится пустым."""
    logfile.write_text("старое\n" * 10)
    # Патчим размер: порог сработает на любом содержимом.
    monkeypatch.setattr(al.os.path, "getsize", lambda p: 60 * 1024 * 1024)

    al._rotate_if_needed(str(logfile))

    assert Path(f"{logfile}.1").exists(), "старый файл не сдвинулся в .1"
    assert logfile.read_text() == "", "рабочий лог должен быть пустым"


def test_add_alert_rotates_alerts_log(logfile, monkeypatch):
    """add_alert обязан звать ротацию СВОЕГО файла, а не только events.log."""
    monkeypatch.setattr(al.os.path, "getsize", lambda p: 60 * 1024 * 1024)
    logfile.write_text("x\n" * 100)

    al.add_alert("INFO", "тестовая строка ротации")

    assert Path(f"{logfile}.1").exists(), (
        "add_alert не вызвал _rotate_if_needed(ALERTS_LOG) — файл рос бы вечно"
    )


def test_no_rotation_below_limit(logfile, monkeypatch):
    """Ниже порога ротации нет — негативный контроль."""
    monkeypatch.setattr(al.os.path, "getsize", lambda p: 1024)
    logfile.write_text("x\n")

    al.add_alert("INFO", "строка без ротации")

    assert not Path(f"{logfile}.1").exists(), "ротация сработала ниже порога"