"""Журнал калибровки прогнозов: JSONL-append + резолв исходов + Brier.

Контракты:
  * record_call идемпотентен по call_id (повтор не дублирует строку);
  * resolve_calls смотрит только бары ПОСЛЕ даты вызова, стоп-раньше-цели = loss,
    оба в одном баре = loss (консервативно), ни одного за horizon = expired;
  * Brier считается только по win/loss;
  * при N<20 отчёт помечен «калибровка недостоверна».

Запуск:
    cd /home/openclaw/bybit-ws && python3 -m pytest tests/test_calibration.py -q
"""
import json
import os
import sys

os.environ['BYBIT_LOG_SILENT'] = '1'
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root: пакет bybit_ws

import pytest


@pytest.fixture()
def cal(tmp_path, monkeypatch):
    """Модуль калибровки с DATA_DIR, перенаправленным в tmp_path."""
    import bybit_ws.constants as C
    monkeypatch.setattr(C, 'DATA_DIR', str(tmp_path), raising=False)
    import bybit_ws.journal.calibration as m
    monkeypatch.setattr(m, 'DATA_DIR', str(tmp_path), raising=False)
    return m


@pytest.fixture()
def journal_path(tmp_path):
    return tmp_path / 'journal' / 'calls.jsonl'


def _call(**over):
    c = {
        'call_id': 'abc123',
        'ts': '2026-11-01T00:00:00',
        'symbol': 'ARBUSDT',
        'side': 'long',
        'entry': 0.745,
        'stop': 0.66,
        'target': 0.90,
        'p_win': 0.55,
        'gate_verdict': 'GO',
        'qty': 12.0,
    }
    c.update(over)
    return c


def _bars(*rows):
    """rows: (iso_date, open, high, low, close)."""
    return list(rows)


# ── 1. append ────────────────────────────────────────────────────────────
def test_record_call_appends_jsonl(cal, journal_path):
    cal.record_call(_call())
    lines = journal_path.read_text().strip().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    for k in ('call_id', 'ts', 'symbol', 'side', 'entry', 'stop', 'target',
              'p_win', 'gate_verdict', 'qty'):
        assert k in row, f'нет поля {k}'
    assert row['p_win'] == pytest.approx(0.55)


def test_record_call_is_idempotent_by_call_id(cal, journal_path):
    cal.record_call(_call())
    cal.record_call(_call())
    cal.record_call(_call(gate_verdict='GO SMALLER'))
    lines = journal_path.read_text().strip().splitlines()
    assert len(lines) == 1, 'повторный call_id не должен дублировать строку'


def test_record_call_returns_path(cal):
    path = cal.record_call(_call())
    assert os.path.basename(path) == 'calls.jsonl'
    assert os.path.exists(path)


# ── 2. резолв ────────────────────────────────────────────────────────────
def test_resolve_win(cal):
    cal.record_call(_call(ts='2026-11-01T00:00:00'))
    bars_fn = lambda sym: _bars(  # noqa: E731
        ('2026-10-31T00:00:00', 0.75, 0.76, 0.74, 0.745),   # ДО вызова — игнор
        ('2026-11-02T00:00:00', 0.75, 0.92, 0.74, 0.90),    # цель 0.90 задета
    )
    out = cal.resolve_calls(bars_fn)
    assert out['resolved'] == 1
    calls = cal._load_calls(cal._journal_path())
    assert [c['outcome'] for c in calls] == ['win']
    assert calls[0]['resolved_on'] == '2026-11-02T00:00:00'


def test_resolve_loss_stop_before_target(cal):
    cal.record_call(_call(ts='2026-11-01T00:00:00'))
    bars_fn = lambda sym: _bars(  # noqa: E731
        ('2026-11-02T00:00:00', 0.75, 0.76, 0.65, 0.70),   # лой 0.65 < стоп 0.66
        ('2026-11-03T00:00:00', 0.70, 0.95, 0.70, 0.92),
    )
    cal.resolve_calls(bars_fn)
    calls = cal._load_calls(cal._journal_path())
    assert calls[0]['outcome'] == 'loss'
    assert calls[0]['resolved_on'] == '2026-11-02T00:00:00'


