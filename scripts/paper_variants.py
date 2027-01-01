#!/usr/bin/env python3
"""Paper-трекер вариантов входа по РЕАЛЬНЫМ сигналам bybit-ws (только вперёд).

Правило Полякова (21.12.2026): историю до 20.12 не используем — там ручная
торговля и куча правок кода. Новые варианты проверяем только на бумаге,
начиная с эпохи 20.12.2026.

Сиды: строки trade_history, записанные record_entry() в момент постановки
лимитки (closed_at IS NULL, entry_at >= EPOCH). Для каждого сигнала пишутся
три варианта:

  cap_2h   — как в проде: лимит по цене ордера, TTL 2ч (базовая линия);
  cap_24h  — тот же уровень, TTL 24ч;
  deep_24h — лимит lower×0.855 (глубокий), TTL 24ч.

Исход считается по часовым свечам Bybit: налив (low <= уровень в окне TTL),
SL = clamp(1.5×ATR14, 3%, 10%), TP = middle BB сигнального дня,
горизонт 10 дней; оба в одном баре → SL.

Состояние: ~/.local/share/bybit-ws/paper_variants.json
Запуск: python3 scripts/paper_variants.py [--report]
"""
import json
import math
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request

DATA_DIR = os.path.expanduser('~/.local/share/bybit-ws')
STATE = os.path.join(DATA_DIR, 'paper_variants.json')
DB = os.path.join(DATA_DIR, 'state.db')
EPOCH = 1797724800  # 2026-12-20 00:00 UTC — «начали с 0»
HORIZON_H = 240      # 10 дней


def api(path, params):
    q = urllib.parse.urlencode(params)
    for _ in range(3):
        try:
            with urllib.request.urlopen('https://api.bybit.com' + path + '?' + q, timeout=20) as r:
                d = json.loads(r.read())
            if d.get('retCode') == 0:
                return d['result']
        except Exception:
            time.sleep(2)
    return {}


def load_state():
    if os.path.exists(STATE):
        return json.load(open(STATE))
    return {'seeded': {}, 'items': []}


def save_state(st):
    tmp = STATE + '.tmp'
    with open(tmp, 'w') as fh:
        json.dump(st, fh, ensure_ascii=False)
    os.replace(tmp, STATE)


