"""Латч-алармы по цене (порт ядра 6414/flatline на Python).

Идея flatline: линия-триггер, зона предупреждения, залипание (latch) после
пробоя, которое держится, даже если цена вернулась, пока не придёт ACK;
снуз; трейлинг-линия, которая не ослабляется; скоринг опасности; «плохая
линия» без цены (feed lost), funding против стороны, вик за минуту.

Интеграция с циклом main_async: `check_flat_alarms(positions)` вызывается
каждый цикл (лёгкая проверка), цены берутся из positions (mark) и WS-кеша
`ws_client.get_price()`, события пишутся в alerts.log через add_alert и в
Telegram через send_telegram_alert.

Данные:
  ~/.local/share/bybit-ws/flat_alarms.json        — линии (правит Алексей)
  ~/.local/share/bybit-ws/flat_alarms_state.json  — состояние (латч, пик, снуз)

Формат flat_alarms.json:
  {"alerts": [{"id": "btc-48k", "symbol": "BTCUSDT", "direction": "BELOW",
               "trigger": 48000, "warn_pct": 2.0, "trailing": false,
               "trail_pct": 2.0, "label": ""}]}

CLI: python3 -m bybit_ws.flat_alarms arm|list|ack|snooze|demo|tick
"""

from __future__ import annotations

import json
import math
import os
import time

APPROACHING_PCT = 2.0
CRITICAL_PCT = 0.5
SAFE_ROOM_PCT = 5.0

ALARMS_FILE = os.path.join(os.path.expanduser('~/.local/share/bybit-ws'), 'flat_alarms.json')
STATE_FILE = os.path.join(os.path.expanduser('~/.local/share/bybit-ws'), 'flat_alarms_state.json')


def _default_dir() -> str:
    """Папка данных bybit-ws (тот же DATA_DIR, что constants.DATA_DIR)."""
    return os.path.dirname(ALARMS_FILE)


def norm_dir(direction: str) -> str:
    return 'ABOVE' if str(direction).upper() == 'ABOVE' else 'BELOW'


def finite_price(price) -> bool:
    try:
        p = float(price)
    except (TypeError, ValueError):
        return False
    return math.isfinite(p) and p > 0.0


def crossed(direction: str, price: float, trigger: float) -> bool:
    """BELOW срабатывает строго ниже триггера, ABOVE — строго выше."""
    if not finite_price(price) or not finite_price(trigger):
        return False
    if norm_dir(direction) == 'ABOVE':
        return price > trigger
    return price < trigger


def distance_pct(direction: str, price: float, trigger: float) -> float:
    """Знаковый запас до триггера в % от триггера; >0 — ещё на безопасной стороне."""
    if not finite_price(price) or not finite_price(trigger):
        return 0.0
    if norm_dir(direction) == 'ABOVE':
        return (trigger - price) / trigger * 100.0
    return (price - trigger) / trigger * 100.0


def ratchet_extreme(direction: str, extreme: float, price: float) -> float:
    """BELOW тянет вверх максимум, ABOVE — вниз минимум."""
    if not finite_price(price):
        return extreme
    if not finite_price(extreme):
        return price
    if norm_dir(direction) == 'ABOVE':
        return min(extreme, price)
    return max(extreme, price)


def trail_line(direction: str, extreme: float, trail_pct: float, trail_amount: float = 0.0) -> float:
    """Трейлинг-линия: отступ от экстремума в % (или абсолютной сумме)."""
    if not finite_price(extreme):
        return 0.0
    if trail_amount > 0.0:
        if norm_dir(direction) == 'ABOVE':
            return extreme + trail_amount
        nxt = extreme - trail_amount
        return max(0.0, nxt)
    pct = trail_pct if trail_pct > 0.0 else 2.0
    if norm_dir(direction) == 'ABOVE':
        return extreme * (1.0 + pct / 100.0)
    return extreme * (1.0 - pct / 100.0)


def effective_trigger(direction: str, base: float, trailing: bool, extreme: float,
                      trail_pct: float, trail_amount: float = 0.0) -> float:
    """Линия никогда не ослабляется: BELOW только вверх, ABOVE только вниз."""
    if not trailing or not finite_price(base):
        return base
    trailed = trail_line(direction, extreme, trail_pct, trail_amount)
    if not finite_price(trailed):
        return base
    if norm_dir(direction) == 'ABOVE':
        return min(base, trailed)
    return max(base, trailed)


