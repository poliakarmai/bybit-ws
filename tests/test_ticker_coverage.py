"""Универсум шире топ-50: добор строк тикера через REST.

`bybit tickers` (bybit-fmt) печатает только **топ-50 по обороту**. Универсум
скан-автовхода шире: 20.12.2026 из 46 символов строку получали 17, остальные
29 выпадали ДО скоринга молча — `scan timings (17 симв)` при `scan_universe()`
в 46. Символ без строки не имеет шанса на вход вообще, хотя API отдаёт по нему
всё (AVAX, INJ, APT, ATOM, TRX…).

`_ticker_lines_for` сначала берёт CLI, затем одним bulk-запросом добирает
остальные из `/v5/market/tickers`. Формат добранной строки обязан разбираться
тем же `_parse_ticker_line`, что и CLI-строка.

Запуск:
    cd /home/openclaw/bybit-ws && python3 -m pytest tests/test_ticker_coverage.py -q
"""
import os
import sys

os.environ['BYBIT_LOG_SILENT'] = '1'
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest


@pytest.fixture()
def ae():
    return pytest.importorskip('bybit_ws.auto_entry')


class _Completed:
    """Минимальная заглушка subprocess.CompletedProcess."""

    def __init__(self, stdout='', returncode=0):
        self.stdout = stdout
        self.returncode = returncode


def _api_row(sym, price=1.0, turnover=12_000_000.0):
    return {'symbol': sym, 'lastPrice': str(price),
            'volume24h': '1000', 'turnover24h': str(turnover)}


@pytest.fixture()
def fake_env(ae, monkeypatch):
    """CLI отдаёт только два символа, API — все; считаем вызовы."""
    calls = {'cli': 0, 'rest': 0}

    def fake_run(cmd, timeout=15):
        calls['cli'] += 1
        return _Completed(
            '  # Symbol       Price          24h Vol      Turnover\n'
            '------------------------------------------------------------\n'
            '  1 BTCUSDT      $46031.300000     78,097 $3,628,653,078\n'
            '  2 ETHUSDT      $1507.950000  1,025,288 $1,579,479,890\n'
        )

    def fake_bybit(method, path, body=None, **kw):
        calls['rest'] += 1
        return {'retCode': 0, 'result': {'list': [
            _api_row('BTCUSDT', 46031.3, 3_628_653_078.0),
            _api_row('ETHUSDT', 1507.95, 1_579_479_890.0),
            _api_row('AVAXUSDT', 5.908, 12_186_534.0),
            _api_row('INJUSDT', 4.914, 10_213_279.0),
            _api_row('ATOMUSDT', 0.93, 3_353_031.0),
        ]}}

    import bybit_ws.api as api_mod
    monkeypatch.setattr(ae, 'safe_run', fake_run)
    monkeypatch.setattr(api_mod, 'bybit', fake_bybit)
    return calls


# ── покрытие универсума ──────────────────────────────────────────────────
def test_all_symbols_get_a_line_via_rest(ae, fake_env):
    """Главная регрессия: 5 символов в универсуме → 5 строк, не 2."""
    uni = ['BTCUSDT', 'ETHUSDT', 'AVAXUSDT', 'INJUSDT', 'ATOMUSDT']
    lines = ae._ticker_lines_for(uni)
    assert len(lines) == 5, f'покрыто {len(lines)} из 5: {sorted(lines)}'
    assert set(lines) == set(uni)


def test_cli_symbols_not_refetched_from_api_result(ae, fake_env):
    """CLI-строки сохраняются как есть (приоритет CLI над REST)."""
    lines = ae._ticker_lines_for(['BTCUSDT', 'AVAXUSDT'])
    assert '$46031.300000' in lines['BTCUSDT']
    assert 'AVAXUSDT' in lines['AVAXUSDT']


def test_rest_filled_line_parses_like_cli(ae, fake_env):
    """Добранная строка обязана разбираться тем же парсером."""
    lines = ae._ticker_lines_for(['AVAXUSDT'])
    parsed = ae._parse_ticker_line(lines['AVAXUSDT'])
    assert parsed['symbol'] == 'AVAXUSDT'
    assert parsed['last'] == pytest.approx(5.908)
    assert parsed['turnover24h'] == pytest.approx(12_186_534.0)


def test_no_rest_call_when_cli_covers_all(ae, monkeypatch):
    """Все символы уже есть в CLI → лишнего запроса нет."""
    calls = {'rest': 0}
    monkeypatch.setattr(ae, 'safe_run', lambda cmd, timeout=15: _Completed(
        '  1 BTCUSDT      $46031.300000     78,097 $3,628,653,078\n'))

    import bybit_ws.api as api_mod

    def boom(*a, **kw):
        calls['rest'] += 1
        raise AssertionError('REST не должен вызываться')

    monkeypatch.setattr(api_mod, 'bybit', boom)
    lines = ae._ticker_lines_for(['BTCUSDT'])
    assert set(lines) == {'BTCUSDT'}
    assert calls['rest'] == 0


def test_symbol_absent_everywhere_is_omitted(ae, fake_env):
    """Символа нет ни в CLI, ни в API → строки нет (и это не исключение)."""
    lines = ae._ticker_lines_for(['BTCUSDT', 'GHOSTUSDT'])
    assert 'GHOSTUSDT' not in lines
    assert 'BTCUSDT' in lines


def test_rest_failure_keeps_cli_lines(ae, monkeypatch):
    """REST упал — CLI-строки не теряются, скан не обрывается."""
    monkeypatch.setattr(ae, 'safe_run', lambda cmd, timeout=15: _Completed(
        '  1 BTCUSDT      $46031.300000     78,097 $3,628,653,078\n'))

    import bybit_ws.api as api_mod
    monkeypatch.setattr(api_mod, 'bybit',
                        lambda *a, **kw: {'retCode': 10001, 'retMsg': 'boom'})
    lines = ae._ticker_lines_for(['BTCUSDT', 'AVAXUSDT'])
    assert 'BTCUSDT' in lines
    assert 'AVAXUSDT' not in lines


def test_rest_exception_keeps_cli_lines(ae, monkeypatch):
    """Исключение в REST не роняет скан."""
    monkeypatch.setattr(ae, 'safe_run', lambda cmd, timeout=15: _Completed(
        '  1 BTCUSDT      $46031.300000     78,097 $3,628,653,078\n'))

    import bybit_ws.api as api_mod

    def boom(*a, **kw):
        raise RuntimeError('сеть легла')

    monkeypatch.setattr(api_mod, 'bybit', boom)
    lines = ae._ticker_lines_for(['BTCUSDT', 'AVAXUSDT'])
    assert 'BTCUSDT' in lines


def test_cli_failure_still_fills_via_rest(ae, monkeypatch):
    """CLI упал целиком → всё покрытие берётся из REST."""
    monkeypatch.setattr(ae, 'safe_run',
                        lambda cmd, timeout=15: _Completed('', returncode=1))

    import bybit_ws.api as api_mod
    monkeypatch.setattr(api_mod, 'bybit', lambda *a, **kw: {
        'retCode': 0, 'result': {'list': [_api_row('AVAXUSDT', 5.908)]}})
    lines = ae._ticker_lines_for(['AVAXUSDT'])
    assert 'AVAXUSDT' in lines