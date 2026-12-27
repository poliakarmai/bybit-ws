import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts' / 'alert_health_report.py'

def _load():
    spec = importlib.util.spec_from_file_location('ahr', SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m

def test_classify_ntfy_quota():
    a = _load()
    assert a.classify_line('ntfy: 429 daily quota exceeded') == ('ntfy_quota', 'ntfy_quota')
    assert a.classify_line('Telegram send failed: lock file exists') == ('platform_lock', 'platform_lock')
    assert a.classify_line('Telegram send failed: no platform configured for') == ('unconfigured', 'unconfigured')
    assert a.classify_line('something irrelevant') is None

def test_group_by_incident():
    a = _load()
    lines = ['[2026-12-27 05:00:00] ntfy: 429 daily quota exceeded'] * 5
    r = a.build_report(lines)
    assert r['counts']['ntfy_quota'] == 5