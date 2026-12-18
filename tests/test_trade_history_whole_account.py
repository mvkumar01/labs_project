"""The Live page's trade history lists every strategy slot on the account (Vipin, 2026-12-17: the 16 Dec Nifty
Omega trade on slot #2 was missing while the V5 slot was selected)."""
import sqlite3

from live import live_service as svc

USER = "u1"
BASE = "u1:angel"


def _db():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE live_trades (trade_id TEXT, user_id TEXT, conn_id TEXT, side TEXT, symbol TEXT, "
              "entry_price REAL, exit_price REAL, qty INTEGER, pnl REAL, entry_time TEXT, exit_time TEXT, "
              "reason TEXT, dry_run INTEGER, gross_pnl REAL, charges_total REAL, charges_json TEXT, "
              "net_pnl REAL, strategy TEXT)")
    rows = [("a", USER, BASE, "proposer_nifty_scalper_v5_guard", -2024.27, "2026-12-15T03:53:56+00:00"),
            ("b", USER, BASE + "#2", "nifty_omega", 3626.01, "2026-12-16T04:17:17+00:00"),
            ("c", USER, BASE + "#3", "crudem_combo_v1", -779.56, "2026-12-16T23:11:46+05:30"),
            ("d", USER, "u1:angelx", "other_account", 100.0, "2026-12-16T05:00:00+00:00"),
            ("e", "u2", BASE, "someone_else", 50.0, "2026-12-16T05:00:00+00:00")]
    for tid, uid, cid, strat, net, xt in rows:
        c.execute("INSERT INTO live_trades (trade_id, user_id, conn_id, side, symbol, qty, pnl, net_pnl, entry_time, "
                  "exit_time, dry_run, strategy) VALUES (?,?,?,?,?,?,?,?,?,?,0,?)",
                  (tid, uid, cid, "PUT", "X", 1, net, net, xt, xt, strat))
    return c


def test_whole_account_lists_every_slot_of_that_account_only():
    got = svc.trade_history(USER, BASE, conn=_db(), date_from="2026-12-15", date_to="2026-12-16", whole_account=True)
    assert {t["trade_id"] for t in got["trades"]} == {"a", "b", "c"}
    assert got["live_count"] == 3
    assert round(got["live_pnl"], 2) == round(-2024.27 + 3626.01 - 779.56, 2)
    assert {r["strategy"] for r in got["by_strategy"]} == {"proposer_nifty_scalper_v5_guard", "nifty_omega",
                                                            "crudem_combo_v1"}


def test_a_slot_id_reads_the_same_account():
    got = svc.trade_history(USER, BASE + "#2", conn=_db(), date_from="2026-12-16", date_to="2026-12-16",
                            whole_account=True)
    assert {t["trade_id"] for t in got["trades"]} == {"b", "c"}


def test_default_stays_one_slot():
    got = svc.trade_history(USER, BASE, conn=_db(), date_from="2026-12-15", date_to="2026-12-16")
    assert [t["trade_id"] for t in got["trades"]] == ["a"]


def test_status_route_asks_for_the_whole_account():
    import inspect
    from labs.ui import live_routes
    src = inspect.getsource(live_routes.status)
    assert "trade_history(user_id, account," in src and "whole_account=True" in src


def test_rows_sort_by_instant_across_ist_and_utc_stamps():
    c = _db()
    c.execute("INSERT INTO live_trades (trade_id, user_id, conn_id, qty, pnl, net_pnl, entry_time, exit_time, dry_run, "
              "strategy) VALUES ('f', ?, ?, 1, 1, 1, '2026-12-16T10:00:00+05:30', '2026-12-16T10:00:00+05:30', 0, 'crude')",
              (USER, BASE + "#3"))
    got = svc.trade_history(USER, BASE, conn=c, date_from="2026-12-16", date_to="2026-12-16", whole_account=True)
    # 23:11 IST, then 04:17 UTC (09:47 IST) after 10:00 IST
    assert [t["trade_id"] for t in got["trades"]] == ["c", "f", "b"]


def test_recent_orders_whole_account_lists_every_slot():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE live_trades (user_id TEXT, conn_id TEXT, symbol TEXT, side TEXT, dry_run INTEGER, "
              "exit_time TEXT, net_pnl REAL, pnl REAL)")
    c.execute("CREATE TABLE live_orders (idem_key TEXT, user_id TEXT, conn_id TEXT, action TEXT, side TEXT, "
              "symbol TEXT, dry_run INTEGER, strategy_version TEXT, created_at TEXT)")
    for k, uid, cid, at in [("v5", USER, BASE, "2026-12-17T05:01:28+00:00"),
                            ("om", USER, BASE + "#2", "2026-12-16T04:17:14+00:00"),
                            ("x", USER, "u1:angelx", "2026-12-16T05:00:00+00:00"),
                            ("y", "u2", BASE, "2026-12-16T05:00:00+00:00")]:
        c.execute("INSERT INTO live_orders VALUES (?,?,?,'EXIT','PUT','S',0,'s',?)", (k, uid, cid, at))
    c.execute("INSERT INTO live_trades VALUES (?,?,'S','PUT',0,'2026-12-16T04:17:17+00:00',3626.01,3626.01)",
              (USER, BASE + "#2"))
    rows = svc.recent_orders(USER, BASE, conn=c, whole_account=True)
    assert [r["idem_key"] for r in rows] == ["v5", "om"]
    assert rows[1]["net_pnl"] == 3626.01
    assert [r["idem_key"] for r in svc.recent_orders(USER, BASE, conn=c)] == ["v5"]
