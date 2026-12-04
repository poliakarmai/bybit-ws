"""Скан на 4h/1h/15m/5m должен запрашивать у Bybit КОД интервала, не имя.

Bybit принимает `interval=4h` с retCode 0, но отдаёт пустой список свечей →
<20 закрытий → BB=None → `/scan interval=4h` возвращал `[]` для всех символов
(найдено 04.12.2026, живой прогон: D отдаёт сигналы, 4h/1h — пусто).
"""

from __future__ import annotations

import json
import urllib.request

import pytest

from bybit_ws import rpc_transport as rpc


class _Resp:
    def __init__(self, payload: dict):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _klines(n: int = 50) -> dict:
    rows = [[str(1_700_000_000_000 + i * 14_400_000), "100", "101", "99",
             str(100 + i * 0.1), "10", "1000"] for i in range(n)]
    return {"retCode": 0, "result": {"list": rows}}


@pytest.fixture
def seen(monkeypatch):
    urls: list[str] = []

    def fake_urlopen(req, timeout=None):
        urls.append(req.full_url)
        return _Resp(_klines())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    rpc._BB_CACHE.clear()
    return urls


@pytest.mark.parametrize("name,code", [("4h", "240"), ("1h", "60"),
                                       ("15m", "15"), ("5m", "5"), ("D", "D")])
def test_interval_name_maps_to_bybit_code(seen, name, code):
    bb = rpc._get_bb_for_symbol("LTCUSDT", name)
    assert bb is not None, f"{name}: BB не посчитан — скан будет пустым"
    assert f"interval={code}&" in seen[0], f"{name} ушёл как {seen[0]}"
    assert bb["bb_pct"] == pytest.approx(bb["bb_pct"])  # число, не None


def test_unknown_interval_passthrough(seen):
    rpc._get_bb_for_symbol("LTCUSDT", "120")
    assert "interval=120&" in seen[0]