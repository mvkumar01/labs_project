"""The one-time repair of unfinished paper days replaces exactly the days it was built from."""
import json
import sqlite3

import pytest

from labs.engine import ledger_repair as lr


@pytest.fixture
def box(tmp_path):
    conn = sqlite3.connect(tmp_path / "labs.db")
    conn.executescript("""
        CREATE TABLE b_daily (trade_date TEXT PRIMARY KEY, status TEXT, net_rs REAL);
        CREATE TABLE b_trades (trade_date TEXT, seq INTEGER, status TEXT, net_rs REAL, PRIMARY KEY (trade_date, seq));
        INSERT INTO b_daily VALUES ('2026-11-16','live',-5.0),('2026-11-17','closed',7.0),('2026-11-18','live',1.0);
        INSERT INTO b_trades VALUES ('2026-11-16',1,'open',NULL),('2026-11-17',1,'closed',7.0);""")
    conn.commit()

    def item(day, before, after, expect=("live",)):
        return dict(book="b", day=day, net="net_rs", expect=list(expect), before=before, after=after, tables={
            "b_daily": [dict(trade_date=day, status="closed", net_rs=after)],
            "b_trades": [dict(trade_date=day, seq=1, status="closed", net_rs=after)]})
    plan = tmp_path / "ledger_repair.json"
    return conn, plan, item, tmp_path


def rows(conn, t):
    return conn.execute(f"SELECT * FROM {t} ORDER BY 1,2").fetchall()


def test_repairs_backs_up_and_runs_once(box):
    conn, plan, item, d = box
    plan.write_text(json.dumps([item("2026-11-16", -5.0, -9.0), item("2026-11-18", 2.0, 3.0)]))   # the 18th has moved
    out = lr.apply(plan, conn)
    assert out["repaired"] == 1 and out["skipped"] == ["b 2026-11-18"]
    assert rows(conn, "b_daily") == [("2026-11-16", "closed", -9.0), ("2026-11-17", "closed", 7.0), ("2026-11-18", "live", 1.0)]
    assert rows(conn, "b_trades") == [("2026-11-16", 1, "closed", -9.0), ("2026-11-17", 1, "closed", 7.0)]
    assert rows(sqlite3.connect(d / out["backup"]), "b_daily")[0] == ("2026-11-16", "live", -5.0)
    assert not plan.is_file() and lr.apply(plan, conn) is None


def test_any_error_changes_nothing(box):
    conn, plan, item, _ = box
    bad = item("2026-11-18", 1.0, 3.0)
    bad["tables"]["b_daily"][0]["no_such_column"] = 1
    plan.write_text(json.dumps([item("2026-11-16", -5.0, -9.0), bad]))
    with pytest.raises(sqlite3.OperationalError):
        lr.apply(plan, conn)
    assert rows(conn, "b_daily")[0] == ("2026-11-16", "live", -5.0) and rows(conn, "b_trades")[0][2] == "open"
    assert plan.is_file()
