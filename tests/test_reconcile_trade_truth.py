import importlib.util
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts' / 'reconcile_trade_truth.py'


def _load_module():
    spec = importlib.util.spec_from_file_location('reconcile_trade_truth', SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_classify_closed_rows_exchange_only_and_db_only():
    rt = _load_module()
    exchange = [
        {'symbol': 'ONDOUSDT', 'updatedTime': '1798350000000', 'closedPnl': '5.5', 'side': 'Sell'},
    ]
    db_rows = [
        {'symbol': 'GRAMUSDT', 'closed_at': 1_798_350_000, 'pnl': -1.2, 'side': 'Buy', 'strategy': 'auto'},
    ]
    out = rt.classify_reconciliation(exchange, db_rows, open_rows=[], live_positions=[])
    assert out['counts']['exchange_only'] == 1
    assert out['counts']['db_only'] == 1
    assert out['counts']['attribution_mismatch'] == 0



def test_classify_closed_rows_attribution_mismatch_on_same_symbol_same_time():
    rt = _load_module()
    exchange = [
        {'symbol': 'ONDOUSDT', 'updatedTime': '1798350000000', 'closedPnl': '5.5', 'side': 'Sell'},
    ]
    db_rows = [
        {'symbol': 'ONDOUSDT', 'closed_at': 1_798_350_000, 'pnl': -5.5, 'side': 'Sell', 'strategy': 'auto'},
    ]
    out = rt.classify_reconciliation(exchange, db_rows, open_rows=[], live_positions=[])
    assert out['counts']['exchange_only'] == 0
    assert out['counts']['db_only'] == 0
    assert out['counts']['attribution_mismatch'] == 1



def test_open_row_without_position_detected():
    rt = _load_module()
    open_rows = [
        {'symbol': 'XLMUSDT', 'entry_at': 1_798_350_000, 'side': 'Buy'},
        {'symbol': 'AVAXUSDT', 'entry_at': 1_798_351_000, 'side': 'Buy'},
    ]
    live_positions = [{'symbol': 'AVAXUSDT', 'size': '9'}]
    out = rt.classify_reconciliation([], [], open_rows=open_rows, live_positions=live_positions)
    assert out['counts']['open_row_without_position'] == 1
    assert out['open_row_without_position'][0]['symbol'] == 'XLMUSDT'



def test_read_db_rows_is_read_only(tmp_path):
    rt = _load_module()
    db = tmp_path / 'state.db'
    con = sqlite3.connect(db)
    con.execute('CREATE TABLE trade_history (symbol TEXT, side TEXT, pnl REAL, entry_at INTEGER, closed_at INTEGER, strategy TEXT, manual INTEGER DEFAULT 0)')
    con.execute('INSERT INTO trade_history VALUES (?,?,?,?,?,?,?)', ('ONDOUSDT', 'Sell', 5.5, 1_798_349_000, 1_798_350_000, 'auto', 0))
    con.execute('INSERT INTO trade_history VALUES (?,?,?,?,?,?,?)', ('XLMUSDT', 'Buy', None, 1_798_350_000, None, 'auto', 0))
    con.commit()
    before = db.read_bytes()
    con.close()

    rows = rt.read_db_rows(1_798_340_000, 1_798_360_000, path=str(db))
    assert rows['ro']['total_changes'] == 0
    assert rows['ro']['data_version_before'] == rows['ro']['data_version_after']
    assert len(rows['closed_rows']) == 1
    assert len(rows['open_rows']) == 1
    assert db.read_bytes() == before
