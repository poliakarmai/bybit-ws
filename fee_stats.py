"""Замер входов: fill rate, maker-доля, комиссии (этап 4 аудита — post-only).

Считает по бирже, а не по БД:
  /v5/order/history    → заявки (статус, TIF, исполненный объём, комиссия)
  /v5/execution/list   → исполнения (isMaker) — открывающие = closedSize == 0

Ключевая метрика: доля maker-исполнений среди ОТКРЫВАЮЩИХ и fill rate лимитных
входов. Ручные сделки (Алексея) попадают в общие числа: их Market-входы не
отличимы от Market-входов других стратегий, поэтому maker-доля по всем входам
считается вместе, а лимитные входы (авто-ветка) — отдельно.

Запуск:
    cd /home/openclaw && set -a && . ~/.config/bybit-ws/env && set +a
    python3 -m bybit_ws.fee_stats --days 30
"""
import argparse
import time

from .api import bybit

WINDOW_MS = 6 * 86400 * 1000  # лимит биржи: 7 дней на окно (order/history и execution/list)


def _paged(path, days, limit=50, extra=''):
    """Все записи эндпоинта за period; окна по 6 дней + nextPageCursor."""
    now = int(time.time() * 1000)
    rows, end = [], now
    floor = now - days * 86400 * 1000
    while end > floor:
        start = max(end - WINDOW_MS, floor)
        cursor = ''
        while True:
            q = f'{path}?category=linear&startTime={start}&endTime={end}&limit={limit}{extra}'
            if cursor:
                q += f'&cursor={cursor}'
            j = bybit('GET', q)
            if not j or j.get('retCode') != 0:
                raise RuntimeError(f'{path}: {j and j.get("retMsg")}')
            lst = j['result'].get('list') or []
            rows += lst
            cursor = j['result'].get('nextPageCursor') or ''
            if not cursor or not lst:
                break
        end = start
    return rows


def is_entry_order(o):
    """Заявка на ОТКРЫТИЕ (не reduceOnly, не SL/TP-условная)."""
    return (o.get('orderType') in ('Limit', 'Market')
            and str(o.get('reduceOnly')).lower() != 'true'
            and not o.get('stopOrderType'))


def summarize(orders, executions):
    """Сводка: fill rate лимитных входов + maker-доля открывающих исполнений."""
    entries = [o for o in orders if is_entry_order(o)]
    limit_entries = [o for o in entries if o.get('orderType') == 'Limit']
    filled = [o for o in limit_entries if o.get('orderStatus') == 'Filled']
    cancelled = [o for o in limit_entries
                 if o.get('orderStatus') in ('Cancelled', 'PartiallyFilledCancelled')]

    opens = [e for e in executions if float(e.get('closedSize') or 0) == 0]
    maker = [e for e in opens if str(e.get('isMaker')).lower() == 'true']

    def fee(rows):
        """Суммирует комиссию по списку исполнений или заявок.

        Для каждой строки берётся `cumExecFee`, а если его нет или он
        нулевой/пустой — `execFee` (выражение `r.get('cumExecFee') or
        r.get('execFee') or 0`). Это важно: `0` и `'0'` считаются отсутствием
        значения, поэтому нулевая накопленная комиссия подменяется полевой.
        Отсутствие обоих полей даёт `0`, а не ошибку.

        Возвращает `float` — сумму как есть, без округления. Ожидается список
        словарей; строковое значение вместо числа упадёт на `float(...)`.
        """
        return sum(float(r.get('cumExecFee') or r.get('execFee') or 0) for r in rows)

    return {
        'orders': len(orders),
        'entry_orders': len(entries),
        'limit_entries': len(limit_entries),
        'limit_filled': len(filled),
        'limit_cancelled': len(cancelled),
        'fill_rate': (100.0 * len(filled) / len(limit_entries)) if limit_entries else 0.0,
        'tif': sorted({o.get('timeInForce') for o in limit_entries}),
        'limit_entry_fee': fee(limit_entries),
        'executions': len(executions),
        'opening_executions': len(opens),
        'maker_executions': len(maker),
        'maker_share': (100.0 * len(maker) / len(opens)) if opens else 0.0,
        'opening_fee': fee(opens),
        'avg_open_fee': (fee(opens) / len(opens)) if opens else 0.0,
    }