def score_of(severity: str, room_pct: float) -> int:
    """Скор опасности 0–100 (TRIGGERED=100, SAFE=0)."""
    if severity == 'TRIGGERED':
        return 100
    if severity == 'NO_PRICE':
        return 0
    if room_pct <= 0.0:
        return 99
    if room_pct >= SAFE_ROOM_PCT:
        return 0
    return max(0, min(99, int((SAFE_ROOM_PCT - room_pct) / SAFE_ROOM_PCT * 99.0)))


def _severity(latched: bool, silenced: bool, has_price: bool, room_pct: float) -> str:
    if latched and not silenced:
        return 'TRIGGERED'
    if not has_price:
        return 'NO_PRICE'
    if room_pct <= CRITICAL_PCT:
        return 'CRITICAL'
    if room_pct <= APPROACHING_PCT:
        return 'APPROACHING'
    return 'SAFE'


def evaluate_alert(alert: dict, prices: dict, now_ms: int, op: str = 'eval',
                   ack_ids: list | None = None, snooze_ms: int = 300000) -> dict:
    """Пересчитать одну линию: вернуть новое состояние (латч/снуз/severity)."""
    direction = norm_dir(alert.get('direction', 'BELOW'))
    raw = prices.get(alert.get('symbol', ''))
    has_price = finite_price(raw)
    price = float(raw) if has_price else 0.0
    peak = alert.get('peak_price') or 0.0
    if alert.get('trailing') and has_price:
        peak = ratchet_extreme(direction, peak, price)
    line = effective_trigger(direction, float(alert.get('trigger') or 0.0),
                             bool(alert.get('trailing')), peak,
                             float(alert.get('trail_pct') or 2.0),
                             float(alert.get('trail_amount') or 0.0))
    hit = has_price and crossed(direction, price, line)
    room = distance_pct(direction, price, line) if has_price else 0.0
    warn_pct = float(alert.get('warn_pct', 2.0) or 0.0)
    warning = bool(alert.get('warn_on', True)) and warn_pct > 0.0 and has_price and not hit and room <= warn_pct

    latched = bool(alert.get('latched'))
    silenced = bool(alert.get('silenced'))
    snooze_until = int(alert.get('snooze_until_ms', 0) or 0)
    triggered_at = int(alert.get('triggered_at_ms', 0) or 0)
    targeted = alert.get('id') in (ack_ids or [])

    if targeted and op in ('ack', 'silence'):
        silenced, latched, snooze_until, triggered_at = True, False, 0, 0
    if targeted and op == 'snooze':
        snooze_until = now_ms + (snooze_ms or 300000)

    # Возврат через линию снимает silence — следующий пробой снова сработает.
    if has_price and not hit:
        silenced = False
    # Залипание на пробое: держится после отката, пока не придёт ACK.
    if hit and not silenced:
        if not latched:
            triggered_at = now_ms
        latched = True

    snoozed = latched and not silenced and snooze_until > now_ms
    alarm = latched and not silenced and not snoozed
    severity = 'WARNING' if (warning and not (latched and not silenced)) else \
        _severity(latched and not silenced, silenced, has_price, room)
    if alarm:
        state = 'ALARM_TRIGGERED'
    elif snoozed:
        state = 'SNOOZED'
    elif silenced and hit:
        state = 'SILENCED'
    elif latched:
        state = 'ALARM_TRIGGERED'
    elif warning:
        state = 'WARNING'
    else:
        state = 'ARMED'
    tier = 'BREACHED' if (alarm or (latched and not silenced)) else ('WARNING' if warning else 'SAFE')
    return {
        'id': alert.get('id'), 'symbol': alert.get('symbol'), 'trigger': alert.get('trigger'),
        'label': alert.get('label', ''), 'direction': direction,
        'price': price, 'has_price': has_price, 'distance_pct': round(room, 4),
        'severity': severity, 'score': score_of(severity, room), 'crossed': hit,
        'latched': latched, 'silenced': silenced, 'snoozed': snoozed, 'alarm': alarm,
        'state': state, 'tier': tier, 'triggered_at_ms': triggered_at,
        'snooze_until_ms': snooze_until, 'effective_trigger': line, 'peak_price': peak,
        'warning': warning, 'warn_pct': warn_pct, 'trailing': bool(alert.get('trailing')),
    }


