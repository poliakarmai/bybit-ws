#!/usr/bin/env python3
"""train_regime_v2.py — честное переобучение LSTM-режима. Только кандидат.

Отличия от bybit_ws/lstm_regime.py --train-candidate (по пунктам задачи):
  1. Признаки/seq взяты из прод-модуля (precompute_features → _calc_features,
     _get_macro_features), лейблы — прод _label_regime. Логика не дублируется.
  2. Дисбаланс классов — class_weights() только по train-части (не по всему X).
  3. Сплит СТРОГО по времени: train 70% → calib 10% → holdout 20% хронологически,
     с purge-зазором LOOKAHEAD дней на каждой границе (метки не перекрывают её).
     Никакого shuffle по индексам (в проде сплит резал X по символам — это не
     holdout, а «другие монеты»).
  4. Считается majority baseline (train-majority, деплоится как есть) и сравнение.
  5. Temperature scaling на calib + ECE на holdout до/после.
  6. Распределение max-confidence на holdout: доля conf>=60% и точность на ней.
  7. Пишет только в <worktree>/models_v2/, прод-файлы не трогает, HMAC не ставит.

Запуск: /usr/bin/python3 train_regime_v2.py [--days 900] [--epochs 60]
"""

import argparse
import json
import sys
import time
import urllib.request
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

import numpy as np

import lstm_regime

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lstm_regime import (
    CLASS_NAMES,
    LOOKAHEAD,
    N_CLASSES,
    N_FEATURES,
    SEQUENCE_LENGTH,
    TRAIN_SYMBOLS,
    FeatureScaler,
    LSTMModel,
    _get_macro_features,
    _label_regime,
    class_weights,
    label_distribution,
    precompute_features,
)

OUT_DIR = Path(__file__).resolve().parent / 'models_v2'
CACHE_DIR = OUT_DIR / 'klines_cache'
GATE_CONF = 60  # REGIME_MIN_CONFIDENCE в проде


# ── данные (публичный эндпоинт: без ключей и без записи в events.log) ──

