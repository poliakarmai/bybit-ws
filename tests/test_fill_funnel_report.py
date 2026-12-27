import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts' / 'fill_funnel_report.py'


def _load_module():
    spec = importlib.util.spec_from_file_location('fill_funnel_report', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_parse_auto_entry_and_ignore_entry_alert_duplicate():
    ff = _load_module()
    line = '[2026-12-27 05:54:04] Авто-вход GRAMUSDT @ $0.6994 score=33 BB=22%'
    dup = '[2026-12-27 05:54:16] ⚠️ ENTRY: 🤖 Авто-вход GRAMUSDT @ $0.6994 — 71.4 шт, плечо 10x'

    evt = ff.parse_event_line(line)
    assert evt['kind'] == 'placed'
    assert evt['symbol'] == 'GRAMUSDT'
    assert evt['price'] == 0.6994
    assert ff.parse_event_line(dup) is None


def test_parse_fill_and_cancel_no_fill():
    ff = _load_module()
    fill = '[2026-12-22 05:10:41] ✅ Вход подтверждён: ONDOUSDT 328.0 шт @ $0.152 (ae_ondousdt_1797913786)'
    cancel = '[2026-12-27 05:38:40] ⚪ Лимитка GRAMUSDT снята без исполнения (CancelByUser) — вход не зачтён'

    evt_fill = ff.parse_event_line(fill)
    evt_cancel = ff.parse_event_line(cancel)
    assert evt_fill['kind'] == 'filled'
    assert evt_fill['symbol'] == 'ONDOUSDT'
    assert evt_fill['qty'] == 328.0
    assert evt_cancel['kind'] == 'cancelled_no_fill'
    assert evt_cancel['symbol'] == 'GRAMUSDT'


def test_auto_cancel_dedupes_by_symbol_and_minute():
    ff = _load_module()
    lines = [
        '[2026-12-27 05:38:39] 🗑️ Авто-снятие: GRAMUSDT лимитка висела 2ч (qty 71.8 @ $0.695), TTL 2ч — отменена',
        '[2026-12-27 05:38:39] ⚠️ INFO: 🗑️ Авто-снятие: GRAMUSDT лимитка висела 2ч (qty 71.8 @ $0.695), TTL 2ч — отменена',
        '[2026-12-27 05:38:39] 🗑️ Авто-снятие: GRAMUSDT лимитка висела 2ч (qty 71.8 @ $0.695), TTL 2ч — отменена',
    ]
    events = [ff.parse_event_line(x) for x in lines]
    events = [e for e in events if e is not None]
    deduped = ff.dedupe_events(events)
    assert len(deduped) == 1
    assert deduped[0]['kind'] == 'expired'
    assert deduped[0]['symbol'] == 'GRAMUSDT'


def test_build_summary_groups_by_symbol_and_hour():
    ff = _load_module()
    events = ff.dedupe_events([
        ff.parse_event_line('[2026-12-27 05:54:04] Авто-вход GRAMUSDT @ $0.6994 score=33 BB=22%'),
        ff.parse_event_line('[2026-12-27 05:38:40] ⚪ Лимитка GRAMUSDT снята без исполнения (CancelByUser) — вход не зачтён'),
        ff.parse_event_line('[2026-12-22 05:10:41] ✅ Вход подтверждён: ONDOUSDT 328.0 шт @ $0.152 (ae_ondousdt_1797913786)'),
    ])
    summary = ff.build_summary(events, live_orders=[
        {'symbol': 'GRAMUSDT', 'qty': '71.4', 'price': '0.6994', 'createdTime': '1798350843000', 'orderLinkId': 'ae_gramusdt_1'},
    ])

    assert summary['totals']['placed'] == 1
    assert summary['totals']['cancelled_no_fill'] == 1
    assert summary['totals']['filled'] == 1
    assert summary['totals']['still_live'] == 1
    assert summary['by_symbol']['GRAMUSDT']['placed'] == 1
    assert summary['by_symbol']['GRAMUSDT']['still_live'] == 1
    assert summary['by_symbol']['ONDOUSDT']['filled'] == 1
    assert summary['by_hour']['2026-12-27 05']['placed'] == 1