def wick_move(samples: list, now_ms: int, window_ms: int = 60000) -> dict | None:
    """Ход цены за окно (по умолчанию минута): диапазон и move %."""
    rows = [s for s in samples or []
            if finite_price(s.get('price')) and now_ms - int(s.get('at', 0)) <= window_ms]
    if len(rows) < 2:
        return None
    first, last = float(rows[0]['price']), float(rows[-1]['price'])
    high = max(float(r['price']) for r in rows)
    low = min(float(r['price']) for r in rows)
    return {'first': first, 'last': last, 'high': high, 'low': low,
            'move_pct': (last - first) / first * 100.0, 'range_pct': (high - low) / first * 100.0}


def funding_against_side(hourly: float | None, side: str) -> bool:
    """Шорт (ABOVE) платит, когда funding < 0; лонг (BELOW) — когда funding > 0."""
    if hourly is None or not side:
        return False
    s = str(side).upper()
    if s in ('LONG', 'BELOW'):
        return hourly > 0
    if s in ('SHORT', 'ABOVE'):
        return hourly < 0
    return False


# ── файлы: линии и состояние ───────────────────────────────────────────────

def load_config(path: str | None = None) -> list:
    """Линии из flat_alarms.json (нет файла/битый — пустой список)."""
    p = path or ALARMS_FILE
    try:
        with open(p, encoding='utf-8') as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return []
    alerts = data.get('alerts') if isinstance(data, dict) else data
    if not isinstance(alerts, list):
        return []
    out = []
    for a in alerts:
        if isinstance(a, dict) and a.get('symbol') and finite_price(a.get('trigger')):
            out.append(a)
    return out


def load_state(path: str | None = None) -> dict:
    """Состояние линий: {id: {latched, silenced, snooze_until_ms, triggered_at_ms, peak_price, last_state}}."""
    p = path or STATE_FILE
    try:
        with open(p, encoding='utf-8') as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def save_state(state: dict, path: str | None = None) -> None:
    """Атомарная запись состояния через file_utils.safe_json_write (правило контура)."""
    p = path or STATE_FILE
    os.makedirs(os.path.dirname(p), exist_ok=True)
    from .file_utils import safe_json_write
    safe_json_write(p, state)


def _price_from_positions(positions: dict | None) -> dict:
    """mark из позиций: последний известный mark по символу."""
    out = {}
    for sym, p in (positions or {}).items():
        if isinstance(p, dict) and finite_price(p.get('mark')):
            out[sym] = float(p['mark'])
    return out


def _ws_price(symbol: str) -> float | None:
    """Цена с WS-кеша (tickers.lastPrice); при недоступности — None."""
    try:
        from .ws_client import get_price
        p = get_price(symbol)
        return float(p) if finite_price(p) else None
    except Exception:
        return None


def _merge_prices(symbols, positions: dict | None) -> dict:
    prices = _price_from_positions(positions)
    for sym in symbols:
        if sym not in prices:
            p = _ws_price(sym)
            if p is not None:
                prices[sym] = p
    return prices


def _fmt_line(a: dict) -> str:
    return f"{a['symbol']} {norm_dir(a.get('direction'))} {float(a.get('trigger')):.6g}"


def _fmt_row(row: dict) -> str:
    sym = row.get('symbol')
    if row['alarm']:
        head = f"{sym} {row['direction']} {row['effective_trigger']:.6g} — ALARM LATCHED"
    elif row['snoozed']:
        head = f"{sym} snoozed — latch still held"
    elif not row['has_price']:
        head = f"{sym} waiting on a live print"
    else:
        head = f"{sym} {row['severity']} · {row['distance_pct']:.2f}% room"
    return f"[{row['state']}/{row['severity']} score {row['score']:>3}] {head} @ {row['price']:.6g}"


# ── интеграция с циклом main_async ─────────────────────────────────────────

