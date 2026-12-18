"""CONFLUENCE — дайджест вместо поштучной отправки.

Регрессия: конфлюенс 3/3 (D+W+M) сыпался на весь топ-лист, а кулдаун
`CATEGORY_COOLDOWN['CONFLUENCE'] = 1800` работает ПО СИМВОЛУ → до 70
сообщений в час (18.12.2026: 1854 строки CONFLUENCE за 17.12).
Теперь события копятся в файл и уходят одним сообщением раз в интервал.

Контракт:
- `add_alert('CONFLUENCE', msg)` НЕ зовёт send_push/send_telegram_alert.
- событие попадает в буфер `CONFLUENCE_DIGEST_FILE`;
- `flush_confluence_digest()` до истечения интервала → None, буфер цел;
- после интервала/force → одно сообщение, агрегированное по символу, буфер пуст;
- пустой буфер → None (без пустых сообщений);
- STOP/TP/ENTRY по-прежнему отправляются сразу (дайджест их не касается).

Пути изолированы через tmp_path: боевой DATA_DIR не трогаем.
"""
import json

import pytest

from bybit_ws import alerts


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Подменить файлы алертов/буфера на tmp_path и заглушить транспорт."""
    pending = tmp_path / 'confluence_pending.json'
    alerts_log = tmp_path / 'alerts.log'
    monkeypatch.setattr(alerts, 'CONFLUENCE_DIGEST_FILE', str(pending))
    monkeypatch.setattr(alerts, 'ALERTS_LOG', str(alerts_log))
    monkeypatch.setattr(alerts, 'CONFLUENCE_DIGEST_INTERVAL', 3600)

    sent = []

    class FakePush:
        def send_push(self, msg, level='INFO', **kw):
            sent.append(('push', level, msg))
            return True

    class FakeTg:
        def send_telegram_alert(self, msg, level='INFO', **kw):
            sent.append(('tg', level, msg))

    monkeypatch.setattr(alerts, 'ALERTS', [])
    monkeypatch.setitem(__import__('sys').modules, 'bybit_ws.push_notifier', FakePush())
    monkeypatch.setattr(alerts, 'send_telegram_alert', FakeTg().send_telegram_alert)
    # log_event пишет в боевой events.log — глушим, тест не должен туда гадить
    monkeypatch.setattr(alerts, 'log_event', lambda *a, **k: None)
    return type('Ctx', (), {'pending': pending, 'sent': sent, 'tmp': tmp_path})()


def _read_pending(path):
    with open(path) as f:
        return json.load(f)


def test_confluence_not_sent_immediately(isolated):
    """Главный негативный контроль: без фикса здесь было бы 3 сообщения."""
    for sym, score in (('SOLUSDT', 27), ('ETHUSDT', 29), ('BTCUSDT', 26)):
        alerts.add_alert('CONFLUENCE', f'🔥 STRONG CONFLUENCE: {sym} LONG D+W+M (score={score}/55)')

    assert isolated.sent == [], f'CONFLUENCE ушёл сразу: {isolated.sent}'
    state = _read_pending(isolated.pending)
    assert len(state['pending']) == 3


def test_flush_respects_interval(isolated):
    """До истечения интервала дайджест не уходит и буфер не чистится."""
    alerts.add_alert('CONFLUENCE', '🔥 STRONG CONFLUENCE: SOLUSDT LONG D+W+M (score=27/55)')
    state = _read_pending(isolated.pending)
    state['last_sent'] = __import__('time').time() - 60  # час ещё не прошёл
    with open(isolated.pending, 'w') as f:
        json.dump(state, f)

    assert alerts.flush_confluence_digest() is None
    assert isolated.sent == []
    assert len(_read_pending(isolated.pending)['pending']) == 1


def test_flush_after_interval_aggregates(isolated):
    """После интервала — ОДНО сообщение, агрегированное по символу."""
    for _ in range(3):
        alerts.add_alert('CONFLUENCE', '🔥 STRONG CONFLUENCE: SOLUSDT LONG D+W+M (score=25/55)')
    alerts.add_alert('CONFLUENCE', '🔥 STRONG CONFLUENCE: SOLUSDT LONG D+W+M (score=27/55)')
    alerts.add_alert('CONFLUENCE', '🔥 STRONG CONFLUENCE: ETHUSDT LONG D+W+M (score=29/55)')

    text = alerts.flush_confluence_digest(force=True)

    assert text is not None
    assert len(isolated.sent) == 1, f'ожидалось одно сообщение, ушло {len(isolated.sent)}'
    body = isolated.sent[0][2]
    assert 'SOLUSDT' in body and 'ETHUSDT' in body
    assert 'SOLUSDT LONG · 27/55 ×4' in body, body       # лучший score + счётчик
    assert 'ETHUSDT LONG · 29/55' in body, body          # без ×1 при одном событии
    assert _read_pending(isolated.pending)['pending'] == []


def test_empty_buffer_sends_nothing(isolated):
    """Пустой буфер → ни одного сообщения (нет пустых дайджестов)."""
    assert alerts.flush_confluence_digest(force=True) is None
    assert isolated.sent == []


def test_stop_still_sent_immediately(isolated):
    """Дайджест не должен заглушить STOP/TP/ENTRY."""
    alerts.add_alert('STOP', '🛑 SOLUSDT stop hit')
    assert len(isolated.sent) == 1 and isolated.sent[0][1] == 'STOP'
    assert not isolated.pending.exists(), 'STOP не должен попадать в буфер CONFLUENCE'


def test_extract_symbol_boundary_not_loosened():
    """`_extract_symbol` кормит кулдаун STOP/TP — нижнюю границу не ослаблять.

    Ослабление до {2,12} включило бы подавление повторного стоп-алерта
    по BTC/ETH/SOL на 10 минут. Дайджест использует отдельный `_extract_symbol_any`.
    """
    assert alerts._extract_symbol('BTCUSDT stop hit') is None, (
        'кулдаун STOP теперь ловит BTCUSDT — повторный стоп потеряется'
    )
    assert alerts._extract_symbol('SOLUSDT stop hit') is None
    assert alerts._extract_symbol('NEARUSDT peak') == 'NEARUSDT'
    # для дайджеста — наоборот, короткие базы нужны
    assert alerts._extract_symbol_any('BTCUSDT LONG') == 'BTCUSDT'
    assert alerts._extract_symbol_any('SOLUSDT LONG') == 'SOLUSDT'