def test_resolve_both_in_same_bar_is_loss(cal):
    """Стоп и цель в одном баре — неизвестен порядок, считаем loss (консервативно)."""
    cal.record_call(_call(ts='2026-11-01T00:00:00'))
    bars_fn = lambda sym: _bars(  # noqa: E731
        ('2026-11-02T00:00:00', 0.75, 0.95, 0.60, 0.80),
    )
    cal.resolve_calls(bars_fn)
    calls = cal._load_calls(cal._journal_path())
    assert calls[0]['outcome'] == 'loss'


def test_resolve_expired_after_horizon(cal):
    cal.record_call(_call(ts='2026-11-01T00:00:00'))
    # ни стопа, ни цели; горизонт 3 дня → третий бар закрывает окно
    bars_fn = lambda sym: _bars(  # noqa: E731
        ('2026-11-02T00:00:00', 0.75, 0.76, 0.74, 0.755),
        ('2026-11-03T00:00:00', 0.75, 0.77, 0.74, 0.76),
        ('2026-11-04T00:00:00', 0.76, 0.78, 0.75, 0.77),   # +3 дня → expired
        ('2026-11-05T00:00:00', 0.77, 0.95, 0.77, 0.94),   # вне горизонта
    )
    cal.resolve_calls(bars_fn, horizon_days=3)
    calls = cal._load_calls(cal._journal_path())
    assert calls[0]['outcome'] == 'expired'
    assert calls[0]['exit_price'] == pytest.approx(0.77)


def test_resolve_is_idempotent(cal):
    cal.record_call(_call(ts='2026-11-01T00:00:00'))
    calls = [0]
    def bars_fn(sym):
        calls[0] += 1
        return _bars(('2026-11-02T00:00:00', 0.75, 0.92, 0.74, 0.90))
    cal.resolve_calls(bars_fn)
    first = cal._journal_path().read_text()
    cal.resolve_calls(bars_fn)
    assert cal._journal_path().read_text() == first, 'повторный резолв дописал строку'
    assert [c['outcome'] for c in cal._load_calls(cal._journal_path())] == ['win']


def test_resolve_short_symmetric(cal):
    cal.record_call(_call(side='short', entry=0.745, stop=0.86, target=0.62,
                          ts='2026-11-01T00:00:00'))
    bars_fn = lambda sym: _bars(  # noqa: E731
        ('2026-11-02T00:00:00', 0.75, 0.76, 0.60, 0.63),
    )
    cal.resolve_calls(bars_fn)
    calls = cal._load_calls(cal._journal_path())
    assert calls[0]['outcome'] == 'win'


# ── 3. Brier ─────────────────────────────────────────────────────────────
def test_brier_matches_manual_calculation(cal):
    """4 синтетических вызова, руками:

        (p=0.9, win)  → (0.9-1)^2 = 0.01
        (p=0.8, loss) → (0.8-0)^2 = 0.64
        (p=0.6, win)  → (0.6-1)^2 = 0.16
        (p=0.2, loss) → (0.2-0)^2 = 0.04
        сумма = 0.85, n = 4 → brier = 0.2125
    """
    spec = [
        ('c1', 0.9, 'win'),
        ('c2', 0.8, 'loss'),
        ('c3', 0.6, 'win'),
        ('c4', 0.2, 'loss'),
    ]
    calls = [{'call_id': cid, 'p_win': p, 'outcome': o, 'resolved_on': f'2026-11-0{i+2}T00:00:00',
              'side': 'long', 'symbol': 'ARBUSDT', 'ts': '2026-11-01T00:00:00'}
             for i, (cid, p, o) in enumerate(spec)]
    rep = cal.report(calls)
    assert rep['n_for_confidence'] == 4
    assert rep['brier'] == pytest.approx(0.2125, abs=1e-9)
    assert rep['hit_rate'] == pytest.approx(0.5)


