"""Атрибуция входов: бот или человек — по ордеру, а когда истории нет, по сигналам.

Главное правило: наши авто-входы помечены префиксом orderLinkId. Пустой link —
вход из приложения (там наша метка физически не появляется). createType для
различения НЕ годится: Bybit отдаёт CreateByUser и нашим API-ордерам.
"""


import bybit_ws.manual_positions as mp


def test_auto_prefixes_are_auto():
    for link in ('ae_solusdt_1', 'as_xrpusdt_1', 're_dotusdt_9', 'dca_solusdt_2',
                 'bb_arbusdt_1', 'mr_tonusdt_1', 'fe_linkusdt_1', 'pd_jctusdt_123'):
        assert mp.origin_by_link(link) == 'auto', link


def test_empty_and_foreign_links_are_manual():
    assert mp.origin_by_link('') == 'manual'
    assert mp.origin_by_link(None) == 'manual'
    assert mp.origin_by_link('hbc23839586804556bf41') == 'manual'   # api.py default: /enter
    assert mp.origin_by_link('man_btcusdt_1') == 'manual'


def test_empty_link_is_manual_fact(monkeypatch):
    monkeypatch.setattr(mp, 'manual_signals', lambda *a, **k: [])
    manual, why = mp.decide_manual('DOTUSDT', 'Buy', 1_793_000_000, 75, link='')
    assert manual and 'приложени' in why[0]


def test_auto_link_wins_over_signals(monkeypatch):
    monkeypatch.setattr(mp, 'manual_signals', lambda *a, **k: ['нет анализа на входе (entry_diag пуст)'])
    manual, _ = mp.decide_manual('JCTUSDT', 'Sell', 1_793_000_000, 10, link='pd_jctusdt_1')
    assert manual is False


def test_lone_missing_analysis_is_not_enough(monkeypatch):
    """У скальпа diag тоже может не быть — одного признака мало."""
    monkeypatch.setattr(mp, 'manual_signals', lambda *a, **k: ['нет анализа на входе (entry_diag пуст)'])
    manual, _ = mp.decide_manual('BIRBUSDT', 'Sell', 1_793_000_000, 10, link='h123')
    assert manual is False


def test_off_grid_leverage_plus_signal_is_manual(monkeypatch):
    """Твои маркеры: плечо вне {3,10} и нет следов анализа/судьи."""
    monkeypatch.setattr(mp, 'manual_signals', lambda *a, **k: [
        'нет анализа на входе (entry_diag пуст)',
        'плечо 75x вне авто-набора',
    ])
    manual, why = mp.decide_manual('DOTUSDT', 'Sell', 1_793_000_000, 75, link='h123')
    assert manual and len(why) == 2


def test_real_signals_on_auto_leverage(monkeypatch):
    """Сигналы считаются по-настоящему: пустой diag и нет судьи — два признака,
    но плечо 10x авто, значит вердикт «авто»."""
    monkeypatch.setattr(mp, '_entry_diag', lambda sym, side: {})
    monkeypatch.setattr(mp, 'judge_seen', lambda *a, **k: False)
    manual, why = mp.decide_manual('JCTUSDT', 'Sell', 1_793_000_000, 10, link='h123')
    assert manual is False
    assert len(why) == 2


# ── entry_origin: SL в ту же секунду не должен «выигрывать» у лимитки входа ──
# Инцидент 22.12: ONDOUSDT вход лимиткой ae_… (04:29), налита 05:10. SL-ордер
# (Sell Market, stopOrderType=StopLoss, link='') создан ровно в 05:10:12 —
# окно since±2..15 мин от openTime ловило ТОЛЬКО его → manual=1, стратегия
# 'unknown' и закрытие не уходило в self-learn.


