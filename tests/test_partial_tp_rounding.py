"""partial_tp: qty к qtyStep и цена к tickSize (ONDO 22.12 — Bybit отбивал новые TP)."""
from decimal import Decimal


def test_round_tp_qty_price_ondo(monkeypatch):
    from bybit_ws import auto_tp
    from bybit_ws import partial_tp as ptp
    monkeypatch.setattr(auto_tp, "_get_qty_limits", lambda s: (1.0, 1.0))
    monkeypatch.setattr("bybit_ws.api.get_tick_size", lambda s: 0.0001)
    q, p = ptp._round_tp_qty_price("ONDOUSDT", 98.4, 0.21144321)
    assert q == 98.0 and float(q).is_integer()
    d = Decimal(str(p)) / Decimal("0.0001")
    assert d == d.to_integral_value(), f"price {p} не кратен тику"


def test_round_tp_qty_price_below_min(monkeypatch):
    from bybit_ws import auto_tp
    from bybit_ws import partial_tp as ptp
    monkeypatch.setattr(auto_tp, "_get_qty_limits", lambda s: (1.0, 1.0))
    monkeypatch.setattr("bybit_ws.api.get_tick_size", lambda s: 0.0001)
    q, _ = ptp._round_tp_qty_price("ONDOUSDT", 0.4, 0.2)
    assert q == 0.0, "qty меньше minOrderQty — ордер не ставим"


def test_round_tp_fail_open_without_limits(monkeypatch):
    from bybit_ws import auto_tp
    from bybit_ws import partial_tp as ptp
    monkeypatch.setattr(auto_tp, "_get_qty_limits", lambda s: (None, None))
    q, p = ptp._round_tp_qty_price("XUSDT", 10.5, 1.2345)
    assert (q, p) == (10.5, 1.2345), "нет лимитов — поведение как раньше"


def test_partial_tp_places_tick_safe_orders(monkeypatch):
    from bybit_ws import auto_tp
    from bybit_ws import partial_tp as ptp
    monkeypatch.setattr(ptp, "_load_state", dict)
    monkeypatch.setattr(ptp, "_save_state", lambda s: None)
    monkeypatch.setattr(ptp, "get_bb_data", lambda sym: {"sma": 0.21144321, "upper": 0.26464321, "bb_pct": 60})
    monkeypatch.setattr(ptp, "calculate_split", lambda *a, **k: (0.3, 0.7))
    monkeypatch.setattr(ptp, "fetch_funding_total", lambda *a, **k: 0.0)
    monkeypatch.setattr(ptp, "fetch_orders", lambda: {"o1": {"symbol": "ONDOUSDT", "kind": "TP", "orderId": "o1"}})
    monkeypatch.setattr(auto_tp, "_get_qty_limits", lambda s: (1.0, 1.0))
    monkeypatch.setattr("bybit_ws.api.get_tick_size", lambda s: 0.0001)
    seen = []

    def fake_place(sym, side, otype, qty, price, **k):
        seen.append((qty, price))
        return {"retCode": 0, "result": {"orderId": f"n{len(seen)}"}}

    monkeypatch.setattr(ptp, "place_order", fake_place)
    monkeypatch.setattr(ptp, "cancel_order", lambda *a, **k: None)
    ptp.check_partial_tp({"ONDOUSDT": {
        "size": 328.0, "side": "Buy", "entry": 0.152, "mark": 0.1516,
        "openTime": 0, "cumRealisedPnl": 0.0, "positionIdx": 0,
    }})
    assert seen, "TP не выставлены"
    for qty, price in seen:
        assert qty == int(qty), f"qty {qty} не по шагу"
        d = Decimal(str(price)) / Decimal("0.0001")
        assert d == d.to_integral_value(), f"price {price} не по тику"
