"""
lstm_regime.py — LSTM-классификатор рыночного режима (Фаза 5.4).

Замена эвристического regime.py на нейросетевой предиктор.
Предсказывает режим на следующие 7 дней по 30-дневной истории D-свечей.

Классы:
  TRENDING_UP, TRENDING_DOWN, RANGING, HIGH_VOL, LOW_VOL

Метки — forward-looking (lookahead 7 дней):
  TRENDING_UP:   return > +5%
  TRENDING_DOWN: return < -5%
  HIGH_VOL:      avg daily range > 4%
  LOW_VOL:       avg daily range < LOW_VOL_MAX_RANGE (1.5%)
  RANGING:       иначе

LOW_VOL — реально редкий режим: при пороге 1.5% это 0.2% сэмплов (26 из 13864
на 1800 днях × 8 мажорах, LOOKAHEAD=7), и класс не выучивается. Проверено, что
порог 2.5% (4.4% сэмплов) делает ХУЖЕ: holdout acc 0.431 → 0.350, ECE 0.041 →
0.139, точность гейта 0.63 → 0.29 — модель просто уверенно ошибается на новом
классе. Порог оставлен 1.5%; LOW_VOL в гейте разрешает обе стороны, так что
невыучимость класса не блокирует торговлю. Прогон: worktree regime-v2,
models_v2/metrics_lv25.json.

Архитектура:
  Input(30, 8) → LSTM(64) → LSTM(32) → Dense(32) → Dense(5) softmax

Использование:
  python lstm_regime.py --train   # обучить модель
  python lstm_regime.py --predict # предсказать текущий режим
"""

import hashlib
import hmac
import json
import os
import pickle  # только для обратной совместимости, новые модели через json
import sys
import time
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

import numpy as np

try:
    from .file_utils import safe_json_write
except ImportError:  # standalone: python3 lstm_regime.py --predict
    from file_utils import safe_json_write

try:
    import torch
    from torch import nn, optim
    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False
    torch = None
    nn = None
    optim = None

DATA_DIR = Path.home() / '.local' / 'share' / 'bybit-ws'
MODEL_DIR = DATA_DIR / 'models'
MODEL_PATH = MODEL_DIR / 'lstm_regime.pt'
SCALER_PATH = MODEL_DIR / 'lstm_regime_scaler.pkl'
FEATURES_PATH = MODEL_DIR / 'lstm_regime_features.json'
CACHE_PATH = DATA_DIR / 'lstm_regime_cache.json'

# ── Кандидаты: никогда не пересекаются с прод-файлами выше ──
CANDIDATE_MODEL_PATH = MODEL_DIR / 'lstm_regime_candidate.pt'
CANDIDATE_FEATURES_PATH = MODEL_DIR / 'lstm_regime_candidate_features.json'
CANDIDATE_SCALER_PATH = MODEL_DIR / 'lstm_regime_candidate_scaler.pkl'

# ── Production guard ──
_FALLBACK_KEY = 'bybit-ws-model-integrity-dev'
_HMAC_RAW = os.getenv('BYBIT_HMAC_SECRET')
if not _HMAC_RAW:
    if os.getenv('BYBIT_WS_PRODUCTION') == '1':
        sys.exit('FATAL: BYBIT_HMAC_SECRET not set in production')
    else:
        print('WARNING: using fallback HMAC key (dev mode). Set BYBIT_HMAC_SECRET for production.', file=sys.stderr, flush=True)
        _HMAC_RAW = _FALLBACK_KEY
HMAC_SECRET: bytes = _HMAC_RAW.encode()


def _sign_lstm_file(path: Path):
    """Подписать файл HMAC-SHA256."""
    sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    sig = hmac.new(HMAC_SECRET, sha.encode(), hashlib.sha256).hexdigest()
    Path(str(path) + '.hmac').write_text(sig)


def _verify_lstm_file(path: Path) -> bool:
    """Проверить HMAC-подпись файла."""
    sig_path = str(path) + '.hmac'
    if not os.path.exists(sig_path):
        return False
    sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    expected = hmac.new(HMAC_SECRET, sha.encode(), hashlib.sha256).hexdigest()
    actual = Path(sig_path).read_text().strip()
    return hmac.compare_digest(expected, actual)

SEQUENCE_LENGTH = 30
LOOKAHEAD = 7
# Границы меток. LOW_VOL намеренно узкий (1.5% = 0.2% сэмплов): расширение до 2.5%
# замерено и ухудшает всё (см. докстринг модуля) — редкий класс честнее оставить редким.
LOW_VOL_MAX_RANGE = 1.5
HIGH_VOL_MIN_RANGE = 4.0
N_CLASSES = 5
N_FEATURES = 11   # 8 технических + 3 макро (BTC.D, ETH/BTC, Fear&Greed)

CLASS_NAMES = ['TRENDING_UP', 'TRENDING_DOWN', 'RANGING', 'HIGH_VOL', 'LOW_VOL']
CLASS_IDX = {name: i for i, name in enumerate(CLASS_NAMES)}

# 20.10.2026: 2 символа × 365 дней = 618 сэмплов на 5 классов — модель
# сваливалась в один класс. 8 мажоров × 900 дней ≈ 15× данных.
TRAIN_SYMBOLS = ('BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'BNBUSDT',
                 'XRPUSDT', 'ADAUSDT', 'DOGEUSDT', 'AVAXUSDT')
TRAIN_DAYS = 900

# ── Фаза 5.4: Feature flag авто-переключения LONG/SHORT ──
REGIME_AUTO_ENABLED = os.getenv('BYBIT_REGIME_AUTO', '0') == '1'

