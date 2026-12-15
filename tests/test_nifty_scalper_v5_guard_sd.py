"""Nifty Scalper V5 guard stand-down paper book (Vipin, 2026-12-15): the V5 guard book, and the day takes no more entries
from the first entry whose forming 1-min NIFTY candle is against it. History = the seed (this engine on the tick history,
alphaIMB research/experiments/2026-12-15_v5_guard_floor_patterns/seed_sd.py; research rule S2: +13.42L, 2 loss days)."""
import sqlite3
from dataclasses import replace
from datetime import datetime

from labs.engine import proposer_nifty_scalper_v5_guard_book as v5g
from labs.engine import proposer_nifty_scalper_v5_guard_sd_book as v5sd
from labs.engine import proposer_nifty_tracker as nifty
from labs.engine import proposer_px_tracker as tracker
from labs.engine import tick_replay

BAR = (datetime(2026, 12, 15, 9, 22), 26049.0, 26050.2, 26035.4, 26042.1)      # 15 Dec 09:22, open 26049.00


def test_forming_against_reads_the_minute_open():
    assert nifty.forming_against("CALL", 26044.58, BAR)            # 15 Dec 09:22:25: 4.4 under the open
    assert not nifty.forming_against("CALL", 26049.0, BAR)         # at the open: not against
    assert not nifty.forming_against("CALL", 26050.0, BAR)
    assert nifty.forming_against("PUT", 26049.5, BAR)
    assert not nifty.forming_against("PUT", 26044.58, BAR)
    assert not nifty.forming_against("CALL", 26000.0, None)        # no bar for the minute
    assert not nifty.forming_against("PUT", None, BAR)


def test_same_book_as_the_guard_plus_the_stand_down():
    sd, guard = v5sd.BOOK, v5g.BOOK
    for group in (tracker.NIFTY_BOOKS, tracker.ENTRY_BLOCK_BOOKS, tracker.OFFICIAL_CLOSE_BOOKS,
                  tracker.BANK_REGARDLESS_BOOKS, tracker.DELTA_STRIKE_BOOKS):
        assert sd.key in group and guard.key in group
    assert (sd.strategy_version, sd.print_gap_s, sd.target_floor_only) == \
           (guard.strategy_version, guard.print_gap_s, guard.target_floor_only)
    assert tracker.GUARD_BOOKS[sd.key] == replace(tracker.GUARD_BOOKS[guard.key], forming_stand_down=True)
    assert not tracker.GUARD_BOOKS[guard.key].forming_stand_down
    for day in ("2026-07-01", "2026-12-15"):
        assert nifty._params(day, sd, 0.31) == nifty._params(day, guard, 0.31)
    assert tick_replay.TICK_BOOKS[sd.key] == v5sd.FORWARD_START == "2026-12-15"


def test_history_is_the_seed_and_matches_the_research(tmp_path, monkeypatch):
    db = tmp_path / "paper.db"
    monkeypatch.setattr(v5sd, "get_conn", lambda: sqlite3.connect(db))
    total = 0
    while True:
        r = v5sd.run_backfill(end_date="2026-12-14", limit=20)
        total += len(r["done"])
        if not r["remaining"]:
            break
    assert total == 121
    with sqlite3.connect(db) as conn:
        rows, trades, stats = v5sd.tab_data(conn)
        assert rows[-1]["trade_date"] == "2026-06-08" and rows[0]["trade_date"] == "2026-12-14"
        assert all(r["backfill"] for r in rows)
        assert round(stats["net_total"] / 1e5, 2) == 13.42
        assert len(trades) == 57 and sum(1 for t in trades if t["exit_rule"] == "spot_floor") == 2
        assert sum(1 for r in rows if (r["net_rs"] or 0) < 0) == 2
        assert stats["blocked_days"]["forming_stand_down"] == 40
        assert {r["replay"] for r in rows} == {"pramanaa_depth_ohlc", "pramanaa_depth", "ticks"}


def test_seed_takes_no_entry_after_a_stand_down():
    for row in v5sd._history().values():
        first = min((b["ts"] for b in row["guard_blocks"] if b["reason"] == nifty.REASON_STAND_DOWN), default=None)
        if first:
            assert all(t["entry_ts"] < first for t in row["trades"]), row["trade_date"]


def test_dashboard_renders_the_tab(tmp_path, monkeypatch):
    import pytest
    pytest.importorskip("flask")
    from flask import Flask
    from labs.ui.routes import labs_bp

    db = tmp_path / "paper.db"
    monkeypatch.setattr(v5sd, "get_conn", lambda: sqlite3.connect(db))
    while v5sd.run_backfill(end_date="2026-12-14", limit=20)["remaining"]:
        pass
    monkeypatch.setattr("storage.db.get_conn", lambda: sqlite3.connect(db))
    app = Flask(__name__, template_folder="../templates")
    app.register_blueprint(labs_bp)
    html = app.test_client().get("/labs/live?tab=proposer_nifty_scalper_v5_guard_sd").get_data(as_text=True)
    assert "Nifty Scalper V5 guard · stand-down (paper)" in html
    assert "Stand-down" in html and "proposer_nifty_scalper_v5_guard_sd/backfill" in html
    assert "₹1,341,576" in html and "96.5%" in html                      # the strategy report over the history