def daily_stats(symbol, ts):
    """lower/mid BB(20,2) и ATR(14) по ЗАКРЫТЫМ дневным свечам до ts."""
    day_end = (ts // 86400) * 86400
    # Bybit kline не фильтрует по `end` (пустой ответ) — берём хвост и режем сами
    res = api('/v5/market/kline', {
        'category': 'linear', 'symbol': symbol, 'interval': 'D', 'limit': '120',
    })
    rows = sorted((int(x[0]), float(x[2]), float(x[3]), float(x[4])) for x in res.get('list', []))
    rows = [r for r in rows if r[0] < day_end * 1000]  # r[0] в миллисекундах, day_end — в секундах
    if len(rows) < 25:
        return None
    closes = [r[3] for r in rows]
    win = closes[-20:]
    mid = sum(win) / 20
    sd = math.sqrt(sum((c - mid) ** 2 for c in win) / 20)
    trs = []
    for i in range(1, len(rows)):
        h, l, pc = rows[i][1], rows[i][2], rows[i - 1][3]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(trs[-14:]) / 14
    return {'lower': mid - 2 * sd, 'mid': mid, 'atr': atr}


def h1_bars(symbol, start_ms):
    out = []
    cur = start_ms
    while cur < int(time.time() * 1000):
        res = api('/v5/market/kline', {
            'category': 'linear', 'symbol': symbol, 'interval': '60',
            'start': cur, 'limit': '1000',
        })
        lst = res.get('list', [])
        if not lst:
            break
        rows = sorted((int(x[0]), float(x[2]), float(x[3])) for x in lst)  # ts, high, low
        out += rows
        nxt = rows[-1][0] + 3600000
        if nxt <= cur:
            break
        cur = nxt
        time.sleep(0.2)
    return out


def resolve_variant(v, item):
    """Вернуть (status, R) для варианта: waiting | unfilled | closed."""
    t0 = item['ts'] * 1000
    t1 = t0 + v['ttl_h'] * 3600 * 1000
    bars = item['_h1']
    if not any(b[0] >= t0 for b in bars):
        return 'waiting', None
    fill_idx = next((i for i, b in enumerate(bars) if t0 <= b[0] < t1 and b[2] <= v['level']), None)
    if fill_idx is None:
        if time.time() * 1000 > t1:
            return 'unfilled', None
        return 'waiting', None
    entry = v['level']
    sl_pct = min(0.10, max(0.03, 1.5 * item['atr'] / entry))
    sl = entry * (1 - sl_pct)
    tp = item['mid']
    r_unit = entry - sl
    for b in bars[fill_idx + 1:]:
        if b[0] > t0 + HORIZON_H * 3600 * 1000:
            break
        if b[2] <= sl:
            return 'closed', -1.0
        if b[1] >= tp:
            return 'closed', (tp - entry) / r_unit
    if time.time() * 1000 > t0 + HORIZON_H * 3600 * 1000:
        # горизонт вышел: закрываем по нейтральной отметке последнего бара.
        # В кеше h1_bars лежат только (ts, high, low) — close нет, а брать low
        # или high значит смещать результат в минус/плюс по построению.
        last = (bars[-1][1] + bars[-1][2]) / 2
        return 'closed', (last - entry) / r_unit
    return 'filled', None


def _variant_specs(item):
    """Спецификации всех вариантов: имя → (уровень, ttl_h).

    Один источник правды для seed() и ensure_variants(): новый вариант,
    добавленный здесь, автоматически досоздаётся у уже засеянных сигналов,
    иначе report() показывает seeds=0 и вариант копит статистику месяцами.
    """
    lower = item['lower']
    return {
        'cap_2h': (item['base_level'], 2),
        'cap_24h': (item['base_level'], 24),
        'deep_24h': (lower * 0.855, 24),
        'd090_12h': (lower * 0.90, 12),
    }


def ensure_variants(st):
    """Досоздать отсутствующие варианты у ранее засеянных сигналов."""
    added = 0
    for it in st['items']:
        specs = _variant_specs(it)
        for name, (level, ttl) in specs.items():
            if name in it['variants']:
                continue
            it['variants'][name] = {'level': level, 'ttl_h': ttl, 'status': 'waiting', 'r': None}
            added += 1
    return added


def seed(st):
    con = sqlite3.connect(f'file:{DB}?mode=ro', uri=True)
    rows = con.execute("""
        SELECT id, symbol, side, entry_price, size, entry_at
        FROM trade_history
        WHERE closed_at IS NULL AND entry_at >= ? AND entry_price > 0
        ORDER BY id
    """, (EPOCH,)).fetchall()
    con.close()
    for rid, sym, side, price, size, ts in rows:
        key = f'{rid}'
        if key in st['seeded']:
            continue
        d = daily_stats(sym, ts)
        if not d:
            continue
        item = {
            'id': key, 'symbol': sym, 'side': side, 'ts': ts, 'base_level': price,
            'lower': d['lower'], 'mid': d['mid'], 'atr': d['atr'],
            'variants': {},
        }
        # d090_12h — из скрина на годовом кеше (52 символа, 8760 часов, fee 0.055%×2):
        # единственная ячейка, положительная во всех трёх окнах (365/180/90 дн)
        # при n≥70 — PF 2.63 / 1.45 / 1.28, avgR +0.61 / +0.20 / +0.12.
        for name, (level, ttl) in _variant_specs(item).items():
            item['variants'][name] = {'level': level, 'ttl_h': ttl, 'status': 'waiting', 'r': None}
        st['items'].append(item)
        st['seeded'][key] = ts


def tick(st):
    seed(st)
    added = ensure_variants(st)
    if added:
        print(f'[variants] досоздано {added} записей у старых сигналов', flush=True)
    open_items = [it for it in st['items'] if any(v['status'] in ('waiting', 'filled') for v in it['variants'].values())]
    for it in open_items:
        it['_h1'] = h1_bars(it['symbol'], it['ts'] * 1000 - 3600000)
        for v in it['variants'].values():
            if v['status'] in ('waiting', 'filled'):
                status, r = resolve_variant(v, it)
                if status != 'waiting':
                    v['status'] = status
                    if r is not None:
                        v['r'] = round(r, 3)
        it.pop('_h1', None)
        time.sleep(0.1)
    save_state(st)


def report(st):
    for name in ('cap_2h', 'cap_24h', 'deep_24h', 'd090_12h'):
        vs = [it['variants'][name] for it in st['items'] if name in it['variants']]
        filled = [v for v in vs if v['status'] in ('closed', 'filled')]
        closed = [v for v in vs if v['status'] == 'closed' and v['r'] is not None]
        rs = [v['r'] for v in closed]
        wins = [r for r in rs if r > 0]
        print(f'{name:9s} seeds={len(vs)} filled={len(filled)} closed={len(closed)} '
              f'WR={round(100*len(wins)/len(rs),1) if rs else None} '
              f'avgR={round(sum(rs)/len(rs),3) if rs else None}')


def main():
    st = load_state()
    tick(st)
    if '--report' in sys.argv:
        report(st)


if __name__ == '__main__':
    main()
