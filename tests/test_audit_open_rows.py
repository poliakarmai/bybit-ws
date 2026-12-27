import importlib.util
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts' / 'audit_open_rows.py'


def _load_module():
    spec = importlib.util.spec_from_file_location('audit_open_rows', SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_classify_orphan_row():
    a = _load_module()
    row = {'symbol': 'ONDOUSDT', 'entry_at': 1_791_000_000, 'side': 'Buy',
           'strategy': 'bollinger_grid', 'id': 42}
    assert a.classify_orphan(row)['kind'] == 'orphan'


def test_classify_already_closed():
    a = _load_module()
    row = {'symbol': 'ONDOUSDT', 'entry_at': 1_790_000_000, 'side': 'Sell',
           'strategy': 'auto', 'id': 43, 'closed_at': 1_790_100_000}
    assert a.classify_orphan(row) is None


def test_find_rows_matches_live_positions():
    a = _load_module()
    rows = [
        {'symbol': 'AVAXUSDT', 'entry_at': 1_791_000_000, 'side': 'Buy', 'strategy': 'auto', 'id': 1},
        {'symbol': 'XLMUSDT', 'entry_at': 1_792_000_000, 'side': 'Buy', 'strategy': 'auto', 'id': 2},
    ]
    live = [{'symbol': 'AVAXUSDT', 'size': '9'}]
    report = a.build_report(rows, live_positions=live)
    assert report['matched']['count'] == 1
    assert report['matched']['symbols'] == ['AVAXUSDT']
    assert report['orphan']['count'] == 1
    assert report['orphan']['rows'][0]['symbol'] == 'XLMUSDT'


def test_read_only(tmp_path):
    a = _load_module()
    db = tmp_path / 'state.db'
    con = sqlite3.connect(db)
    con.execute('CREATE TABLE trade_history (id INTEGER, symbol TEXT, side TEXT, entry_at INTEGER, closed_at INTEGER, strategy TEXT, manual INTEGER DEFAULT 0)')
    con.execute('INSERT INTO trade_history VALUES (1, "ONDOUSDT", "Buy", 1791000000, 1791100000, "auto", 0)')
    con.execute('INSERT INTO trade_history VALUES (2, "XLMUSDT", "Buy", 1792000000, NULL, "auto", 0)')
    con.commit()
    before = db.read_bytes()
    con.close()
    report = a.build_report_from_db(path=str(db))
    assert len(report['matched']['rows']) == 1 or len(report['orphan']['rows']) == 1
    assert db.read_bytes() == before