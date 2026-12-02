"""Nifty Omega recalibrated-range rebuild: export / import of rebuilt rows and the paper-loop step."""
import json
import sqlite3
from datetime import datetime

import labs.engine.nifty_omega_book as book
from labs.engine import nna_twins_tracker as twins
from live.engine import nifty_omega as omega


def _db(path):
    def conn():
        c = sqlite3.connect(str(path))
        c.row_factory = sqlite3.Row
        return c
    return conn


def _seed(conn_fn, key, day, net):
    c = conn_fn()
    twins._ensure_tables(c, key)
    c.execute(f"INSERT OR REPLACE INTO {key}_daily (trade_date,status,n_trades,net_rs,strategy_version,updated_at) "
              "VALUES (?,?,?,?,?,?)", (day, 'traded', 1, net, 'v', 'now'))
    c.execute(f"INSERT INTO {key}_trades (trade_date,seq,status,side,entry_ts,net_rs) VALUES (?,?,?,?,?,?)",
              (day, 1, 'closed', 'CALL', day + 'T09:31', net))
    c.commit()
    c.close()


def test_export_then_import_replaces_the_listed_sessions(tmp_path, monkeypatch):
    src, dst = _db(tmp_path / 'src.db'), _db(tmp_path / 'dst.db')
    for key in (omega.KEY, omega.V2_KEY):
        _seed(src, key, '2026-06-03', 100.0)
        _seed(dst, key, '2026-06-03', -5.0)
        _seed(dst, key, '2026-12-03', 7.0)          # forward row: not in the payload, untouched
    monkeypatch.setattr(book, 'get_conn', src)
    book.rebuild_export(tmp_path / 'p.json', ['2026-06-03'])
    monkeypatch.setattr(book, 'get_conn', dst)
    assert book.rebuild_import(json.loads((tmp_path / 'p.json').read_text())) == 2
    c = dst()
    for key in (omega.KEY, omega.V2_KEY):
        assert c.execute(f"SELECT net_rs FROM {key}_daily WHERE trade_date='2026-06-03'").fetchone()[0] == 100.0
        assert c.execute(f"SELECT count(*) FROM {key}_trades WHERE trade_date='2026-06-03'").fetchone()[0] == 1
        assert c.execute(f"SELECT net_rs FROM {key}_daily WHERE trade_date='2026-12-03'").fetchone()[0] == 7.0


def test_loop_step_archives_imports_once_and_never_replays(tmp_path, monkeypatch):
    dst = _db(tmp_path / 'dst.db')
    for key in (omega.KEY, omega.V2_KEY):
        _seed(dst, key, '2026-06-03', -5.0)
    monkeypatch.setattr(book, 'get_conn', dst)
    monkeypatch.setattr(book, 'REBUILD_STATE', tmp_path / 'state.json')
    monkeypatch.setattr(book, 'REBUILD_IMPORT', tmp_path / 'import.json')
    monkeypatch.setattr(book, '_rebuild_day', lambda day: (_ for _ in ()).throw(AssertionError('replayed')))
    now = datetime(2026, 12, 3, 8, 0)
    assert book.rebuild_step(now) is None                       # nothing to import: no replay
    c = dst()
    assert c.execute(f"SELECT count(*) FROM {omega.KEY}_daily_pre_recal").fetchone()[0] == 1
    payload = dict(abi=omega.ABI, days=['2026-06-03'], books={k: dict(daily=[dict(trade_date='2026-06-03', status='traded',
                   n_trades=0, net_rs=1.0, strategy_version='x', updated_at='t')], trades=[]) for k in (omega.KEY, omega.V2_KEY)})
    (tmp_path / 'import.json').write_text(json.dumps(payload))
    assert book.rebuild_step(now) == dict(imported_days=1, rows=2)
    assert book.rebuild_step(now) is None and (tmp_path / 'import.imported.json').is_file()
    assert c.execute(f"SELECT net_rs FROM {omega.V2_KEY}_daily WHERE trade_date='2026-06-03'").fetchone()[0] == 1.0
    (tmp_path / 'import.json').write_text(json.dumps(dict(payload, abi='old')))
    assert book.rebuild_step(now) is None                       # complete for this ABI: a stale file is ignored
