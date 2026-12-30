"""Тесты onchain.py — без реальной сети (всё мокается)."""
import json
import time

import pytest

import bybit_ws.onchain as oc


class FakeResp:
    def __init__(self, data=None, status=200, exc=None):
        self._data = data or {}
        self.status_code = status
        self._exc = exc

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx
            raise httpx.HTTPStatusError("err", request=None, response=self)

    def json(self):
        if self._exc:
            raise self._exc
        return self._data


GOOD = {
    "cvdd": {"d": "2026-12-29", "unixTs": 1, "cvdd": 14929.6},
    "mayer-multiple": {"d": "2026-12-29", "unixTs": 1, "mayerMultiple": 0.7052},
    "investor-price": {"d": "2026-12-23", "unixTs": 1, "investorPrice": 44686.57, "delayed": True},
    "nupl": {"d": "2026-12-23", "unixTs": 1, "nupl": -0.052, "delayed": True},
    "puell-multiple": {"d": "2026-12-23", "unixTs": 1, "puellMultiple": 0.5335, "delayed": True},
}


def _mock_httpx(monkeypatch, mapping):
    calls = []

    def get(url, timeout=10.0):
        calls.append(url)
        slug = url.split("/v1/")[1].split("/")[0]
        v = mapping.get(slug)
        if callable(v):
            return v()
        return FakeResp(v if isinstance(v, dict) else {"d": "x"})

    monkeypatch.setattr("httpx.get", get)
    return calls


def test_fetch_parses_five_metrics(monkeypatch):
    _mock_httpx(monkeypatch, GOOD)
    out = oc.fetch_onchain_metrics()
    assert out["errors"] == {}
    m = out["metrics"]
    assert set(m) == {"cvdd", "mayer-multiple", "investor-price", "nupl", "puell-multiple"}
    assert m["cvdd"]["value"] == pytest.approx(14929.6)
    assert m["cvdd"]["d"] == "2026-12-29"
    assert m["cvdd"]["delayed"] is False
    assert m["investor-price"]["value"] == pytest.approx(44686.57)
    assert m["investor-price"]["delayed"] is True


def test_fetch_429_goes_to_errors(monkeypatch):
    def rate_limited():
        return FakeResp({"error": {"status": 429, "code": "RATE_LIMIT_HOUR_EXCEEDED"}})
    _mock_httpx(monkeypatch, {k: rate_limited for k in GOOD})
    out = oc.fetch_onchain_metrics()
    assert out["metrics"] == {}
    assert len(out["errors"]) == 5
    assert "429" in out["errors"]["cvdd"] or "error" in out["errors"]["cvdd"].lower()


def test_fetch_timeout_and_bad_json(monkeypatch):
    import httpx

    def boom():
        raise httpx.TimeoutException("t")

    def bad_json():
        r = FakeResp({})
        r.json = lambda: (_ for _ in ()).throw(ValueError("bad json"))
        return r

    mapping = {k: boom for k in GOOD}
    mapping["cvdd"] = bad_json
    _mock_httpx(monkeypatch, mapping)
    out = oc.fetch_onchain_metrics()
    assert "cvdd" in out["errors"]
    assert "Timeout" in out["errors"]["mayer-multiple"]


def test_cache_skips_network(monkeypatch, tmp_path):
    cache = tmp_path / "onchain.json"
    cache.write_text(json.dumps({"mode": "neutral", "price": 48000}))
    monkeypatch.setattr(oc, "ONCHAIN_CACHE", str(cache))

    called = {"n": 0}

    def fetch():
        called["n"] += 1
        return {"metrics": {}, "errors": {}, "from_cache": False}

    res = oc.check(now=time.time(), fetch=fetch)
    assert called["n"] == 0
    assert res == ""


def test_compute_bbw():
    assert oc.compute_bbw([100.0] * 20) == pytest.approx(0.0)
    rising = [100.0 + i for i in range(20)]
    assert oc.compute_bbw(rising) > 0
    assert oc.compute_bbw([1.0] * 5, period=20) is None


def test_pct_below_200dma():
    down = [300.0 - i for i in range(260)]  # монотонно вниз: последние ниже 200dma
    assert oc.pct_below_200dma_30d(down) == pytest.approx(1.0)
    up = [100.0 + i for i in range(260)]
    assert oc.pct_below_200dma_30d(up) == pytest.approx(0.0)
    assert oc.pct_below_200dma_30d([1.0] * 100) is None


def _metrics(inv=44686.57):
    return {
        "cvdd": {"value": 14929.6, "d": "2026-12-29", "delayed": False},
        "mayer-multiple": {"value": 0.7052, "d": "2026-12-29", "delayed": False},
        "investor-price": {"value": inv, "d": "2026-12-23", "delayed": True},
        "nupl": {"value": -0.052, "d": "2026-12-23", "delayed": True},
        "puell-multiple": {"value": 0.5335, "d": "2026-12-23", "delayed": True},
    }


def test_build_observation_modes():
    m = _metrics()
    obs = oc.build_observation(44900.0, m, [100.0] * 25, [100.0] * 260)
    assert obs["entry_zone"] is True
    assert obs["mode"] == "entry_zone"

    obs = oc.build_observation(41000.0, m, [100.0] * 25, [100.0] * 260)
    assert obs["invalidated"] is True
    assert obs["mode"] == "invalidated"

    obs = oc.build_observation(127000.0, m, [100.0] * 25, [100.0] * 260)
    assert obs["breakout_watch"] is True
    assert obs["mode"] == "breakout_watch"

    obs = oc.build_observation(90000.0, m, [100.0] * 25, [100.0] * 260)
    assert obs["mode"] == "neutral"
    assert set(obs["stale"]) == {"investor-price", "nupl", "puell-multiple"}


def test_check_alert_only_on_mode_change(monkeypatch, tmp_path):
    cache = tmp_path / "onchain.json"
    monkeypatch.setattr(oc, "ONCHAIN_CACHE", str(cache))

    calls = []

    def bybit(method, path):
        calls.append(path)
        if "interval=M" in path:
            return {"result": {"list": [[0, 0, 0, 0, "100", 0]] * 25}}
        return {"result": {"list": [[0, 0, 0, 0, "44900", 0]] * 260}}

    monkeypatch.setattr(oc, "bybit", bybit)

    def fetch():
        return {"metrics": _metrics(), "errors": {}, "from_cache": False}

    # первый прогон: prev_mode нет → алерт пустой, файл создан
    r1 = oc.check(now=1_900_000_000, fetch=fetch)
    assert r1 == ""
    assert cache.exists()
    assert json.loads(cache.read_text())["mode"] == "entry_zone"

    # второй прогон с тем же режимом (кэш свежий) → пусто и сеть не трогаем
    r2 = oc.check(now=1_900_000_000 + 10, fetch=fetch)
    assert r2 == ""

    # третий: протухший кэш + сменившийся режим → алерт
    monkeypatch.setattr(oc, "CACHE_TTL", 0, raising=False)
    monkeypatch.setattr(oc, "bybit", lambda m, p: {"result": {"list": [[0, 0, 0, 0, "41000", 0]] * 30}})
    r3 = oc.check(now=1_900_000_000 + 20, fetch=lambda: {"metrics": _metrics(), "errors": {}, "from_cache": False})
    assert "entry_zone" in r3 and "invalidated" in r3