def fetch_klines(symbol: str, days: int) -> list | None:
    """D-свечи по возрастанию времени. Кэш в models_v2/klines_cache."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cp = CACHE_DIR / f'{symbol}_D_{days}.json'
    if cp.exists():
        return json.loads(cp.read_text())

    rows, end_ms = [], None
    while len(rows) < days:
        limit = min(200, days - len(rows))
        url = (f'https://api.bybit.com/v5/market/kline?category=linear'
               f'&symbol={symbol}&interval=D&limit={limit}')
        if end_ms:
            url += f'&end={end_ms}'
        with urllib.request.urlopen(url, timeout=20) as r:
            resp = json.loads(r.read())
        if resp.get('retCode') != 0:
            print(f'  {symbol}: retCode={resp.get("retCode")} {resp.get("retMsg")}')
            break
        batch = resp['result']['list']
        if not batch:
            break
        rows = batch + rows          # Bybit отдаёт DESC
        if len(batch) < limit:
            break
        end_ms = int(batch[-1][0]) - 1
        time.sleep(0.2)

    seen, out = set(), []
    for c in rows:
        ts = int(c[0])
        if ts in seen:
            continue
        seen.add(ts)
        out.append({'ts': ts, 'open': float(c[1]), 'high': float(c[2]),
                    'low': float(c[3]), 'close': float(c[4]), 'volume': float(c[5])})
    out.sort(key=lambda k: k['ts'])
    if not out:
        return None
    cp.write_text(json.dumps(out))
    return out


def build_samples(data: list[dict], macro: list[float]):
    """Окна по SEQUENCE_LENGTH + метка + timestamp последнего бара окна.

    Цикл повторяет build_dataset прод-модуля (тот же range и те же пропуски),
    но дополнительно несёт ts — без него невозможен временной сплит.
    """
    X, y, ts = [], [], []
    for sym in data:
        closes = [k['close'] for k in sym['klines']]
        highs = [k['high'] for k in sym['klines']]
        lows = [k['low'] for k in sym['klines']]
        vols = [k['volume'] for k in sym['klines']]
        times = [k['ts'] for k in sym['klines']]

        feats = precompute_features(closes, highs, lows, vols)
        first_valid = next((j for j, f in enumerate(feats) if f is not None), None)
        if first_valid is None:
            continue

        for i in range(max(SEQUENCE_LENGTH, first_valid + SEQUENCE_LENGTH),
                       len(closes) - LOOKAHEAD):
            seq = feats[i - SEQUENCE_LENGTH:i]
            if any(f is None for f in seq):
                continue
            label = _label_regime(closes, highs, lows, i)
            if label is None:
                continue
            X.append([f + macro for f in seq])
            y.append(CLASS_NAMES.index(label))
            ts.append(times[i])

    if not X:
        return None, None, None
    X = np.nan_to_num(np.array(X, dtype=np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    return X, np.array(y, dtype=np.int64), np.array(ts, dtype=np.int64)


# ── метрики ──────────────────────────────────────────────────

def softmax(z):
    z = z - z.max(axis=1, keepdims=True)
    e = np.exp(z)
    return e / e.sum(axis=1, keepdims=True)


def macro_f1(y, pred):
    f1s = []
    for c in range(N_CLASSES):
        tp = int(((pred == c) & (y == c)).sum())
        fp = int(((pred == c) & (y != c)).sum())
        fn = int(((pred != c) & (y == c)).sum())
        if tp + fp + fn == 0:      # класса нет ни в метках, ни в прогнозах
            continue
        p = tp / (tp + fp) if tp + fp else 0.0
        r = tp / (tp + fn) if tp + fn else 0.0
        f1s.append(2 * p * r / (p + r) if p + r else 0.0)
    return float(np.mean(f1s)) if f1s else 0.0


def ece(probs, y, n_bins=15):
    conf, pred = probs.max(axis=1), probs.argmax(axis=1)
    correct = (pred == y).astype(float)
    edges = np.linspace(0.0, 1.0, n_bins + 1)
    total = 0.0
    for lo, hi in pairwise(edges):
        m = (conf > lo) & (conf <= hi) if lo > 0 else (conf >= lo) & (conf <= hi)
        if m.any():
            total += m.mean() * abs(correct[m].mean() - conf[m].mean())
    return float(total)


def reliability(probs, y, n_bins=10):
    """Таблица надёжности: средняя уверенность vs фактическая точность по бинам."""
    conf, pred = probs.max(axis=1), probs.argmax(axis=1)
    correct = (pred == y).astype(float)
    edges = np.linspace(0.0, 1.0, n_bins + 1)
    rows = []
    for i, (lo, hi) in enumerate(pairwise(edges)):
        # последний бин закрыт справа: conf==1.0 иначе не попадает никуда
        m = ((conf >= lo) & (conf <= hi)) if i == n_bins - 1 else ((conf >= lo) & (conf < hi))
        rows.append({'bin': round(float(lo), 2), 'n': int(m.sum()),
                     'conf': round(float(conf[m].mean()), 3) if m.any() else None,
                     'acc': round(float(correct[m].mean()), 3) if m.any() else None})
    return rows


def fit_temperature(logits, y):
    """Один скаляр T минимизирует NLL на calib. Grid достаточен: кривая унимодальна."""
    best_t, best_nll = 1.0, np.inf
    for t in np.exp(np.linspace(np.log(0.2), np.log(20.0), 400)):
        p = softmax(logits / t)
        nll = -np.log(np.clip(p[np.arange(len(y)), y], 1e-12, None)).mean()
        if nll < best_nll:
            best_t, best_nll = float(t), float(nll)
    return best_t


def gate_block(probs, y, label):
    """Доля предсказаний с conf>=порог и точность именно на них."""
    conf, pred = probs.max(axis=1), probs.argmax(axis=1)
    out = {'split': label, 'thresholds': {}}
    for thr in (50, 55, 60, 70):
        m = conf * 100 >= thr
        out['thresholds'][f'conf>={thr}'] = {
            'share': round(float(m.mean()), 4),
            'n': int(m.sum()),
            'acc': round(float((pred[m] == y[m]).mean()), 4) if m.any() else None,
        }
    q = np.quantile(conf * 100, [0.5, 0.9, 0.99, 1.0]).round(2).tolist()
    out['max_conf_pct_quantiles'] = {'p50': q[0], 'p90': q[1], 'p99': q[2], 'max': q[3]}
    return out


# ── обучение ─────────────────────────────────────────────────

def _self_check():
    """Метрики — деньги этого отчёта: если ECE/macro-F1 врут, врёт весь вердикт."""
    y = np.array([0, 1, 2, 0, 1])
    onehot = np.eye(3)[y]
    assert abs(ece(onehot, y)) < 1e-9, 'идеальные вероятности → ECE 0'
    assert abs(ece(np.full((5, 3), 1 / 3), y) - abs(0.4 - 1 / 3)) < 0.01, 'равномерные → ECE=|acc-conf|'
    assert macro_f1(y, y) == 1.0, 'идеальный прогноз → F1 1'
    assert macro_f1(np.array([0, 0, 0]), np.array([0, 0, 0])) == 1.0, 'вырожденный вход не делить на 0'
    assert abs(macro_f1(np.array([0, 1]), np.array([1, 0]))) == 0.0
    rel = reliability(onehot, y)
    assert sum(r['n'] for r in rel) == len(y) and all(r['acc'] == 1.0 for r in rel if r['n'])
    t = fit_temperature(np.log(onehot + 1e-3), y)
    assert 0.2 <= t <= 20.0
    print('✅ self-check ok')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--days', type=int, default=900)
    ap.add_argument('--epochs', type=int, default=60)
    ap.add_argument('--patience', type=int, default=10)
    ap.add_argument('--seed', type=int, default=0)
    ap.add_argument('--holdout', type=float, default=0.20)
    ap.add_argument('--calib', type=float, default=0.10)
    ap.add_argument('--max-class-weight', type=float, default=10.0)
    ap.add_argument('--out-suffix', default='', help='suffix for artifacts (e.g. _seed1)')
    ap.add_argument('--low-vol-range', type=float, default=None,
                    help='порог LOW_VOL: avg range < N%% (по умолчанию — прод-константа)')
    ap.add_argument('--self-check', action='store_true', help='проверить метрики на игрушечных данных')
    args = ap.parse_args()
    if args.low_vol_range is not None:
        # Порог метки — калибровочный винт: 1.5% давал 0.2% сэмплов, класс невыучим.
        lstm_regime.LOW_VOL_MAX_RANGE = args.low_vol_range

    if args.self_check:
        _self_check()
        return 0

    import torch
    from torch import nn, optim

    torch.manual_seed(args.seed)
    np.random.seed(args.seed)

    print(f'📡 Данные: {len(TRAIN_SYMBOLS)} символов × {args.days} дней (публичный API)')
    data = []
    for sym in TRAIN_SYMBOLS:
        k = fetch_klines(sym, args.days)
        if k:
            data.append({'symbol': sym, 'klines': k})
            print(f'   {sym}: {len(k)} баров')
    if not data:
        sys.exit('❌ нет данных')

    macro = _get_macro_features()   # как в проде при инференсе
    print(f'🔨 Признаки (macro={[round(m, 3) for m in macro]})...')
    X, y, ts = build_samples(data, macro)
    if X is None:
        sys.exit('❌ не удалось построить датасет')
    print(f'   Сэмплов: {len(X)} shape={X.shape}')

    # ── временной сплит (без shuffle, с purge) ──
    # Режем по уникальным ДНЯМ: у 8 символов один и тот же день = 8 сэмплов,
    # иначе граница попадает внутрь дня и train/holdout делят один бар.
    order = np.argsort(ts, kind='stable')
    X, y, ts = X[order], y[order], ts[order]
    day_ms = 86400_000
    ud = np.unique(ts // day_ms)
    i_tr = int(len(ud) * (1 - args.holdout - args.calib))
    i_ca = int(len(ud) * (1 - args.holdout))
    t0 = int(ud[i_tr]) * day_ms
    t1 = int(ud[i_ca]) * day_ms
    # purge: метка тянется LOOKAHEAD дней вперёд, сэмпл у самой границы видит
    # противоположную часть. На коротком окне зазор ужимаем, иначе calib пуст.
    gap = min(LOOKAHEAD, max(1, (i_ca - i_tr) // 3)) * day_ms
    tr = ts < t0 - gap
    ca = (ts > t0 + gap) & (ts < t1 - gap)
    ho = ts > t1 + gap
    print(f'📅 Сплит по времени: train={tr.sum()} calib={ca.sum()} holdout={ho.sum()}'
          f' (purge {gap // day_ms}д на границах)')
    for name, m in (('train', tr), ('calib', ca), ('holdout', ho)):
        print(f'   {name}: {datetime.fromtimestamp(ts[m].min() / 1000, UTC):%Y-%m-%d}'
              f' → {datetime.fromtimestamp(ts[m].max() / 1000, UTC):%Y-%m-%d}')
    if min(tr.sum(), ca.sum(), ho.sum()) == 0:
        sys.exit('❌ пустая часть сплита')

    # Скейлер — фит только на train: иначе статистика holdout протекает в обучение.
    scaler = FeatureScaler()
    Xtr = scaler.fit_transform(X[tr])
    Xca = scaler.transform(X[ca])
    Xho = scaler.transform(X[ho])

    def T(a):
        return torch.tensor(a, dtype=torch.float32)

    Xtr_t, ytr_t = T(Xtr), torch.tensor(y[tr], dtype=torch.long)
    Xca_t, yca_t = T(Xca), torch.tensor(y[ca], dtype=torch.long)
    Xho_t = T(Xho)

    w_np = np.array(class_weights(y[tr].tolist()))
    # Потолок веса: class_weights() даёт n/(k*c), и редкий класс (LOW_VOL: пара
    # сэмплов на 8 мажорах) получает вес 150 — градиент одного бага тянет всю
    # модель. Ограничение сверху — ценой недопредставленности редкого класса.
    w_np = np.minimum(w_np, args.max_class_weight)
    w = torch.tensor(w_np, dtype=torch.float32)
    print(f'⚖️  class weights (train, cap {args.max_class_weight}): {[round(float(v), 2) for v in w]}')
    criterion = nn.CrossEntropyLoss(weight=w)

    model = LSTMModel()
    opt = optim.Adam(model.parameters(), lr=1e-3, weight_decay=1e-4)
    sched = optim.lr_scheduler.ReduceLROnPlateau(opt, patience=4, factor=0.5)

    best = {'loss': np.inf, 'state': None, 'epoch': -1}
    pat = 0
    bs = 64
    print(f'🏋️ Обучение (≤{args.epochs} эпох, early stop patience={args.patience})...')
    for ep in range(args.epochs):
        model.train()
        perm = torch.randperm(len(Xtr_t))
        tot = 0.0
        for i in range(0, len(perm), bs):
            idx = perm[i:i + bs]
            opt.zero_grad()
            loss = criterion(model(Xtr_t[idx]), ytr_t[idx])
            loss.backward()
            opt.step()
            tot += loss.item()
        model.eval()
        with torch.no_grad():
            val_loss = criterion(model(Xca_t), yca_t).item()
            acc = (model(Xca_t).argmax(1) == yca_t).float().mean().item()
        sched.step(val_loss)
        if val_loss < best['loss'] - 1e-5:
            best = {'loss': val_loss, 'state': {k: v.clone() for k, v in model.state_dict().items()},
                    'epoch': ep, 'acc': acc}
            pat = 0
        else:
            pat += 1
        if (ep + 1) % 5 == 0:
            print(f'   ep{ep + 1:3d} train_loss={tot / max(1, len(perm) // bs):.4f}'
                  f' calib_loss={val_loss:.4f} calib_acc={acc:.3f}')
        if pat >= args.patience:
            print(f'   early stop на ep{ep + 1}')
            break

    model.load_state_dict(best['state'])
    model.eval()
    print(f'✅ best epoch={best["epoch"] + 1} calib_loss={best["loss"]:.4f} calib_acc={best["acc"]:.3f}')

    # ── логиты/вероятности ──
    with torch.no_grad():
        logits_ca = model(Xca_t).numpy()
        logits_ho = model(Xho_t).numpy()
    yca, yho = y[ca], y[ho]

    temp = fit_temperature(logits_ca, yca)
    p_ho, p_ca = softmax(logits_ho), softmax(logits_ca)
    p_ho_t, p_ca_t = softmax(logits_ho / temp), softmax(logits_ca / temp)

    # T подбирается по NLL, но NLL-оптимум может УХУДШИТЬ ECE (calib — другой
    # режим, чем holdout). Применяем T только если он калибрует на calib лучше
    # сырых softmax, иначе отдаём T=1.
    ece_ca_raw, ece_ca_t = ece(p_ca, yca), ece(p_ca_t, yca)
    use_t = ece_ca_t < ece_ca_raw
    t_applied = temp if use_t else 1.0
    P_ho, P_ca = (p_ho_t, p_ca_t) if use_t else (p_ho, p_ca)

    # ── baseline ──
    tr_dist = label_distribution(y[tr].tolist())
    maj_cls = int(np.argmax([tr_dist[n] for n in CLASS_NAMES]))
    ho_dist = label_distribution(yho.tolist())
    base_acc = float((yho == maj_cls).mean())                  # деплоится: всегда train-majority
    ho_maj_acc = max(ho_dist.values()) / len(yho)              # потолок «знал бы holdout»

    pred = P_ho.argmax(1)
    acc = float((pred == yho).mean())
    f1 = macro_f1(yho, pred)

    gate_ho = gate_block(P_ho, yho, f'holdout_T={t_applied:.2f}')
    gate_ca = gate_block(P_ca, yca, f'calib_T={t_applied:.2f}')
    if use_t:   # для сравнения остаётся и сырой вариант
        gate_ho_raw = gate_block(p_ho, yho, 'holdout_T=1.00')
    else:
        gate_ho_raw = None

    # Перекрытие окон: каждый сэмпл делит 6/7 окна метки с соседом. Проверяем
    # holdout на прореженной (каждый LOOKAHEAD-й) подвыборке — оценка без автокорреляции.
    idx_nov = np.arange(0, len(yho), LOOKAHEAD)
    nov_acc = float((P_ho[idx_nov].argmax(1) == yho[idx_nov]).mean())
    nov_conf = P_ho[idx_nov].max(1) * 100 >= GATE_CONF
    nov_gate_acc = (float((P_ho[idx_nov][nov_conf].argmax(1) == yho[idx_nov][nov_conf]).mean())
                    if nov_conf.any() else None)

    g60 = gate_ho['thresholds'][f'conf>={GATE_CONF}']
    beats = (acc - base_acc) >= 0.05

    metrics = {
        'generated_at': datetime.now(UTC).isoformat(),
        'script': 'train_regime_v2.py',
        'data': {'symbols': [d['symbol'] for d in data], 'days': args.days,
                 'n_bars_total': sum(len(d['klines']) for d in data),
                 'label_fn': 'lstm_regime._label_regime (LOOKAHEAD=7, +-5% / range 4% / 1.5%)',
                 'macro_features': {'btc_dominance': round(macro[0] * 100, 2),
                                    'eth_btc_ratio': round(macro[1] / 10, 5),
                                    'fear_greed': round(macro[2] * 100, 1),
                                    'caveat': 'константны для всех сэмплов (прод-поведение) → информации не несут'}},
        'split': {
            'kind': f'chronological, no shuffle, purge={gap // day_ms}d',
            'n_samples': {'train': int(tr.sum()), 'calib': int(ca.sum()), 'holdout': int(ho.sum())},
            'time_range': {k: [datetime.fromtimestamp(ts[m].min() / 1000, UTC).strftime('%Y-%m-%d'),
                               datetime.fromtimestamp(ts[m].max() / 1000, UTC).strftime('%Y-%m-%d')]
                           for k, m in (('train', tr), ('calib', ca), ('holdout', ho))},
            'class_dist': {'train': tr_dist, 'calib': label_distribution(yca.tolist()),
                           'holdout': ho_dist},
        },
        'training': {'seq_len': SEQUENCE_LENGTH, 'n_features': N_FEATURES, 'epochs_run': best['epoch'] + 1,
                     'batch_size': bs, 'lr': 1e-3, 'class_weights': [round(float(v), 3) for v in w],
                     'seed': args.seed},
        'eval': {
            'majority_class': CLASS_NAMES[maj_cls],
            'baseline_acc_train_majority': round(base_acc, 4),
            'holdout_majority_acc_oracle': round(ho_maj_acc, 4),
            'model_acc': round(acc, 4),
            'delta_vs_baseline_pp': round((acc - base_acc) * 100, 2),
            'delta_vs_holdout_majority_pp': round((acc - ho_maj_acc) * 100, 2),
            'macro_f1': round(f1, 4),
            'calibration': {
                'temperature_fit_nll': round(temp, 4),
                'temperature_applied': round(t_applied, 4),
                'selection_rule': 'T применяется только если ECE на calib улучшается',
                'ece_calib_raw': round(ece_ca_raw, 4),
                'ece_calib_tempered': round(ece_ca_t, 4),
                'ece_holdout_raw': round(ece(p_ho, yho), 4),
                'ece_holdout_tempered': round(ece(p_ho_t, yho), 4),
                'ece_holdout_applied': round(ece(P_ho, yho), 4),
                'reliability_holdout': reliability(P_ho, yho),
            },
            'gate': {'applied': gate_ho, 'raw_T1': gate_ho_raw, 'calib': gate_ca},
            'holdout_nonoverlap': {'n': len(idx_nov), 'acc': round(nov_acc, 4),
                                   'share_conf>=60': round(float(nov_conf.mean()), 4),
                                   'acc_conf>=60': None if nov_gate_acc is None else round(nov_gate_acc, 4)},
            'per_class_holdout': {
                CLASS_NAMES[c]: {
                    'n': int((yho == c).sum()),
                    'recall': round(float((pred[yho == c] == c).mean()), 3) if (yho == c).any() else None,
                    'predicted': int((pred == c).sum()),
                } for c in range(N_CLASSES)
            },
        },
        'verdict': {
            'beats_majority_baseline': bool(beats),
            'delta_pp': round((acc - base_acc) * 100, 2),
            'acc_at_gate_60': g60['acc'],
            'share_at_gate_60': g60['share'],
            'promote': False,
            'reason': 'промоушен не запрашивался; гейт conf>=60% покрывает только '
                      f'{g60["share"] * 100:.1f}% holdout',
        },
    }

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    sfx = args.out_suffix
    torch.save(model.state_dict(), OUT_DIR / f'lstm_regime_v2{sfx}.pt')
    np.savez(OUT_DIR / f'holdout{sfx}.npz', probs=P_ho, y=yho, ts=ts[ho])
    with open(OUT_DIR / f'lstm_regime_v2_scaler{sfx}.json', 'w') as f:
        json.dump({'min_': scaler.min_.tolist(), 'max_': scaler.max_.tolist(),
                   'kind': 'FeatureScaler(minmax)'}, f, indent=2)
    (OUT_DIR / f'metrics{sfx}.json').write_text(json.dumps(metrics, indent=2, ensure_ascii=False))

    # ── отчёт ──
    print('\n📊 HOLDOUT')
    print(f'   n={len(yho)}  классы: ' + ', '.join(f'{k}={v}' for k, v in ho_dist.items()))
    print(f'   baseline ({CLASS_NAMES[maj_cls]}): {base_acc:.3f}   модель: {acc:.3f}'
          f'   Δ={(acc - base_acc) * 100:+.1f} п.п.   macro-F1={f1:.3f}')
    print(f'   ECE: calib raw={ece_ca_raw:.3f} T={temp:.2f}→{ece_ca_t:.3f}'
          f' | holdout raw={ece(p_ho, yho):.3f} tempered={ece(p_ho_t, yho):.3f}'
          f' (applied T={t_applied:.2f})')
    print('   надёжность holdout (bin→conf/acc): '
          + ' '.join(f'{r["bin"]}:{r["conf"]}/{r["acc"]}(n={r["n"]})'
                     for r in reliability(P_ho, yho) if r['n']))
    print('   conf>=60%: ' + f'{g60["share"] * 100:.1f}% holdout ({g60["n"]}),'
          f' точность={g60["acc"]}')
    print(f'   max-conf квантили: {gate_ho["max_conf_pct_quantiles"]}')
    print(f'   не-перекрывающаяся подвыборка: n={len(idx_nov)} acc={nov_acc:.3f} '
          f'conf>=60%={nov_conf.mean() * 100:.1f}% acc@gate={nov_gate_acc}')
    print(f'\n🎯 Бьёт majority baseline: {"ДА" if beats else "НЕТ"} '
          f'(Δ={(acc - base_acc) * 100:+.1f} п.п., acc@gate={g60["acc"]})')
    print(f'💾 {OUT_DIR}/metrics{args.out_suffix}.json')
    return 0


if __name__ == '__main__':
    sys.exit(main())
