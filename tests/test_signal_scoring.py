"""Тесты signal_scoring: чистый 9-метричный скоринг.

Ожидаемые значения посчитаны ВРУЧНУГУ по формулам (не пересчётом кода) —
тест ловит ошибки извлечения формул из gridsignal_scanner.py, а не повторяет их.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bybit_ws import signal_scoring as ss


# ── LONG: ручной расчёт ──
# BTC (tier S=10), bb_pos=15 → bb 12, turnover 600M → vol 10, streak 4 → 8,
# w=40,m=45 → wm 5, funding 1e-5 → 5, width 5 → vola 5, quality 0.75 → 4, rsi 22 → 5
# raw = 10 + 36 + 20 + 16 + 5 + 5 + 5 + 4 + 5 = 106 → 106/12 = 8.8
# бонусы: D/W/M < 50 и bb<25 → +0.4; rsi<30 и bb<25 → +0.3 → 9.5
LONG_METRICS = {
    'symbol': 'BTCUSDT', 'bb_pos': 15, 'bb_width': 5, 'streak_days': 4,
    'turnover': 600_000_000, 'funding': 0.00001, 'w_pos': 40, 'm_pos': 45,
    'rsi': 22, 'tier': 'S',
}


def test_score_long_full_metrics():
    result = ss.score_long(LONG_METRICS)
    assert result is not None
    assert result['score'] == 9.5
    assert result['breakdown']['bb'] == 12
    assert result['breakdown']['volume'] == 10
    assert result['breakdown']['wm'] == 5


def test_score_long_no_bonuses_without_m():
    """Деградация M-BB: wm односторонний (3), D/W/M-бонус не начисляется."""
    metrics = {**LONG_METRICS, 'm_pos': None}
    result = ss.score_long(metrics)
    assert result is not None
    assert result['breakdown']['wm'] == 3          # односторонний, не 5
    # raw = 106 − 5(wm) + 3(wm) = 104 → 8.7; RSI-бонус +0.3 остаётся (rsi<30, bb<25)
    assert result['score'] == 9.0


def test_score_long_autoskip_overheated():
    assert ss.score_long({**LONG_METRICS, 'bb_pos': 81}) is None


def test_score_long_autoskip_low_turnover():
    assert ss.score_long({**LONG_METRICS, 'turnover': 999_999}) is None


def test_score_long_autoskip_tier_e():
    assert ss.score_long({**LONG_METRICS, 'symbol': 'UNKNOWNCOIN', 'tier': None}) is None


def test_score_long_banned():
    assert ss.score_long({**LONG_METRICS, 'symbol': 'BLESSUSDT'}) is None


# ── SHORT: ручной расчёт ──
# WLD (tier B → TIER_SCORE_SHORT 5), bb_pos=93 → bb 12, turnover 415M → vol 8,
# streak 3 → 8, w=60,m=70 → wm 5, funding 5e-4 → 5, width 20 → vola 5,
# quality ((100-93)/100)*20 = 1.4 → 4, rsi 78 → 5
# raw = 5 + 36 + 16 + 16 + 5 + 5 + 5 + 4 + 5 = 97 → 97/12 = 8.1
# бонусы: bb>85,w>50,m>50 → +0.4; rsi>70,bb>85 → +0.3 → 8.8
SHORT_METRICS = {
    'symbol': 'WLDUSDT', 'bb_pos': 93, 'bb_width': 20, 'streak_days': 3,
    'turnover': 415_000_000, 'funding': 0.0005, 'w_pos': 60, 'm_pos': 70,
    'rsi': 78, 'tier': 'B',
}


def test_score_short_full_metrics():
    result = ss.score_short(SHORT_METRICS)
    assert result is not None
    assert result['score'] == 8.8
    assert result['breakdown']['fundamental'] == 5   # TIER_SCORE_SHORT['B']


def test_score_short_autoskip_not_overheated():
    assert ss.score_short({**SHORT_METRICS, 'bb_pos': 69}) is None


def test_score_short_wm_degradation_bounded():
    """M-BB отсутствует: wm ∈ {1,3} (никогда 5), бонусы не начисляются."""
    for w_pos in (None, 30, 60):
        result = ss.score_short({**SHORT_METRICS, 'w_pos': w_pos, 'm_pos': None})
        assert result is not None
        assert result['breakdown']['wm'] in (1, 3)


def test_score_short_no_rsi_confluence_bonus():
    """RSI=None → rsi_score 1 и конфлюенс-бонус не начисляется."""
    result = ss.score_short({**SHORT_METRICS, 'rsi': None})
    assert result is not None
    assert result['breakdown']['rsi'] == 1


def test_wm_score_symmetry():
    """wm_score: согласованность даёт 5 только при обоих TF; один TF → 3."""
    assert ss.wm_score(20, 40, 45, 'long') == 5
    assert ss.wm_score(20, 40, None, 'long') == 3
    assert ss.wm_score(20, None, 45, 'long') == 3
    assert ss.wm_score(20, 60, 60, 'long') == 1
    assert ss.wm_score(90, 60, 60, 'short') == 5
    assert ss.wm_score(90, 60, None, 'short') == 3


def test_wm_score_strict_mode():
    """strict=True: любой TF отсутствует → 1 (точное старое поведение сканера)."""
    assert ss.wm_score(20, 40, None, 'long', strict=True) == 1
    assert ss.wm_score(20, None, 45, 'long', strict=True) == 1
    assert ss.wm_score(20, 40, 45, 'long', strict=True) == 5
    assert ss.wm_score(90, 60, None, 'short', strict=True) == 1


def test_score_long_wm_strict_flag():
    """wm_strict=True в метриках → при отсутствии M-BB wm=1, не 3."""
    result = ss.score_long({**LONG_METRICS, 'm_pos': None, 'wm_strict': True})
    assert result is not None
    assert result['breakdown']['wm'] == 1


def test_apply_ml_adjustment_fail_open():
    """ML недоступен (нет joblib в окружении тестов) → score возвращается как есть."""
    score = ss.apply_ml_adjustment(7.3, {'price': 100.0, 'lower_bb': 90.0})
    assert isinstance(score, float)
    # при отсутствующем ML результат == вход; при доступном — в диапазоне 0-10
    assert 0 <= score <= 10