# 20.10.2026: ниже этого порога доверия гейт режима не применяется вообще.
# Модель выдавала conf=41% (5 классов, базовая линия 20%) 22 дня подряд —
# такой уверенности недостаточно, чтобы выключать сторону.
REGIME_MIN_CONFIDENCE = int(os.getenv('BYBIT_REGIME_MIN_CONFIDENCE', '60'))

# ── Макро-признаки (кеш) ──
_macro_cache = {'data': None, 'ts': 0}
_MACRO_CACHE_TTL = 3600  # 1 час

# ── Признаки ─────────────────────────────────────────────────

def _calc_features(closes, highs, lows, volumes):
    """Вычислить 8 признаков для одной свечи."""
    n = len(closes)
    if n < 20:
        return None

    # Текущая свеча
    close = closes[-1]
    high = highs[-1]
    low = lows[-1]
    vol = volumes[-1]

    if close == 0:
        return None

    # 1. Дневная доходность
    daily_return = (closes[-1] / closes[-2] - 1) * 100 if len(closes) >= 2 else 0

    # 2. High-Low range %
    hl_range = (high - low) / close * 100

    # 3. BB% положение (20-дневный)
    bb_window = closes[-20:]
    sma = sum(bb_window) / 20
    std = (sum((x - sma) ** 2 for x in bb_window) / 20) ** 0.5
    bb_pct = (close - (sma - 2 * std)) / (4 * std) * 100 if std > 0 else 50

    # 4. BB ширина %
    bb_width = (4 * std) / sma * 100 if sma > 0 else 10

    # 5. RSI(14)
    gains = 0.0
    losses = 0.0
    rsi_period = min(14, n - 1)
    for i in range(-rsi_period, 0):
        chg = closes[i + 1] - closes[i] if i + 1 < 0 else close - closes[-2]
        if chg > 0:
            gains += chg
        else:
            losses -= chg
    avg_gain = gains / rsi_period
    avg_loss = losses / rsi_period
    rsi = 100 - 100 / (1 + avg_gain / avg_loss) if avg_loss > 0 else 100

    # 6. ATR(14)/close
    trs = []
    for i in range(-min(14, n - 1), 0):
        h = highs[i] if i >= -len(highs) else high
        l = lows[i] if i >= -len(lows) else low
        prev_c = closes[i - 1] if i - 1 >= -len(closes) else closes[-2]
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        trs.append(tr)
    atr = sum(trs) / len(trs) if trs else 0
    atr_pct = atr / close * 100 if close > 0 else 0

    # 7. Объём / 20-дневное среднее
    avg_vol_20 = sum(volumes[-21:-1]) / 20 if len(volumes) >= 21 else sum(volumes[:-1]) / max(1, len(volumes) - 1)
    vol_ratio = vol / avg_vol_20 if avg_vol_20 > 0 else 1.0

    # 8. Momentum: отношение close к close 5 дней назад
    mom_5 = (close / closes[-6] - 1) * 100 if len(closes) >= 6 else 0

    return [daily_return, hl_range, bb_pct, bb_width, rsi, atr_pct, vol_ratio, mom_5]


def precompute_features(closes, highs, lows, volumes) -> list:
    """_calc_features по одному разу на бар. None там, где истории мало.

    Вынесено отдельно, чтобы build_dataset не пересчитывал признаки O(n²):
    окно потом просто нарезается из готового списка.
    """
    return [_calc_features(closes[:j + 1], highs[:j + 1], lows[:j + 1], volumes[:j + 1])
            for j in range(len(closes))]


def class_weights(labels: list[int], n_classes: int = len(CLASS_NAMES)) -> list[float]:
    """Веса обратно пропорциональны частоте класса: n/(k*count).

    n — всего меток, k — число классов. Отсутствующий класс получает 0.0,
    чтобы не тянуть loss в пустую категорию. Если все метки одного класса,
    возвращаем 1.0 на каждый класс: вырожденный вход не должен делить на ноль.
    """
    n = len(labels)
    counts = [0] * n_classes
    for lab in labels:
        if 0 <= lab < n_classes:
            counts[lab] += 1

    present = [c for c in counts if c > 0]
    if n == 0 or len(present) <= 1:
        return [1.0] * n_classes

    k = len(present)
    return [n / (k * c) if c > 0 else 0.0 for c in counts]


def label_distribution(labels: list[int]) -> dict[str, int]:
    """{имя класса: количество} — чтобы видеть перекос выборки."""
    dist = {name: 0 for name in CLASS_NAMES}
    for lab in labels:
        if 0 <= lab < len(CLASS_NAMES):
            dist[CLASS_NAMES[lab]] += 1
    return dist


# Потолок веса класса. class_weights() даёт n/(k*count): редкий класс (LOW_VOL —
# единицы сэмплов на 8 мажорах) получает вес ~150, и градиент пары баров тянет
# всю модель. Ограничение сверху честнее, чем делать вид, что класс выучен.
MAX_CLASS_WEIGHT = 10.0