def account_totals(days=30):
    """Итоги счёта по transaction-log: gross/net PnL и комиссии за период.

    Комиссии = Σchange − ΣcashFlow: `change` — нетто (минус комиссия открытия и
    закрытия), `cashFlow` — gross. Открывающая комиссия в закрывающем PnL не видна,
    поэтому «комиссии» по одной ноге (как в run()) занижают счёт в разы.
    """
    tr = _paged('/v5/account/transaction-log', days, extra='&type=TRADE')
    st = _paged('/v5/account/transaction-log', days, extra='&type=SETTLEMENT')
    total = lambda rows, k: sum(float(r.get(k) or 0) for r in rows)
    return {
        'records': len(tr),
        'gross': total(tr, 'cashFlow'),
        'net': total(tr, 'change'),
        'fees': total(tr, 'cashFlow') - total(tr, 'change'),  # cost > 0
        'funding': total(st, 'change'),
    }


def run(days=30):
    """Печатает статистику входов за период и возвращает те же цифры словарём.

    Сеть только на чтение: `_paged('/v5/order/history', days)` и
    `_paged('/v5/execution/list', days, limit=100)` (строка 107) тянут историю
    заявок и исполнений страницами; ордера не ставятся, `state.db` и файлы
    не пишутся — единственный побочный эффект это `print` в stdout.

    Возвращает dict из `summarize(...)` с ключами `orders`, `entry_orders`,
    `limit_entries`, `limit_filled`, `limit_cancelled`, `fill_rate`, `tif`,
    `limit_entry_fee`, `executions`, `opening_executions`, `maker_executions`,
    `maker_share`, `opening_fee`, `avg_open_fee`. Причуда: при отсутствии
    лимитных входов или открывающих исполнений деления защищены и дают `0.0`,
    то есть `fill_rate = 0.0` означает и «ни одного лимита», и «лимиты не
    исполнились» — различить по возврату нельзя.
    """
    s = summarize(_paged('/v5/order/history', days), _paged('/v5/execution/list', days, limit=100))
    print(f'=== входы за {days} дн.')
    print(f"заявок {s['orders']}, из них на открытие {s['entry_orders']} "
          f"(лимитных {s['limit_entries']}, TIF {s['tif']})")
    print(f"лимитные входы: filled {s['limit_filled']}, cancelled {s['limit_cancelled']} "
          f"→ fill rate {s['fill_rate']:.1f}%, комиссия ${s['limit_entry_fee']:.2f}")
    print(f"исполнений {s['executions']}, открывающих {s['opening_executions']}, "
          f"maker {s['maker_executions']} → {s['maker_share']:.1f}%")
    print(f"комиссия открытий ${s['opening_fee']:.2f}, средняя ${s['avg_open_fee']:.4f}")
    return s


def run_total(days=30):
    """Печатает денежные итоги счёта за период из `transaction-log`.

    Только чтение: `account_totals(days)` ходит в transaction-log биржи
    (это `GET /v5/account/transaction-log`), ордера не трогаются, БД
    и файлы не пишутся. Вывод — три строки в stdout.

    Возвращает тот же dict, что и `account_totals`: `records`, `gross`
    (`Σ cashFlow`, грязный PnL без комиссий), `net` (`Σ change`, уже минус
    комиссии открытия и закрытия), `fees` (разница `cashFlow − change`,
    положительная как стоимость) и `funding` (`Σ change` записей
    SETTLEMENT). Три потока нельзя складывать вслепую: `net` уже включает
    комиссии, поэтому «PnL аккаунта» = `net` + `funding`, а не `gross − fees +
    funding` повторно.
    """
    t = account_totals(days)
    print(f'=== счёт за {days} дн. (transaction-log, {t["records"]} записей TRADE)')
    print(f"gross (cashFlow) ${t['gross']:+.2f}  net (change) ${t['net']:+.2f}")
    print(f"комиссии (открытие+закрытие) ${t['fees']:.2f}  фандинг ${t['funding']:+.2f}")
    return t


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--days', type=int, default=30)
    ap.add_argument('--total', action='store_true',
                    help='итоги счёта из transaction-log (комиссии по всем ногам)')
    args = ap.parse_args()
    run_total(args.days) if args.total else run(args.days)
