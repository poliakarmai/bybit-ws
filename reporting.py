"""Сводки, трейд-журнал, аудит стратегии."""
import os
from datetime import UTC, datetime, timedelta

from . import DATA_DIR
from .alerts import log_event, send_telegram_alert
from .file_utils import locked_open, safe_json_append
from .manual_positions import is_manual_position
from .snapshot import load_json, save_json

TRADE_LOG = os.path.join(DATA_DIR, 'trades.md')
TRADE_JSONL = os.path.join(DATA_DIR, 'trades.jsonl')
SUMMARY_SENT_FILE = os.path.join(DATA_DIR, 'last_summary.txt')
PROFIT_TRIGGERS_FILE = os.path.join(DATA_DIR, 'profit_triggers.json')
PROFIT_LEVELS = [30, 50, 100]

# ── Сводка портфеля ──

def should_send_summary():
    """Решает, пора ли слать регулярную сводку портфеля, и отдаёт её заголовок.

    Окно отправки — только `09:00–09:05` и `21:00–21:05` UTC: час берётся из
    `datetime.now(UTC)`, минута должна быть `<= 5`. Признак «уже отправлено»
    хранится в файле `SUMMARY_SENT_FILE` строкой формата `%Y-%m-%d-%H`, и если
    там записан текущий час, повторно сводка не уходит.

    Возвращает заголовок вида «Утренняя сводка» / «Вечерняя сводка» либо `None`,
    когда окно не наступило или сводка за этот час уже отправлена. Причуда:
    если файл-маркер не читается (нет файла, ошибка прав), срабатывает `except`
    с `log_event`, и функция считает, что сводки НЕ было — сбой чтения ведёт
    к отправке, а не к пропуску. Отметка о фактической отправке пишется
    вызывающим кодом (строка 95), не здесь.
    """
    now = datetime.now(UTC)
    hour, minute = now.hour, now.minute
    if hour not in (9, 21):
        return None
    if minute > 5:
        return None
    try:
        with open(SUMMARY_SENT_FILE) as f:
            if f.read().strip() == now.strftime('%Y-%m-%d-%H'):
                return None
    except Exception as e:
        log_event(f'⚠️ reporting: {e}')
    return f"{'☀️ Утренняя' if hour == 9 else '🌙 Вечерняя'} сводка"

def _rpc_token():
    try:
        import sqlite3
        con = sqlite3.connect(os.path.join(DATA_DIR, 'state.db'))
        row = con.execute("SELECT value FROM kv_store WHERE key='rpc_auth_token'").fetchone()
        con.close()
        return row[0] if row else ''
    except Exception:
        return ''