def test_brier_excludes_expired_and_open(cal):
    calls = [
        {'call_id': 'a', 'p_win': 1.0, 'outcome': 'win', 'resolved_on': '2026-11-02T00:00:00'},
        {'call_id': 'b', 'p_win': 0.0, 'outcome': 'expired', 'resolved_on': '2026-11-03T00:00:00'},
        {'call_id': 'c', 'p_win': 0.0, 'outcome': None},
    ]
    rep = cal.report(calls)
    assert rep['brier'] == pytest.approx(0.0)
    assert rep['n_for_confidence'] == 1
    assert rep['expired'] == 1
    assert rep['open'] == 1


# ── 4. отчёт ─────────────────────────────────────────────────────────────
def test_report_counts_and_streak(cal):
    calls = [
        {'call_id': 'a', 'p_win': 0.5, 'outcome': 'win', 'resolved_on': '2026-11-02T00:00:00'},
        {'call_id': 'b', 'p_win': 0.5, 'outcome': 'loss', 'resolved_on': '2026-11-03T00:00:00'},
        {'call_id': 'c', 'p_win': 0.5, 'outcome': 'loss', 'resolved_on': '2026-11-04T00:00:00'},
        {'call_id': 'd', 'p_win': 0.5, 'outcome': 'loss', 'resolved_on': '2026-11-05T00:00:00'},
        {'call_id': 'e', 'p_win': 0.5, 'outcome': None},
    ]
    rep = cal.report(calls)
    assert rep['resolved'] == 4
    assert rep['open'] == 1
    assert rep['loss_streak'] == 3
    assert rep['hit_rate'] == pytest.approx(0.25)


def test_report_warns_under_20(cal):
    calls = [{'call_id': f'c{i}', 'p_win': 0.5, 'outcome': 'win',
              'resolved_on': f'2026-11-{i+2:02d}T00:00:00'} for i in range(5)]
    rep = cal.report(calls)
    assert rep['n_for_confidence'] == 5
    assert 'недостоверна' in json.dumps(rep, ensure_ascii=False)
    assert 'N<20' in json.dumps(rep, ensure_ascii=False)


def test_report_quiet_at_20(cal):
    calls = [{'call_id': f'c{i}', 'p_win': 0.5, 'outcome': 'win',
              'resolved_on': f'2026-11-{i+2:02d}T00:00:00'} for i in range(20)]
    rep = cal.report(calls)
    assert rep['n_for_confidence'] == 20
    assert 'недостоверна' not in json.dumps(rep, ensure_ascii=False)


def test_report_empty_is_stable(cal):
    rep = cal.report([])
    assert rep['resolved'] == 0
    assert rep['hit_rate'] is None
    assert rep['brier'] is None


# ── 5. CLI ───────────────────────────────────────────────────────────────
def test_cli_report_runs(cal, tmp_path, monkeypatch):
    import subprocess
    cal.record_call(_call())
    env = dict(os.environ)
    env.pop('PYTHONPATH', None)
    env['HOME'] = str(tmp_path.parent / 'clihome')
    os.makedirs(os.path.join(env['HOME'], '.local', 'share'), exist_ok=True)
    r = subprocess.run(
        [sys.executable, '-m', 'bybit_ws.journal.calibration', 'report'],
        capture_output=True, text=True,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        env=env, timeout=60,
    )
    assert r.returncode == 0, r.stderr
    assert 'n_for_confidence' in json.loads(r.stdout)


def test_cli_resolve_without_api_helper_errors_clearly(cal, tmp_path):
    """CLI resolve без api.fetch_kline — понятная ошибка, не трейсбек."""
    import subprocess
    env = dict(os.environ)
    env.pop('PYTHONPATH', None)
    env['HOME'] = str(tmp_path.parent / 'clihome2')
    os.makedirs(os.path.join(env['HOME'], '.local', 'share'), exist_ok=True)
    r = subprocess.run(
        [sys.executable, '-m', 'bybit_ws.journal.calibration', 'resolve'],
        capture_output=True, text=True,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        env=env, timeout=60,
    )
    assert r.returncode != 0
    combined = (r.stdout + r.stderr)
    assert 'fetch_kline' in combined
    assert 'Traceback' not in combined
