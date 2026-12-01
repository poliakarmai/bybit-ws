"""Честная оценка режим-модели: сплит по времени, ECE, macro-F1, гейт.

Регресс, который эти тесты держат: прод-обучение резало X по индексу
(`split = int(len(X) * 0.8)`), а X собран конкатенацией по символам — то есть
«валидация» была другими монетами, а не будущим, и val_accuracy ничего не
говорила о качестве. Плюс веса классов и скейлер фитились на всём датасете.

Запуск:
    cd /home/openclaw/bybit-ws && python3 -m pytest tests/test_lstm_honest_eval.py -q
"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bybit_ws import lstm_regime as L

DAY = 86_400_000


def _ts(days: int) -> np.ndarray:
    """8 сэмплов на день — как у 8 мажоров на одном баре."""
    return np.repeat(np.arange(days) * DAY, 8)


def test_split_is_chronological_and_disjoint():
    ts = _ts(100)
    tr, ca, ho = L.chronological_split(ts, holdout=0.2, calib=0.1)

    # Части не пересекаются
    assert not (tr & ca).any() and not (tr & ho).any() and not (ca & ho).any()
    # Порядок по времени: train раньше calib раньше holdout
    assert ts[tr].max() < ts[ca].min() and ts[ca].max() < ts[ho].min()
    # Что не попало ни в одну часть — ровно зоны purge на границах
    dropped = ~(tr | ca | ho)
    assert dropped.sum() > 0, 'purge обязан выкинуть пограничные сэмплы'
    assert (ts[dropped] > ts[tr].max()).all() and (ts[dropped] < ts[ho].min()).all()


def test_split_purges_lookahead_gap():
    ts = _ts(100)
    tr, ca, _ho = L.chronological_split(ts, gap_days=L.LOOKAHEAD)

    # Метка тянется LOOKAHEAD дней вперёд: между train и calib обязан быть
    # разрыв не меньше одного дня (иначе сэмпл train видит начало calib).
    gap_ms = ts[ca].min() - ts[tr].max()
    assert gap_ms >= DAY, f'purge не применён: разрыв {gap_ms / DAY:.1f} дней'


def test_split_bad_input_raises():
    try:
        L.chronological_split(_ts(5))
    except ValueError:
        return
    raise AssertionError('короткая история должна падать, а не давать пустой holdout')


def test_scaler_fit_uses_only_given_data():
    """FeatureScaler фитится на train: min/max holdout в границы не попадают."""
    tr_x = np.array([[[1.0], [2.0]]])
    ho_x = np.array([[[100.0], [200.0]]])
    scaler = L.FeatureScaler()
    scaler.fit(tr_x)
    assert scaler.max_[0] == 2.0, 'скейлер обучен не только на train'
    # holdout трансформируется теми же границами → выходит за [0,1], а не подгоняется
    assert scaler.transform(ho_x)[0, 0, 0] > 1.0


def test_ece_zero_for_perfect_and_high_for_wrong_confidence():
    y = np.array([0, 1, 2, 0, 1])
    perfect = np.eye(3)[y]
    assert L.expected_calibration_error(perfect, y) < 1e-9

    # Уверенность 1.0 у неверного прогноза → ECE ≈ 1
    wrong = np.zeros((2, 3))
    wrong[:, 0] = 1.0
    assert abs(L.expected_calibration_error(wrong, np.array([1, 2])) - 1.0) < 1e-9


def test_macro_f1_degenerate_safe():
    y = np.array([0, 0, 1])
    assert L.macro_f1(y, y) == 1.0
    assert L.macro_f1(np.array([0, 1]), np.array([1, 0])) == 0.0
    # Класс, которого нет ни в метках, ни в прогнозах, не тянет среднее в 0
    assert L.macro_f1(np.array([0, 0]), np.array([0, 0])) == 1.0


def test_accuracy_at_confidence_counts_only_confident():
    probs = np.array([[0.9, 0.05, 0.025, 0.025, 0.0],
                      [0.2, 0.2, 0.2, 0.2, 0.2]])
    y = np.array([0, 1])
    gate = L.accuracy_at_confidence(probs, y, threshold=60)
    assert gate['n'] == 1 and gate['share'] == 0.5 and gate['acc'] == 1.0
    # Ничего не прошло порог → acc=None, а не падение
    assert L.accuracy_at_confidence(probs, y, threshold=95)['acc'] is None


def test_class_weight_cap_constant():
    # Потолок нужен, чтобы вес редкого класса (150 у LOW_VOL) не валил градиент
    assert 1.0 <= L.MAX_CLASS_WEIGHT <= 50.0
    raw = L.class_weights([0] * 300 + [1] * 2, n_classes=2)
    assert max(np.minimum(raw, L.MAX_CLASS_WEIGHT)) == L.MAX_CLASS_WEIGHT


if __name__ == '__main__':
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    for t in tests:
        t()
    print(f'OK: {len(tests)}/{len(tests)}')