def _orders_fixture(entry_link, entry_created, open_ms):
    sl_created = open_ms  # SL ставится в момент открытия позиции
    return [
        {'createdTime': sl_created, 'side': 'Sell', 'orderType': 'Market',
         'stopOrderType': 'StopLoss', 'reduceOnly': True, 'orderLinkId': '',
         'orderStatus': 'Filled'},
        {'createdTime': entry_created, 'side': 'Buy', 'orderType': 'Limit',
         'stopOrderType': '', 'reduceOnly': False,
         'orderLinkId': entry_link, 'orderStatus': 'Filled'},
    ]


def test_sl_order_does_not_hide_entry_limit(monkeypatch):
    open_ms = 1_797_916_212_483
    entry_ms = open_ms - 40 * 60 * 1000   # лимитка висела 40 минут
    orders = _orders_fixture('ae_ondousdt_1797913786', entry_ms, open_ms)
    monkeypatch.setattr('bybit_ws.api.fetch_order_history',
                        lambda sym, start, end_ms=None, limit=50: orders)
    monkeypatch.setattr('bybit_ws.api.fetch_positions', dict)
    monkeypatch.setattr(mp, '_origin_cache', {})
    origin, link = mp.entry_origin('ONDOUSDT', open_ms)
    assert (origin, link) == ('auto', 'ae_ondousdt_1797913786')


def test_manual_entry_still_manual(monkeypatch):
    open_ms = 1_797_916_212_483
    orders = _orders_fixture('', open_ms - 1000, open_ms)  # ордер из приложения
    monkeypatch.setattr('bybit_ws.api.fetch_order_history',
                        lambda sym, start, end_ms=None, limit=50: orders)
    monkeypatch.setattr('bybit_ws.api.fetch_positions', dict)
    monkeypatch.setattr(mp, '_origin_cache', {})
    origin, link = mp.entry_origin('ONDOUSDT', open_ms)
    assert (origin, link) == ('manual', '')


def test_origin_cache_keyed_by_open_time(monkeypatch):
    """Один символ открыт дважды: старый ответ не должен отдаваться новому входу."""
    first, second = 1_797_916_212_483, 1_797_938_480_522
    by_since = {
        first: _orders_fixture('ae_ondousdt_1', first - 60_000, first),
        second: _orders_fixture('', second, second),
    }

    def fake(sym, start, end_ms=None, limit=50):
        return by_since[first] if abs(start - (first - mp._ORIGIN_LOOKBACK_MS)) < 10_000 else by_since[second]

    monkeypatch.setattr('bybit_ws.api.fetch_order_history', fake)
    monkeypatch.setattr('bybit_ws.api.fetch_positions', dict)
    monkeypatch.setattr(mp, '_origin_cache', {})
    assert mp.entry_origin('ONDOUSDT', first)[0] == 'auto'
    assert mp.entry_origin('ONDOUSDT', second)[0] == 'manual'
    assert mp.entry_origin('ONDOUSDT', first)[0] == 'auto'  # кеш первого входа не затёрт


def test_entry_order_older_than_24h_is_still_found(monkeypatch):
    """31.12.2026: позиция держалась 28ч — окно 24ч не находило ордер входа.

    `createdTime` закрытия у Bybit = момент закрытия, поэтому атрибуция искала
    вход на 28ч раньше и промахивалась → `strategy='unknown'`. Окно расширено
    до 36ч (1.5 × TIME_EXIT_MAX_HOURS).
    """
    open_ms = 1_798_688_566_000          # момент закрытия (из closed-pnl)
    entry_ms = open_ms - 28 * 3600 * 1000  # лимитка входа за 28ч до закрытия
    orders = _orders_fixture('ae_ltcusdt_1798584553', entry_ms, open_ms)
    monkeypatch.setattr('bybit_ws.api.fetch_order_history',
                        lambda sym, start, end_ms=None, limit=50: orders)
    monkeypatch.setattr('bybit_ws.api.fetch_positions', dict)
    monkeypatch.setattr(mp, '_origin_cache', {})
    assert mp._ORIGIN_LOOKBACK_MS >= 36 * 3600 * 1000
    origin, link = mp.entry_origin('LTCUSDT', entry_ms)
    assert (origin, link) == ('auto', 'ae_ltcusdt_1798584553')