def check_flat_alarms(positions: dict | None = None, prices: dict | None = None,
                      now_ms: int | None = None, config_path: str | None = None,
                      state_path: str | None = None) -> list:
    """Пересчитать все линии; вернуть [(kind, message)] только на переходах.

    kind: 'alarm' (латч/пробой — жёсткий алерт) | 'warn' (вход в зону
    предупреждения) | 'feed_lost' (линий > 0, а цены нет ни у одной).
    """
    alerts = load_config(config_path)
    if not alerts:
        return []
    state = load_state(state_path)
    now = int(now_ms if now_ms is not None else time.time() * 1000)

    symbols = [a['symbol'] for a in alerts]
    merged = dict(prices or {})
    for sym, p in _merge_prices(symbols, positions).items():
        merged.setdefault(sym, p)

    out = []
    any_price = anywhere = False
    prev_feed_lost = bool(state.get('_meta', {}).get('feed_lost'))
    for a in alerts:
        aid = str(a.get('id') or a.get('symbol'))
        st = state.get(aid, {})
        merged_alert = dict(a)
        for k in ('latched', 'silenced', 'snooze_until_ms', 'triggered_at_ms', 'peak_price'):
            if st.get(k) is not None:
                merged_alert[k] = st[k]
        row = evaluate_alert(merged_alert, merged, now)
        any_price = any_price or row['has_price']
        anywhere = True
        prev_state = st.get('last_state')

        new_state = {k: row[k] for k in ('latched', 'silenced', 'snooze_until_ms',
                                         'triggered_at_ms', 'peak_price')}
        new_state['last_state'] = row['state']
        state[aid] = new_state

        if not row['has_price']:
            continue
        if row['alarm'] and prev_state != 'ALARM_TRIGGERED':
            out.append(('alarm', f"🚨 FLAT ALARM: {_fmt_row(row)}"))
        elif row['state'] == 'WARNING' and prev_state not in ('WARNING', 'ALARM_TRIGGERED', 'SNOOZED'):
            out.append(('warn', f"⚠️ FLAT WARN: {_fmt_row(row)}"))
        elif row['state'] == 'ARMED' and prev_state in ('WARNING', 'ALARM_TRIGGERED', 'SILENCED', 'SNOOZED'):
            out.append(('warn', f"✅ FLAT CLEAR: {_fmt_row(row)}"))

    feed_lost = anywhere and not any_price
    state['_meta'] = {'feed_lost': feed_lost}
    save_state(state, state_path)
    if feed_lost and not prev_feed_lost:
        out.append(('feed_lost', f"⚠️ FLAT: линии есть ({len(alerts)}), цены нет — WS-кеш пуст"))
    elif prev_feed_lost and not feed_lost and anywhere:
        out.append(('warn', '✅ FLAT: цены снова есть'))
    return out


# ── CLI (python3 -m bybit_ws.flat_alarms ...) ──────────────────────────────

def _now_ms() -> int:
    return int(time.time() * 1000)


def _cmd_arm(args) -> int:
    alerts = load_config(args.config)
    alerts = [a for a in alerts if a.get('id') != args.id and a.get('symbol') != args.symbol.upper()]
    alerts.append({'id': args.id or args.symbol.lower(), 'symbol': args.symbol.upper(),
                   'direction': norm_dir(args.direction), 'trigger': float(args.trigger),
                   'warn_pct': float(args.warn), 'trailing': bool(args.trail),
                   'trail_pct': float(args.trail_pct), 'label': args.label or ''})
    _write_config(alerts, args.config)
    print(f"armed {args.symbol.upper()} {norm_dir(args.direction)} {args.trigger} "
          f"→ {args.config or ALARMS_FILE}")
    return 0


def _write_config(alerts: list, path: str | None = None) -> None:
    p = path or ALARMS_FILE
    os.makedirs(os.path.dirname(p), exist_ok=True)
    from .file_utils import safe_json_write
    safe_json_write(p, {'alerts': alerts})