def _rpc_get(path):
    try:
        import json
        import urllib.request
        token = _rpc_token()
        req = urllib.request.Request(
            f"http://127.0.0.1:8766{path}",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except Exception:
        return None


def send_summary(label):
    """Собирает и отправляет сводку портфеля, забирая данные у локального RPC.

    Источник цифр — только чтение: `_rpc_get('/balance')` и
    `_rpc_get('/positions')` (строки 76–77) ходят на `http://127.0.0.1:8766`
    с Bearer-токеном из `kv_store` (`_rpc_token`, строка 34); сама БД и биржа
    не трогаются, ордера не ставятся. Возвращает `None` — текст уходит
    в мессенджер/лог, наружу ничего не отдаётся.

    Причуда, важная для диагностики: если `_rpc_get('/balance')` вернул
    пусто/`None`, функция молча выходит по `if not bal: return` — сводки не
    будет, и отличить «RPC лежит» от «сводка не нужна» снаружи нельзя, ошибка
    не логируется. RPC-вызовы сами глотают исключения и отдают `None`, поэтому
    недоступность HTTP тоже превращается в тихий пропуск. `label` только
    подставляется в текст и не влияет на то, что именно запрашивается.
    """
    try:
        bal = _rpc_get('/balance')
        pos = _rpc_get('/positions')
        if not bal:
            return
        balance_out = (
            f"USDT: ${float(bal.get('balance', 0)):,.2f} · "
            f"equity ${float(bal.get('equity', 0)):,.2f}"
        )
        if isinstance(pos, list):
            if not pos:
                pos_out = "открытых позиций нет"
            else:
                parts = []
                for p in pos:
                    side = "SHORT" if p.get('side') == 'Sell' else "LONG"
                    arrow = "🔻" if side == "SHORT" else "🟢"
                    upnl = float(p.get('upnl') or 0)
                    parts.append(
                        f"{arrow} {p.get('symbol')} · {side} · "
                        f"вх {p.get('entry')} → {p.get('mark')} · "
                        f"PnL {upnl:+.2f}$"
                    )
                pos_out = "\n".join(parts)
        else:
            pos_out = str(pos)
    except Exception:
        return
    lines = [f'**{label}**', '', '💰 *Баланс:*', balance_out, '', '📊 *Позиции:*', pos_out]
    msg = '\n'.join(lines)
    if len(msg) > 3500:
        msg = msg[:3500] + '...'
    send_telegram_alert(msg)
    with open(SUMMARY_SENT_FILE, 'w') as f:
        f.write(datetime.now(UTC).strftime('%Y-%m-%d-%H'))

# ── Профит-триггеры ──

def check_profit_triggers(positions):
    """Формирует алерты о достижении уровня прибыли и запоминает сработавшие.

    На вход — словарь позиций `{symbol: {'entry':…, 'mark':…}}`. Для каждой пары
    считается `pnl_pct`, и по каждому уровню из `PROFIT_LEVELS` (30/50/100)
    добавляется строка алерта, если уровень достигнут и ещё не был записан для
    этого символа. В конце состояние сработавших уровней ПЕРЕЗАПИСЫВАЕТСЯ в
    `PROFIT_TRIGGERS_FILE` через `save_json` (строка 144) — то есть функция
    имеет побочный эффект записи даже когда алертов нет.

    Возвращает `list[str]` готовых сообщений (пустой список — ничего не
    сработало). Причуда: позиции с `entry == 0` (заглушки из `_note_entry`)
    пропускаются и в файл не попадают; отрицательный или нулевой `pnl_pct`
    тоже пропускается. Состояние для символов, пропавших из `positions`,
    не чистится — старые отметки уровней остаются в файле навсегда, поэтому
    для символа, вернувшегося позже, тот же уровень второй раз не сработает.
    """
    alerts = []
    triggered = load_json(PROFIT_TRIGGERS_FILE)
    for sym, p in positions.items():
        entry, mark = p.get('entry') or 0, p.get('mark') or 0
        if not entry:
            continue  # заглушка из _note_entry (size=0, entry=0) — не позиция
        pnl_pct = (mark - entry) / entry * 100
        if pnl_pct <= 0:
            continue
        sym_triggers = triggered.get(sym, [])
        for level in PROFIT_LEVELS:
            if pnl_pct >= level and level not in sym_triggers:
                alerts.append(f'🔔 {sym} +{pnl_pct:.0f}%! Mark=${mark:.4f}, Entry=${entry:.4f}')
                sym_triggers.append(level)
        triggered[sym] = sym_triggers
    save_json(PROFIT_TRIGGERS_FILE, triggered)
    return alerts

# ── Трейд-журнал ──

def log_trade(sym, entry, exit_price, pnl, side, reason, alert_ref='', strategy=''):
    """Дописывает закрытую сделку в журнал и не даёт записать её дважды.

    Побочные эффекты: добавляет JSON-строку в файл журнала (запись идёт ниже
    по функции) и держит состояние дедупликации прямо на объекте функции —
    `log_trade._seen` (строки 168–172). Ключ считается как
    `sym|entry|exit_price|pnl` с точностью 4 знака, поэтому повтор того же
    закрытия из `closedPnL` в следующих циклах отбрасывается.

    Возвращает `None` при успешной записи И при отбрасывании дубля — отличить
    одно от другого по возврату нельзя. Причуда: `_seen` живёт в памяти
    процесса, при рестарте множество пусто, так что после перезапуска старые
    сделки, снова попавшие в выдачу `closedPnL`, будут записаны повторно.
    Множество не ограничено по размеру и не чистится. Совпадение только по
    округлённым значениям: две разные сделки с теми же четырьмя полями
    (например, один и тот же символ, вход, выход и PnL) посчитаются дублем
    и вторая потеряется.
    """
    # Дедупликация: та же позиция может приходить несколько циклов в closedPnL
    dedup_key = f"{sym}|{float(entry):.4f}|{float(exit_price):.4f}|{float(pnl):+.4f}"
    if hasattr(log_trade, '_seen') and dedup_key in log_trade._seen:
        return
    if not hasattr(log_trade, '_seen'):
        log_trade._seen = set()
    log_trade._seen.add(dedup_key)

    now = datetime.now(UTC).strftime('%Y-%m-%d %H:%M')
    now_iso = datetime.now(UTC).isoformat()
    ref_str = f' [{alert_ref}]' if alert_ref else ''
    strat_str = f' | {strategy}' if strategy else ''
    line = f'| {now} | {sym} | {side} | ${entry:.4f} | ${exit_price:.4f} | ${pnl:+.2f} | {reason}{ref_str}{strat_str} |'
    if not os.path.exists(TRADE_LOG):
        with locked_open(TRADE_LOG, 'w') as f:
            f.write('# Трейд-журнал\n\n')
            f.write('| Дата | Монета | Сторона | Вход | Выход | PnL | Причина | Стратегия |\n')
            f.write('|------|--------|---------|------|-------|-----|--------|----------|\n')
    with locked_open(TRADE_LOG, 'a') as f:
        f.write(line + '\n')

    # JSONL для машиночитаемого доступа (дашборд, RPC)
    trade_record = {
        'date': now_iso,
        'symbol': sym,
        'side': side,
        'entry': float(entry),
        'exit': float(exit_price),
        'pnl': float(pnl),
        'reason': reason,
        'alert_ref': alert_ref,
        'strategy': strategy,
    }
    safe_json_append(TRADE_JSONL, trade_record)

    emoji = '✅' if pnl > 0 else '❌'
    log_event(f'{emoji} Трейд {sym}: ${pnl:+.2f} ({reason})')

# ── Аудит стратегии + сводка покрытия ──

def check_strategy_compliance(positions, orders):
    """Аудит TP/SL покрытия для всех позиций (LONG и SHORT)."""
    alerts = []
    for sym, p in positions.items():
        if is_manual_position(sym):
            continue
        if p['size'] <= 0:
            continue
        size = p['size']
        sl = p.get('stopLoss', '')
        tp_qty = sum(float(o.get('qty', 0)) for o in orders.values()
                     if o['kind'] == 'TP' and o['symbol'] == sym
                     and o['status'] in ('New', 'PartiallyFilled', 'Untriggered'))
        tp_pct = tp_qty / size * 100 if size > 0 else 0
        side_icon = '🔴 SHORT' if p['side'] == 'Sell' else '🟢 LONG'
        if tp_pct < 90:
            alerts.append(f'⚠️ {sym} ({side_icon}): TP покрытие {tp_pct:.0f}% — проверь ордера')
        if not sl:
            alerts.append(f'🚨 {sym} ({side_icon}): НЕТ стоп-лосса!')
    return alerts

def check_coverage_summary(positions, orders):
    """Полная сводка TP/SL покрытия для всех позиций (LONG + SHORT)."""
    if not positions:
        return None
    lines = ['🛡 **TP/SL покрытие:**', '']
    protected = 0
    total = len(positions)
    for sym, p in positions.items():
        if is_manual_position(sym):
            continue
        if p['size'] <= 0:
            total -= 1
            continue
        size = p['size']
        sl = p.get('stopLoss')
        tp_qty = sum(float(o.get('qty', 0)) for o in orders.values()
                     if o['kind'] == 'TP' and o['symbol'] == sym
                     and o['status'] in ('New', 'PartiallyFilled', 'Untriggered'))
        tp_pct = tp_qty / size * 100 if size > 0 else 0
        side_icon = '🔴' if p['side'] == 'Sell' else '🟢'
        issues = []
        if not sl:
            issues.append('нет SL')
        if tp_pct < 50:
            issues.append(f'TP {tp_pct:.0f}%')
        if not issues:
            protected += 1
        else:
            lines.append(f'  ⚠️ {side_icon} {sym}: {", ".join(issues)}')
    lines.insert(1, f'  {protected}/{total} позиций защищены')
    return '\n'.join(lines) if protected < total else None


def check_daily_pnl_alert():
    """Проверить дневной PnL: алерт если сегодня — худший день за 7 дней."""
    try:
        import json

        from . import METRICS_FILE
        if not os.path.exists(METRICS_FILE):
            return None
        
        with open(METRICS_FILE) as f:
            metrics = json.load(f)
        
        today = datetime.now(UTC).strftime('%Y-%m-%d')
        today_entry = metrics.get(today, {})
        today_pnl = today_entry.get('pnl_total', 0)
        
        if today_pnl >= 0:
            return None  # профитный день — не алертим
        
        # Собрать PnL за последние 7 дней (включая сегодня)
        now = datetime.now(UTC)
        week_pnls = {}
        for i in range(7):
            d = now - timedelta(days=i)
            key = d.strftime('%Y-%m-%d')
            pnl = metrics.get(key, {}).get('pnl_total', 0)
            week_pnls[key] = pnl
        
        # Худший день?
        worst_day = min(week_pnls, key=week_pnls.get)
        week_pnls[worst_day]
        
        if worst_day == today and len(week_pnls) >= 2:
            second_worst = sorted(week_pnls.values())[1]  # второй худший
            gap = abs(today_pnl) - abs(second_worst)
            msg = (f'⚠️ Дневной PnL: ${today_pnl:.2f} — ХУДШИЙ ДЕНЬ ЗА НЕДЕЛЮ\n'
                   f'   Предыдущий худший: ${second_worst:.2f} (Δ ${gap:.2f})')
            return msg
    except Exception as e:
        from .alerts import log_event
        log_event(f'⚠️ daily_pnl_alert error: {e}')
    return None
