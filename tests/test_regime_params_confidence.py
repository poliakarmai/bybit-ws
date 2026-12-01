"""Адаптивные параметры входа не применяются по неуверенному прогнозу (30.11.2026).

Регресс: модель 72ч+ отдавала TRENDING_UP conf=34% (порог доверия 60%), гейт
LONG/SHORT его игнорировал правильно, а `auto_entry._get_regime_params` брал
параметры TRENDING_UP как есть — min_score 15 вместо 20, aggression 1.2 вместо 1.0.
То есть входы шли агрессивнее по прогнозу, которому система сама не доверяет.
"""
from bybit_ws import auto_entry
from bybit_ws import lstm_regime as L


def _params(monkeypatch, regime, conf):
    # Модуль берём из sys.modules: если другой тест успел его перезагрузить,
    # ссылка L устаревает, а auto_entry импортирует свежий объект — патч промахнётся.
    import importlib

    mod = importlib.import_module("bybit_ws.lstm_regime")
    monkeypatch.setattr(mod, "predict_regime", lambda *a, **k: {"regime": regime, "confidence": conf})
    monkeypatch.setattr(mod, "get_cached_prediction", lambda *a, **k: None)
    monkeypatch.setattr(auto_entry, "_regime_cache", {"params": None, "regime": None, "conf": 0, "ts": 0})
    return auto_entry._get_regime_params()[0]


def test_low_confidence_uses_neutral_params(monkeypatch):
    assert _params(monkeypatch, "TRENDING_UP", 34) == auto_entry.REGIME_PARAMS["NEUTRAL"]


def test_low_confidence_does_not_get_aggressive(monkeypatch):
    p = _params(monkeypatch, "TRENDING_UP", 41)
    assert p["min_score"] == 20 and p["aggression"] == 1.0


def test_confident_prediction_still_applies(monkeypatch):
    p = _params(monkeypatch, "TRENDING_UP", L.REGIME_MIN_CONFIDENCE)
    assert p == auto_entry.REGIME_PARAMS["TRENDING_UP"]


def test_threshold_matches_lstm_gate():
    """Один порог на оба потребителя — иначе гейт и параметры разъедутся."""
    assert auto_entry.REGIME_MIN_CONFIDENCE == L.REGIME_MIN_CONFIDENCE


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-q"]))