def _cmd_list(args) -> int:
    alerts = load_config(args.config)
    state = load_state(args.state)
    if not alerts:
        print('no alerts')
        return 0
    for a in alerts:
        st = state.get(str(a.get('id') or a.get('symbol')), {})
        flags = []
        if a.get('trailing'):
            flags.append(f"trail {a.get('trail_pct', 2)}%")
        if st.get('latched'):
            flags.append('LATCHED')
        if st.get('silenced'):
            flags.append('silenced')
        print(f"{a.get('id')}  {a['symbol']:<10} {norm_dir(a.get('direction')):<5} "
              f"{float(a.get('trigger')):<12g}" + ('  ' + ', '.join(flags) if flags else ''))
    return 0


def _cmd_op(op: str):
    def run(args) -> int:
        alerts = load_config(args.config)
        state = load_state(args.state)
        ids = [str(a.get('id') or a.get('symbol')) for a in alerts] if args.id == 'all' else [args.id]
        known = {str(a.get('id') or a.get('symbol')) for a in alerts}
        missing = [i for i in ids if i not in known]
        if missing:
            print(f"unknown id(s): {', '.join(missing)}")
            return 2
        prices = {a['symbol']: _ws_price(a['symbol']) for a in alerts}
        prices = {k: v for k, v in prices.items() if v is not None}
        now = _now_ms()
        span = getattr(args, 'minutes', 5) * 60000
        for a in alerts:
            aid = str(a.get('id') or a.get('symbol'))
            st = state.get(aid, {})
            merged_alert = dict(a)
            for k in ('latched', 'silenced', 'snooze_until_ms', 'triggered_at_ms', 'peak_price'):
                if st.get(k) is not None:
                    merged_alert[k] = st[k]
            row = evaluate_alert(merged_alert, prices, now, op=op, ack_ids=ids, snooze_ms=span)
            state[aid] = {**{k: row[k] for k in ('latched', 'silenced', 'snooze_until_ms',
                                                  'triggered_at_ms', 'peak_price')},
                          'last_state': row['state']}
            if aid in ids:
                print(_fmt_row(row))
        save_state(state, args.state)
        return 0
    return run


def _cmd_demo(args) -> int:
    alert = {'id': 'demo', 'symbol': 'BTC', 'direction': 'BELOW', 'trigger': 100.0,
             'warn_on': True, 'warn_pct': 2.0, 'trailing': False, 'trail_pct': 2.0}
    now = 1_700_000_000_000
    last = None
    for label, price, op in (('safe', 104.0, 'eval'), ('near', 100.4, 'eval'),
                             ('drop', 99.2, 'eval'), ('bounce', 103.5, 'eval'),
                             ('ack', 103.5, 'ack')):
        row = evaluate_alert(alert, {'BTC': price}, now, op, ['demo'] if op == 'ack' else [])
        for k in ('latched', 'silenced', 'snooze_until_ms', 'triggered_at_ms', 'peak_price'):
            alert[k] = row[k]
        last = row
        print(f"tick {label:<7} {_fmt_row(row)}")
    ok = last['state'] == 'ARMED' and last['latched'] is False
    print('DEMO OK  latch held through the bounce and cleared only after ACK' if ok else 'DEMO FAIL')
    return 0 if ok else 1


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description='flat_alarms — латч-алармы по цене (порт flatline)')
    ap.add_argument('--config', default=None, help='flat_alarms.json (default: в DATA_DIR)')
    ap.add_argument('--state', default=None, help='flat_alarms_state.json')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('arm')
    p.add_argument('symbol')
    p.add_argument('direction', choices=('BELOW', 'ABOVE', 'below', 'above'))
    p.add_argument('trigger', type=float)
    p.add_argument('--id', default=None)
    p.add_argument('--warn', type=float, default=2.0)
    p.add_argument('--trail', action='store_true')
    p.add_argument('--trail-pct', type=float, default=2.0)
    p.add_argument('--label', default='')
    p.set_defaults(func=_cmd_arm)

    p = sub.add_parser('list')
    p.set_defaults(func=_cmd_list)

    for op in ('ack', 'silence', 'snooze'):
        p = sub.add_parser(op)
        p.add_argument('id')
        if op == 'snooze':
            p.add_argument('--minutes', type=int, default=5)
        p.set_defaults(func=_cmd_op(op))

    p = sub.add_parser('demo')
    p.set_defaults(func=_cmd_demo)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    raise SystemExit(main())