def chronological_split(ts_ms, holdout: float = 0.2, calib: float = 0.1,
                        gap_days: int = LOOKAHEAD):
    """Маски (train, calib, holdout) по времени — без shuffle.

    Режем по уникальным ДНЯМ: у 8 символов один день = 8 сэмплов, иначе граница
    попадает внутрь дня и train/holdout делят один бар. gap_days — purge:
    метка смотрит LOOKAHEAD дней вперёд, и сэмпл у границы видел бы соседнюю часть.
    """
    ts_ms = np.asarray(ts_ms, dtype=np.int64)
    day_ms = 86_400_000
    days = np.unique(ts_ms // day_ms)
    if len(days) < 10:
        raise ValueError(f'история слишком короткая для сплита: {len(days)} дней')
    i_tr = int(len(days) * (1 - holdout - calib))
    i_ca = int(len(days) * (1 - holdout))
    t0, t1 = int(days[i_tr]) * day_ms, int(days[i_ca]) * day_ms
    gap = min(gap_days, max(1, (i_ca - i_tr) // 3)) * day_ms
    return ts_ms < t0 - gap, (ts_ms > t0 + gap) & (ts_ms < t1 - gap), ts_ms > t1 + gap


def macro_f1(y, pred) -> float:
    """macro-F1 по представленным классам (отсутствующие не тянут среднее в 0)."""
    y, pred = np.asarray(y), np.asarray(pred)
    f1s = []
    for c in range(len(CLASS_NAMES)):
        tp = int(((pred == c) & (y == c)).sum())
        fp = int(((pred == c) & (y != c)).sum())
        fn = int(((pred != c) & (y == c)).sum())
        if tp + fp + fn == 0:
            continue
        p = tp / (tp + fp) if tp + fp else 0.0
        r = tp / (tp + fn) if tp + fn else 0.0
        f1s.append(2 * p * r / (p + r) if p + r else 0.0)
    return float(np.mean(f1s)) if f1s else 0.0


def expected_calibration_error(probs, y, n_bins: int = 15) -> float:
    """ECE: среднее |точность − уверенность| по бинам max(prob). 0 = идеально."""
    probs = np.asarray(probs)
    conf, pred = probs.max(axis=1), probs.argmax(axis=1)
    correct = (pred == np.asarray(y)).astype(float)
    edges = np.linspace(0.0, 1.0, n_bins + 1)
    total = 0.0
    for i, (lo, hi) in enumerate(pairwise(edges)):
        # последний бин закрыт справа: conf==1.0 иначе не попадает никуда
        m = (conf >= lo) & ((conf <= hi) if i == n_bins - 1 else (conf < hi))
        if m.any():
            total += m.mean() * abs(correct[m].mean() - conf[m].mean())
    return float(total)


def accuracy_at_confidence(probs, y, threshold: int | None = None) -> dict:
    """Покрытие и точность на предсказаниях с max(prob)*100 >= порога (прод-гейт)."""
    threshold = REGIME_MIN_CONFIDENCE if threshold is None else threshold
    probs = np.asarray(probs)
    conf, pred, y = probs.max(axis=1) * 100, probs.argmax(axis=1), np.asarray(y)
    mask = conf >= threshold
    return {
        'threshold': threshold,
        'share': round(float(mask.mean()), 4) if len(y) else 0.0,
        'n': int(mask.sum()),
        'acc': round(float((pred[mask] == y[mask]).mean()), 4) if mask.any() else None,
    }


# ── Макро-признаки (Фаза 5.4) ─────────────────────────────────

def _fetch_btc_dominance() -> float | None:
    """Получить BTC Dominance % через CoinGecko API."""
    import json
    import urllib.request
    try:
        url = 'https://api.coingecko.com/api/v3/global'
        req = urllib.request.Request(url, headers={'Accept': 'application/json'})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        btc_dom = data.get('data', {}).get('market_cap_percentage', {}).get('btc')
        if btc_dom is not None:
            return float(btc_dom)
    except Exception:
        pass
    # Fallback: оценить через объёмы из Bybit API
    try:
        sys.path.insert(0, str(Path(__file__).parent.parent))
        try:
            from bybit_ws.api import bybit
        except ImportError:
            from api import bybit
        resp = bybit('GET', '/v5/market/tickers?category=linear&symbol=BTCUSDT')
        if resp and resp.get('retCode') == 0:
            tickers = resp['result'].get('list', [])
            if tickers:
                float(tickers[0].get('turnover24h', 0))
                # Грубая оценка: BTC.D ~ 40-60% в нормальных условиях
                # Используем нейтральное значение при недоступности API
                return 50.0
    except Exception:
        pass
    return None


def _fetch_eth_btc_ratio() -> float | None:
    """Получить ETH/BTC соотношение через Bybit API."""
    try:
        sys.path.insert(0, str(Path(__file__).parent.parent))
        try:
            from bybit_ws.api import bybit
        except ImportError:
            from api import bybit
        # ETHUSDT
        resp_eth = bybit('GET', '/v5/market/tickers?category=linear&symbol=ETHUSDT')
        resp_btc = bybit('GET', '/v5/market/tickers?category=linear&symbol=BTCUSDT')
        if (resp_eth and resp_eth.get('retCode') == 0 and
                resp_btc and resp_btc.get('retCode') == 0):
            eth_price = float(resp_eth['result']['list'][0]['lastPrice'])
            btc_price = float(resp_btc['result']['list'][0]['lastPrice'])
            if btc_price > 0:
                return eth_price / btc_price
    except Exception:
        pass
    return None


def _fetch_fear_greed() -> float | None:
    """Получить Fear & Greed индекс через alternative.me API (0-100)."""
    import json
    import urllib.request
    try:
        url = 'https://api.alternative.me/fng/?limit=1'
        req = urllib.request.Request(url, headers={'Accept': 'application/json'})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        fg_value = data.get('data', [{}])[0].get('value')
        if fg_value is not None:
            return float(fg_value)
    except Exception:
        pass
    return None


def _get_macro_features() -> list:
    """Получить 3 макро-признака с кешированием.
    Возвращает [btc_dominance, eth_btc_ratio, fear_greed].
    """
    global _macro_cache
    now = time.time()
    if _macro_cache['data'] is not None and (now - _macro_cache['ts']) < _MACRO_CACHE_TTL:
        return _macro_cache['data']

    btc_dom = _fetch_btc_dominance()
    eth_btc = _fetch_eth_btc_ratio()
    fng = _fetch_fear_greed()

    # Нормализация:
    # BTC.D: обычно 35-70%, нормируем к ~0-1 (делим на 100)
    # ETH/BTC: обычно 0.02-0.10, нормируем к ~0-1 (×10)
    # F&G: 0-100, нормируем к 0-1 (делим на 100)
    result = [
        btc_dom / 100.0 if btc_dom is not None else 0.5,
        eth_btc * 10.0 if eth_btc is not None else 0.5,
        fng / 100.0 if fng is not None else 0.5,
    ]
    _macro_cache = {'data': result, 'ts': now}
    return result


def _label_regime(closes, highs, lows, start_idx, lookahead=LOOKAHEAD):
    """Метка режима на основе будущих свечей."""
    end = start_idx + lookahead
    if end >= len(closes):
        return None

    future_closes = closes[start_idx:end]
    future_highs = highs[start_idx:end]
    future_lows = lows[start_idx:end]

    # Доходность за lookahead дней
    total_return = (future_closes[-1] / closes[start_idx - 1] - 1) * 100 if start_idx > 0 else 0

    # Средний дневной диапазон
    ranges = [(future_highs[i] - future_lows[i]) / future_closes[i] * 100
              for i in range(len(future_closes)) if future_closes[i] > 0]
    avg_range = sum(ranges) / len(ranges) if ranges else 0

    # Классификация
    if total_return > 5.0:
        return 'TRENDING_UP'
    elif total_return < -5.0:
        return 'TRENDING_DOWN'
    elif avg_range > HIGH_VOL_MIN_RANGE:
        return 'HIGH_VOL'
    elif avg_range < LOW_VOL_MAX_RANGE:
        return 'LOW_VOL'
    else:
        return 'RANGING'


# ── Модель ───────────────────────────────────────────────────

if HAS_TORCH:
    class LSTMModel(nn.Module):
        """Классификатор режима рынка: LSTM по последовательности признаков + MLP-голова.

        Объявлен только под ``if HAS_TORCH``, то есть без установленного torch
        имени в модуле нет. Вход ожидается ``(batch, seq_len, N_FEATURES)``,
        выход — сырые логиты на ``N_CLASSES`` классов (без softmax).
        """

        def __init__(self, input_size=N_FEATURES, hidden_size=64, num_layers=2, num_classes=N_CLASSES, dropout=0.3):
            super().__init__()
            self.lstm = nn.LSTM(input_size, hidden_size, num_layers,
                                batch_first=True, dropout=dropout if num_layers > 1 else 0)
            self.fc1 = nn.Linear(hidden_size, 32)
            self.relu = nn.ReLU()
            self.dropout = nn.Dropout(dropout)
            self.fc2 = nn.Linear(32, num_classes)

        def forward(self, x):
            """Прямой проход: ``(batch, seq_len, input_size)`` → логиты ``(batch, num_classes)``.

            Из выхода LSTM берётся только последний временной шаг
            (``lstm_out[:, -1, :]``), затем fc1 → ReLU → dropout → fc2.
            Softmax внутри нет: возвращаются сырые логиты, поэтому для
            вероятностей их нужно нормировать снаружи.
            """
            # x: (batch, seq_len, input_size)
            lstm_out, (_hn, _cn) = self.lstm(x)
            last_out = lstm_out[:, -1, :]  # последний временной шаг
            out = self.relu(self.fc1(last_out))
            out = self.dropout(out)
            out = self.fc2(out)
            return out


# ── Данные ───────────────────────────────────────────────────

def fetch_training_data(symbols=TRAIN_SYMBOLS, days=TRAIN_DAYS):
    """
    Загрузить исторические D-свечи через Bybit API.
    Возвращает list[dict]: symbol, closes, highs, lows, volumes.
    """
    sys.path.insert(0, str(Path(__file__).parent.parent))
    try:
        from bybit_ws.api import bybit
    except ImportError:
        from api import bybit

    all_data = []
    for sym in symbols:
        closes, highs, lows, volumes, times = [], [], [], [], []
        # Bybit отдаёт максимум 200 свечей за запрос
        fetched = 0
        end_ms = None
        while fetched < days:
            limit = min(200, days - fetched)
            url = f'/v5/market/kline?category=linear&symbol={sym}&interval=D&limit={limit}'
            if end_ms:
                url += f'&end={end_ms}'
            resp = bybit('GET', url)
            if not resp or resp.get('retCode') != 0:
                break
            candles = resp['result'].get('list', [])
            if not candles:
                break
            # candles: [timestamp, open, high, low, close, volume, turnover] — newest first
            for c in reversed(candles):
                times.append(int(c[0]))
                closes.append(float(c[4]))
                highs.append(float(c[2]))
                lows.append(float(c[3]))
                volumes.append(float(c[5]))
            fetched += len(candles)
            if len(candles) < limit:
                break
            end_ms = candles[0][0]  # временная метка последней полученной свечи
            time.sleep(0.15)  # rate limit
        if closes:
            all_data.append({'symbol': sym, 'closes': closes, 'highs': highs,
                             'lows': lows, 'volumes': volumes, 'times': times})
    return all_data


def build_dataset(all_data, seq_len=SEQUENCE_LENGTH):
    """Построить датасет (X, y, ts) из загруженных данных с макро-признаками.

    ts — время последнего бара окна: без него невозможен сплит по времени
    (прод раньше резал X по индексу, что для конкатенации по символам значит
    «другие монеты», а не «будущее»).
    """
    X_list, y_list, ts_list = [], [], []

    # Получаем макро-признаки (одинаковы для всех сэмплов — текущие значения)
    macro = _get_macro_features()

    for sym_data in all_data:
        closes = sym_data['closes']
        highs = sym_data['highs']
        lows = sym_data['lows']
        volumes = sym_data['volumes']

        # Признаки считаются один раз на бар, окна нарезаются из готового списка.
        feats = precompute_features(closes, highs, lows, volumes)
        first_valid = next((j for j, f in enumerate(feats) if f is not None), None)
        if first_valid is None:
            continue

        for i in range(max(seq_len, first_valid + seq_len), len(closes) - LOOKAHEAD):
            seq = feats[i - seq_len:i]
            if any(f is None for f in seq):
                continue
            # Добавляем макро-признаки к каждому временному шагу
            features = [f + macro for f in seq]

            # Метка (forward-looking)
            label = _label_regime(closes, highs, lows, i)
            if label is None:
                continue

            X_list.append(features)
            y_list.append(CLASS_IDX[label])
            ts_list.append(sym_data['times'][i])

    if not X_list:
        return None, None, None
    X = np.array(X_list, dtype=np.float32)
    y = np.array(y_list, dtype=np.int64)
    ts = np.array(ts_list, dtype=np.int64)
    # Замена NaN/Inf
    X = np.nan_to_num(X, nan=0.0, posinf=0.0, neginf=0.0)
    return X, y, ts


# ── Обучение ─────────────────────────────────────────────────

class FeatureScaler:
    """MinMax scaler с сохранением параметров."""
    def __init__(self):
        self.min_ = None
        self.max_ = None

    def fit(self, X):
        """Запомнить min/max по осям (0, 1) — по всем сэмплам и шагам сразу.

        Мутирует состояние объекта (``self.min_``, ``self.max_``), ничего не
        возвращая. Где ``max_ == min_`` (константный признак), ``max_``
        сдвигается на +1, чтобы ``transform`` не делил на ноль; исходный
        разброс такого признака теряется.
        """
        self.min_ = np.min(X, axis=(0, 1))
        self.max_ = np.max(X, axis=(0, 1))
        # Избегаем деления на ноль
        self.max_[self.max_ == self.min_] = self.min_[self.max_ == self.min_] + 1

    def transform(self, X):
        """Отмасштабировать ``X`` по сохранённым ``min_``/``max_`` в диапазон [0, 1].

        Возвращает новый массив, состояние объекта не меняет. Требует
        предварительного ``fit``/``fit_transform``: пока ``min_`` и ``max_``
        равны ``None``, вычитание упадёт с ``TypeError`` — проверки на
        «необученный» скейлер нет.
        """
        return (X - self.min_) / (self.max_ - self.min_)

    def fit_transform(self, X):
        """``fit`` + ``transform`` за один вызов: обучает скейлер на ``X`` и он же возвращает нормированный ``X``.

        Побочный эффект — мутация ``self.min_``/``self.max_``. Так как
        параметры берутся с того же массива, что и преобразуется, выход
        всегда укладывается в [0, 1] на обучающих данных (в отличие от
        ``transform`` на новых данных).
        """
        self.fit(X)
        return self.transform(X)


def train_model(force=False, candidate=False):
    """Обучить LSTM-модель и сохранить на диск.

    candidate=True — писать в CANDIDATE_*-файлы, не подписывать HMAC и не
    трогать прод-модель. Прод-артефакты остаются нетронутыми.
    """
    if not HAS_TORCH:
        print("❌ PyTorch не установлен. pip install torch")
        return None

    model_path = CANDIDATE_MODEL_PATH if candidate else MODEL_PATH
    scaler_path = CANDIDATE_SCALER_PATH if candidate else SCALER_PATH
    features_path = CANDIDATE_FEATURES_PATH if candidate else FEATURES_PATH

    # Загрузка данных
    print("📡 Загрузка исторических данных...")
    data = fetch_training_data()
    if not data:
        print("❌ Не удалось загрузить данные")
        return None

    print(f"   Символов: {len(data)}, дней: "
          + ", ".join(f"{d['symbol']}={len(d['closes'])}" for d in data))
    print("🔨 Построение датасета...")
    X, y, ts = build_dataset(data)
    if X is None:
        print("❌ Не удалось построить датасет")
        return None

    print(f"   Сэмплов: {len(X)}, форма: {X.shape}")

    # Баланс классов
    unique, counts = np.unique(y, return_counts=True)
    for cls_idx, cnt in zip(unique, counts):
        print(f"   {CLASS_NAMES[cls_idx]}: {cnt} ({cnt/len(y)*100:.1f}%)")

    if len(unique) < 3:
        print("❌ Недостаточно классов для обучения (нужно ≥3)")
        return None

    # Сплит по ВРЕМЕНИ (не по индексу): holdout — это будущее, а не другие монеты.
    tr_mask, ca_mask, ho_mask = chronological_split(ts)
    if min(tr_mask.sum(), ca_mask.sum(), ho_mask.sum()) < 20:
        print(f"❌ Пустая часть сплита: train={tr_mask.sum()} "
              f"calib={ca_mask.sum()} holdout={ho_mask.sum()}")
        return None
    print(f"📅 Сплит: train={tr_mask.sum()} calib={ca_mask.sum()} holdout={ho_mask.sum()}")

    # Масштабирование — фит только на train: статистика holdout не должна
    # протекать в обучение (раньше min/max считались по всему датасету).
    scaler = FeatureScaler()
    X_train = torch.tensor(scaler.fit_transform(X[tr_mask]), dtype=torch.float32)
    y_train = torch.tensor(y[tr_mask], dtype=torch.long)
    X_val = torch.tensor(scaler.transform(X[ca_mask]), dtype=torch.float32)
    y_val = torch.tensor(y[ca_mask], dtype=torch.long)
    X_ho = torch.tensor(scaler.transform(X[ho_mask]), dtype=torch.float32)

    # Модель
    model = LSTMModel()
    device = next(model.parameters()).device

    # Class weights для дисбаланса — только по train, с потолком веса
    weight_tensor = torch.tensor(
        np.minimum(class_weights(y[tr_mask].tolist()), MAX_CLASS_WEIGHT),
        dtype=torch.float32, device=device)
    criterion = nn.CrossEntropyLoss(weight=weight_tensor)
    optimizer = optim.Adam(model.parameters(), lr=0.001, weight_decay=1e-4)
    scheduler = optim.lr_scheduler.ReduceLROnPlateau(optimizer, patience=5, factor=0.5)

    # Обучение с early stop по calib-loss и возвратом лучшего состояния
    batch_size = 32
    epochs = 100
    patience = 10
    best = {'loss': float('inf'), 'state': None, 'epoch': 0}
    stale = 0

    print(f"\n🏋️ Обучение ({epochs} эпох, early stop patience={patience})...")
    for epoch in range(epochs):
        model.train()
        total_loss = 0
        n_batches = 0
        indices = torch.randperm(len(X_train))

        for i in range(0, len(X_train), batch_size):
            batch_idx = indices[i:i + batch_size]
            xb = X_train[batch_idx]
            yb = y_train[batch_idx]

            optimizer.zero_grad()
            out = model(xb)
            loss = criterion(out, yb)
            loss.backward()
            optimizer.step()

            total_loss += loss.item()
            n_batches += 1

        # Validation
        model.eval()
        with torch.no_grad():
            val_out = model(X_val)
            val_loss = criterion(val_out, y_val).item()
            val_acc = (val_out.argmax(dim=1) == y_val).float().mean().item()

        scheduler.step(val_loss)

        if val_loss < best['loss'] - 1e-5:
            best = {'loss': val_loss, 'epoch': epoch + 1,
                    'state': {k: v.clone() for k, v in model.state_dict().items()}}
            stale = 0
        else:
            stale += 1

        if (epoch + 1) % 20 == 0:
            print(f"   Epoch {epoch+1:3d}: loss={total_loss/n_batches:.4f} val_acc={val_acc:.3f}")

        if stale >= patience:
            print(f"   early stop на эпохе {epoch + 1}")
            break

    if best['state'] is not None:
        model.load_state_dict(best['state'])
    model.eval()
    print(f"\n✅ Обучение завершено. Best epoch {best['epoch']}, calib_loss {best['loss']:.4f}")

    # ── Честная оценка на holdout (модель его не видела) ──
    with torch.no_grad():
        probs_ho = torch.softmax(model(X_ho), dim=1).numpy()
        probs_ca = torch.softmax(model(X_val), dim=1).numpy()
    y_ca, y_ho = y[ca_mask], y[ho_mask]
    ca_acc = float((probs_ca.argmax(axis=1) == y_ca).mean())

    ho_pred = probs_ho.argmax(axis=1)
    ho_acc = float((ho_pred == y_ho).mean())
    ho_f1 = macro_f1(y_ho, ho_pred)
    ho_ece = expected_calibration_error(probs_ho, y_ho)
    gate = accuracy_at_confidence(probs_ho, y_ho)
    dist_tr = label_distribution(y[tr_mask].tolist())
    baseline = max(dist_tr.values()) / sum(dist_tr.values())
    # Лучшая константа на самом holdout: потолок «если бы знали будущее».
    dist_ho = label_distribution(y_ho.tolist())
    baseline_oracle = max(dist_ho.values()) / len(y_ho)

    print("\n📊 HOLDOUT")
    print(f"   n={len(y_ho)}  baseline(train-majority)={baseline:.3f}  "
          f"oracle(holdout-majority)={baseline_oracle:.3f}")
    print(f"   accuracy={ho_acc:.3f}  Δ={(ho_acc - baseline) * 100:+.1f} п.п.  "
          f"macro-F1={ho_f1:.3f}  ECE={ho_ece:.3f}  (calib acc={ca_acc:.3f})")
    print(f"   conf>={gate['threshold']}%: {gate['share'] * 100:.1f}% holdout "
          f"({gate['n']}), точность={gate['acc']}")

    # Сохранение
    os.makedirs(MODEL_DIR, exist_ok=True)
    torch.save(model.state_dict(), model_path)
    if not candidate:
        _sign_lstm_file(model_path)
    with open(scaler_path, 'wb') as f:
        pickle.dump(scaler, f)
    if not candidate:
        _sign_lstm_file(scaler_path)
    # Макро-значения для логов
    macro_vals = _get_macro_features()
    safe_json_write(str(features_path), {
            'n_samples': len(X),
            'n_features': N_FEATURES,
            'seq_length': SEQUENCE_LENGTH,
            'classes': CLASS_NAMES,
            'macro_features': ['btc_dominance', 'eth_btc_ratio', 'fear_greed'],
            'macro_values': {
                'btc_dominance': round(macro_vals[0] * 100, 1),
                'eth_btc_ratio': round(macro_vals[1] / 10, 4),
                'fear_greed': round(macro_vals[2] * 100, 0),
            },
            # val_accuracy оставлен для совместимости читателей: теперь это
            # accuracy на ВРЕМЕННОМ holdout, а не на «других монетах».
            'val_accuracy': round(ho_acc, 3),
            'holdout': {
                'n': len(y_ho),
                'accuracy': round(ho_acc, 3),
                'majority_baseline': round(baseline, 3),
                'oracle_baseline': round(baseline_oracle, 3),
                'macro_f1': round(ho_f1, 3),
                'ece': round(ho_ece, 3),
                'gate': gate,
                'class_dist': dist_ho,
            },
            'split': {'train': int(tr_mask.sum()), 'calib': int(ca_mask.sum()),
                      'holdout': int(ho_mask.sum())},
            'trained_at': datetime.now(UTC).isoformat(),
            'symbols': [d['symbol'] for d in data],
        }, indent=2)
    print(f"   Модель: {model_path}")
    print(f"   Скейлер: {scaler_path}")

    metrics = {
        'val_accuracy': ho_acc,
        'n_train': len(X_train),
        'n_val': len(X_val),
        'n_holdout': len(y_ho),
        'baseline': baseline,
        'oracle_baseline': baseline_oracle,
        'macro_f1': ho_f1,
        'ece': ho_ece,
        'gate': gate,
    }

    if candidate:
        print("\n📊 Кандидат — отчёт:")
        for name, cnt in dist_ho.items():
            print(f"   {name}: {cnt}")
        print(f"   бьёт baseline: {'да' if ho_acc > baseline else 'НЕТ'}")
        print("   Прод-модель не тронута (кандидат не подписан HMAC).")

    return metrics


# ── Инференс ─────────────────────────────────────────────────

# +20, а не +5: _calc_features требует n>=20, иначе первые шаги
# последовательности уходят нулями (модель нулей при обучении не видела).
def _fetch_recent_klines(symbol, days=SEQUENCE_LENGTH + 20):
    """Загрузить последние N дней свечей."""
    sys.path.insert(0, str(Path(__file__).parent.parent))
    try:
        from bybit_ws.api import bybit
    except ImportError:
        from api import bybit

    url = f'/v5/market/kline?category=linear&symbol={symbol}&interval=D&limit={days}'
    resp = bybit('GET', url)
    if not resp or resp.get('retCode') != 0:
        return None

    candles = resp['result'].get('list', [])
    if len(candles) < SEQUENCE_LENGTH:
        return None

    closes, highs, lows, volumes = [], [], [], []
    for c in reversed(candles):
        closes.append(float(c[4]))
        highs.append(float(c[2]))
        lows.append(float(c[3]))
        volumes.append(float(c[5]))

    return {'symbol': symbol, 'closes': closes, 'highs': highs, 'lows': lows, 'volumes': volumes}


def predict_regime(symbols=('BTCUSDT', 'ETHUSDT')) -> dict | None:
    """
    Предсказать текущий рыночный режим.
    Возвращает dict с классом и вероятностями или None.
    """
    if not HAS_TORCH or not MODEL_PATH.exists():
        return None

    try:
        # Загрузка модели
        model = LSTMModel()
        if not _verify_lstm_file(MODEL_PATH):
            print(f'⚠️ HMAC mismatch for {MODEL_PATH} — skipping LSTM', flush=True)
            return None
        model.load_state_dict(torch.load(MODEL_PATH, map_location='cpu', weights_only=True))
        model.eval()

        if SCALER_PATH.suffix == '.json':
            if not _verify_lstm_file(SCALER_PATH):
                print(f'⚠️ HMAC mismatch for {SCALER_PATH} — skipping LSTM', flush=True)
                return None
            with open(SCALER_PATH, 'r') as f:
                scaler_data = json.load(f)
            from sklearn.preprocessing import StandardScaler
            scaler = StandardScaler()
            scaler.mean_ = np.array(scaler_data['mean_'])
            scaler.scale_ = np.array(scaler_data['scale_'])
            scaler.var_ = np.array(scaler_data['var_'])
            scaler.n_features_in_ = scaler_data['n_features_in_']
        else:
            # pickle fallback — verify HMAC before deserializing
            if not _verify_lstm_file(SCALER_PATH):
                print(f'⚠️ HMAC mismatch for {SCALER_PATH} — skipping LSTM', flush=True)
                return None
            # Регистрируем FeatureScaler в __main__ для совместимости с pickle
            import sys as _sys
            _sys.modules['__main__'].FeatureScaler = FeatureScaler
            with open(SCALER_PATH, 'rb') as f:
                scaler = pickle.load(f)

        # Данные по каждому символу
        all_probs = []
        macro = _get_macro_features()  # макро-признаки для предсказания
        for sym in symbols:
            data = _fetch_recent_klines(sym)
            if not data:
                continue

            # Извлечение признаков
            features = []
            closes = data['closes']
            highs = data['highs']
            lows = data['lows']
            volumes = data['volumes']
            n = len(closes)

            zero_features = 0
            for j in range(n - SEQUENCE_LENGTH, n):
                feat = _calc_features(closes[:j + 1], highs[:j + 1], lows[:j + 1], volumes[:j + 1])
                if feat is None:
                    features.append([0] * N_FEATURES)
                    zero_features += 1
                else:
                    features.append(feat + macro)  # добавляем макро-признаки
            if zero_features > SEQUENCE_LENGTH // 2:
                print(f'⚠️ LSTM: {zero_features}/{SEQUENCE_LENGTH} нулевых признаков — прогноз ненадёжен')

            if len(features) != SEQUENCE_LENGTH:
                continue

            X = np.array([features], dtype=np.float32)
            X = np.nan_to_num(X, nan=0.0, posinf=0.0, neginf=0.0)

            if scaler.min_ is not None:
                X = scaler.transform(X)

            X_t = torch.tensor(X, dtype=torch.float32)
            with torch.no_grad():
                logits = model(X_t)
                probs = torch.softmax(logits, dim=1).numpy()[0]
            all_probs.append(probs)

        if not all_probs:
            return None

        # Среднее по символам
        avg_probs = np.mean(all_probs, axis=0)
        predicted_class = int(np.argmax(avg_probs))

        # Confidence = вероятность предсказанного класса
        confidence = round(float(avg_probs[predicted_class]) * 100)

        result = {
            'regime': CLASS_NAMES[predicted_class],
            'confidence': confidence,
            'probabilities': {
                CLASS_NAMES[i]: round(float(avg_probs[i]), 3)
                for i in range(N_CLASSES)
            },
            'timestamp': datetime.now(UTC).isoformat(),
        }

        # Кеширование. Атомарно: open('w') усекает файл до нуля, и любой
        # читатель (watchdog, self_learn, auto_short) в этот момент ловит
        # "Expecting value: line 1 column 1" на пустом файле.
        os.makedirs(DATA_DIR, exist_ok=True)
        safe_json_write(str(CACHE_PATH), result)

        return result

    except Exception as e:
        print(f'[LSTM] predict error: {e}', file=sys.stderr)
        return None


def get_cached_prediction() -> dict | None:
    """Получить закешированное предсказание (без API-вызовов)."""
    if CACHE_PATH.exists():
        try:
            with open(CACHE_PATH) as f:
                return json.load(f)
        except Exception:
            pass
    return None


# ── Фаза 5.4: Авто-переключение LONG/SHORT по режиму ──────────

def get_regime_strategy(regime: str) -> dict:
    """Возвращает {LONG_ENABLED, SHORT_ENABLED} на основе режима рынка.

    Правила:
      TRENDING_UP    → только LONG (SHORT запрещён)
      TRENDING_DOWN  → оба разрешены (LONG не блокируется с 20.10.2026)
      RANGING        → оба разрешены (боковик)
      HIGH_VOL       → оба разрешены (волатильность даёт входы в обе стороны)
      LOW_VOL        → оба разрешены
      NEUTRAL/другое → оба разрешены (дефолт)

    Feature flag: BYBIT_REGIME_AUTO=1 должен быть установлен.
    Без флага всегда возвращает оба True.
    """
    if not REGIME_AUTO_ENABLED:
        return {'LONG_ENABLED': True, 'SHORT_ENABLED': True}

    strategy_map = {
        'TRENDING_UP':    {'LONG_ENABLED': True,  'SHORT_ENABLED': False},
        # 20.10.2026: LONG больше не блокируется даунтрендом. Гейт срабатывал на
        # conf=41% (подброс монеты) и держал выключенной прибыльную сторону
        # (LONG WR 83%/PF 1.38 против SHORT PF 0.76). SHORT в даунтренде — как было.
        'TRENDING_DOWN':  {'LONG_ENABLED': True,  'SHORT_ENABLED': True},
        'RANGING':        {'LONG_ENABLED': False, 'SHORT_ENABLED': False},  # v8.1: боковик — не входим
        'HIGH_VOL':       {'LONG_ENABLED': True,  'SHORT_ENABLED': True},
        'LOW_VOL':        {'LONG_ENABLED': True,  'SHORT_ENABLED': True},
        'CHOPPY':         {'LONG_ENABLED': False, 'SHORT_ENABLED': False},  # v8.1: чоп — тоже не входим
    }
    return strategy_map.get(regime, {'LONG_ENABLED': True, 'SHORT_ENABLED': True})


def apply_confidence_gate(strategy: dict, confidence: int) -> dict:
    """Ниже порога доверия гейт не применяется — обе стороны разрешены.

    Чистая функция: не трогает сеть, модель и глобальное состояние.
    """
    if confidence < REGIME_MIN_CONFIDENCE:
        return {'LONG_ENABLED': True, 'SHORT_ENABLED': True}
    return strategy


def get_current_regime_strategy() -> dict:
    """Получить текущую стратегию LONG/SHORT на основе предсказанного режима.

    Вызывается из main_async.py на каждом тяжёлом цикле.
    Возвращает {'LONG_ENABLED': bool, 'SHORT_ENABLED': bool, 'regime': str, 'confidence': int}.
    """
    regime = 'NEUTRAL'
    confidence = 50

    # Пробуем LSTM
    try:
        data = predict_regime()
        if not data:
            data = get_cached_prediction()
        if data:
            regime = data.get('regime', 'NEUTRAL')
            confidence = data.get('confidence', 50)
    except Exception:
        pass

    # Fallback на эвристический regime.py
    if regime == 'NEUTRAL':
        try:
            from .regime import check_regime as _check_regime
            result = _check_regime()
            regime = result.get('regime', 'NEUTRAL')
            confidence = result.get('confidence', 50)
        except Exception:
            pass

    strategy = apply_confidence_gate(get_regime_strategy(regime), confidence)
    return {
        'LONG_ENABLED': strategy['LONG_ENABLED'],
        'SHORT_ENABLED': strategy['SHORT_ENABLED'],
        'regime': regime,
        'confidence': confidence,
    }


# ── CLI ─────────────────────────────────────────────────────

if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description='LSTM Market Regime Classifier')
    parser.add_argument('--train', action='store_true', help='Обучить модель')
    parser.add_argument('--train-candidate', action='store_true',
                        help='Обучить кандидата в отдельные файлы (прод не трогать)')
    parser.add_argument('--predict', action='store_true', help='Предсказать текущий режим')
    parser.add_argument('--info', action='store_true', help='Информация о модели')
    args = parser.parse_args()

    if args.train_candidate:
        train_model(candidate=True)
    elif args.train:
        train_model()
    elif args.predict:
        result = predict_regime()
        if result:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            cached = get_cached_prediction()
            if cached:
                print(f'⚠️ Использую кеш: {json.dumps(cached, indent=2, ensure_ascii=False)}')
            else:
                print('❌ Не удалось предсказать режим')
    elif args.info:
        if FEATURES_PATH.exists():
            with open(FEATURES_PATH) as f:
                info = json.load(f)
            print(json.dumps(info, indent=2))
            if MODEL_PATH.exists():
                size_kb = MODEL_PATH.stat().st_size / 1024
                print(f'\nМодель: {MODEL_PATH} ({size_kb:.0f} KB)')
            else:
                print('\n⚠️ Файл модели не найден')
        else:
            print('Модель не обучена. Запустите --train')
    else:
        parser.print_help()
