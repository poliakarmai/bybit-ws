"""Цена лимитки входа от ЖИВОГО рынка + PostOnly-кламп к биду.

Инцидент 22.12.2026: ONDOUSDT 00:01:04 после быстрого слива (bb_pos=-10%):
уровень `lower × discount` = $0.1505 оказался ВЫШЕ рынка ($0.146), PostOnly
ордер биржа отбила мгновенно (rejectReason=EC_PostOnlyWillTakeLiquidity),
а бот записал это как «Авто-вход». Плюс потолок входа считался от
`bb2['cur']` (закрытие дневной свечи на момент запроса), а не от живого бида.

Запуск: python3 -m pytest tests/test_entry_live_price.py -q
"""
import os
import sys
from pathlib import Path

os.environ.setdefault('BYBIT_LOG_SILENT', '1')
_TESTS = Path(__file__).resolve().parent
ROOT = _TESTS.parent
for p in (str(ROOT), str(_TESTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import pytest
from test_gate_integration import scan  # noqa: F401 — фикстура

# ── чистые хелперы ─────────────────────────────────────────────

def test_post_only_safe_price_clamps_above_bid():
    ae = pytest.importorskip('bybit_ws.auto_entry')
    assert ae.post_only_safe_price(0.1505, 0.146) == 0.146
    assert ae.post_only_safe_price(0.1505, 0.15) == 0.15


def test_post_only_safe_price_keeps_price_below_bid():
    ae = pytest.importorskip('bybit_ws.auto_entry')
    assert ae.post_only_safe_price(0.145, 0.146) == 0.145
    assert ae.post_only_safe_price(0.1505, 0.0) == 0.1505   # нет бида — не трогаем


def test_live_bid_prefers_bid1_and_falls_back_to_last(monkeypatch):
    ae = pytest.importorskip('bybit_ws.auto_entry')
    monkeypatch.setattr(ae, '_TICKER_CACHE', {'ts': 0.0, 'map': {}})
    monkeypatch.setattr(ae, 'bybit', lambda *a, **k: {'retCode': 0, 'result': {'list': [
        {'symbol': 'ONDOUSDT', 'bid1Price': '0.146', 'lastPrice': '0.147'},
        {'symbol': 'NEARUSDT', 'bid1Price': '', 'lastPrice': '2.10'},
    ]}})
    assert ae._live_bid('ONDOUSDT') == pytest.approx(0.146)
    assert ae._live_bid('NEARUSDT') == pytest.approx(2.10)
    assert ae._live_bid('NOPE') == 0.0


# ── прод-путь: цена ордера не выше бида ────────────────────────

def test_scan_clamps_entry_price_to_live_bid(scan, monkeypatch):
    """bb lower = 0.745, живой бид 0.74 → лимитка обязана встать на бид."""
    monkeypatch.setattr(scan.ae, '_live_bid', lambda sym: 0.74)
    scan.stub_gate('GO')
    scan.ae.auto_entry_scan({})
    assert len(scan.orders) == 1, scan.text()
    price = scan.orders[0][4]
    assert price <= 0.74, f'лимитка выше бида: {price}'
    assert price == pytest.approx(0.74)
    assert 'POST-ONLY CAP' in scan.text(), scan.text()


def test_scan_keeps_level_when_below_bid(scan, monkeypatch):
    """Негативный контроль: уровень в пределах потолка (1 % от бида) не трогаем."""
    monkeypatch.setattr(scan.ae, '_live_bid', lambda sym: 0.75)
    scan.stub_gate('GO')
    scan.ae.auto_entry_scan({})
    assert len(scan.orders) == 1, scan.text()
    assert scan.orders[0][4] == pytest.approx(0.745)
    assert 'POST-ONLY CAP' not in scan.text()


def test_scan_pulls_level_to_1pct_below_bid(scan, monkeypatch):
    """Решение 28.12.2026: уровень в 2 % под бидом подтягивается к 1 % (было 3 %)."""
    monkeypatch.setattr(scan.ae, '_live_bid', lambda sym: 0.76)
    scan.stub_gate('GO')
    scan.ae.auto_entry_scan({})
    assert len(scan.orders) == 1, scan.text()
    assert scan.orders[0][4] == pytest.approx(0.76 * 0.99, abs=1e-4)
    assert 'предел 1.0%/1 ATR' in scan.text(), scan.text()
