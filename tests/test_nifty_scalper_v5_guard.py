"""Nifty Scalper V5 guard paper book (Vipin, 2026-12-06): V5 + one losing trade a day + a 40-point NIFTY floor + a
sticky India VIX 16 gate on complete 1-min bars; history = the seed (historical replay, parity with alphaIMB
research/experiments/2026-12-04_scalper_v5_loss_stop/floor40_vix_check.py: +16.96L, 5 loss days, 113 sessions)."""
import sqlite3
from datetime import datetime

import pandas as pd
import pytest

from labs.engine import india_vix
from labs.engine import proposer_nifty_scalper_v5_guard_book as v5g
from labs.engine import proposer_nifty_tracker as nifty
from labs.engine import proposer_px_tracker as tracker

DAY = "2026-12-01"


@pytest.fixture
def vix(tmp_path, monkeypatch):
    def write(closes, until=None):
        """closes: (HH:MM:SS, close) steps; each holds until the next step, bars every minute through `until`."""
        steps = {pd.Timestamp(f"{DAY} {t}"): c for t, c in closes}
        end = pd.Timestamp(f"{DAY} {until}") if until else max(steps)
        idx = pd.date_range(min(steps), end, freq="min")
        close = pd.Series(steps).reindex(idx).ffill()
        path = tmp_path / "vix.csv"
        pd.DataFrame({"date": idx, "open": 0, "high": 0, "low": 0, "close": close.to_numpy()}).to_csv(path, index=False)
        monkeypatch.setenv("LABS_INDIA_VIX_CSV", str(path))
        monkeypatch.setattr(india_vix, "_csv", None)
    return write


def test_guard_is_v5_with_a_40_point_floor():
    book = v5g.BOOK
    assert book.key in tracker.ENTRY_BLOCK_BOOKS and book.key in tracker.BANK_REGARDLESS_BOOKS
    assert book.target_floor_only and book.print_gap_s == tracker.NIFTY_SCALPER_V5.print_gap_s
    params = nifty._params("2026-12-07", book, 0.31)
    v5 = nifty._params("2026-12-07", tracker.NIFTY_SCALPER_V5, 0.31)
    assert params.spot_floor_pts == 40.0 and v5.spot_floor_pts == 46.5
    from dataclasses import replace
    assert replace(params, spot_floor_pts=v5.spot_floor_pts) == v5          # nothing else differs from V5


def test_one_loss_stop_counts_net_after_charges(vix):
    vix([("09:15:00", 14.0), ("09:16:00", 14.1)], until="10:00:00")
    guard, now = tracker.GUARD_BOOKS[v5g.BOOK.key], datetime(2026, 12, 1, 9, 31, 25)
    win = {"exit_ts": "x", "gross_rs": 2000.0, "net_rs": 500.0}
    gross_win_net_loss = {"exit_ts": "x", "gross_rs": 1500.0, "net_rs": -300.0}
    assert nifty.guard_block(guard, DAY, now, [win]) is None
    assert nifty.guard_block(guard, DAY, now, [win, gross_win_net_loss]) == ("one_loss_stop", None)
    assert nifty.guard_block(guard, DAY, now, [{"exit_ts": None, "net_rs": None}]) is None   # an open trade is not a loss


def test_vix_gate_uses_only_complete_bars_and_stays_shut(vix):
    vix([("09:15:00", 15.8), ("09:16:00", 15.9), ("10:00:00", 16.05), ("10:01:00", 15.7), ("10:02:00", 15.6)])
    guard = tracker.GUARD_BOOKS[v5g.BOOK.key]
    assert nifty.guard_block(guard, DAY, datetime(2026, 12, 1, 9, 17, 25), []) is None
    # the 10:00 bar is still forming at 10:00:40: not counted
    assert nifty.guard_block(guard, DAY, datetime(2026, 12, 1, 10, 0, 40), []) is None
    assert nifty.guard_block(guard, DAY, datetime(2026, 12, 1, 10, 1, 25), []) == ("vix_gate", 16.05)
    # sticky: VIX back under 16, still no entry
    assert nifty.guard_block(guard, DAY, datetime(2026, 12, 1, 10, 3, 25), []) == ("vix_gate", 16.05)


def test_missing_or_stale_vix_blocks(vix):
    guard = tracker.GUARD_BOOKS[v5g.BOOK.key]
    vix([("09:15:00", 14.0), ("09:16:00", 14.0)])
    assert nifty.guard_block(guard, DAY, datetime(2026, 12, 1, 9, 30, 25), []) == ("vix_gate", None)   # 14 min stale
    vix([("09:15:00", 14.0)])
    assert nifty.guard_block(guard, "2026-12-02", datetime(2026, 12, 2, 9, 30, 25), []) == ("vix_gate", None)


def test_history_is_the_seed_and_matches_the_research(tmp_path, monkeypatch):
    db = tmp_path / "paper.db"
    monkeypatch.setattr(v5g, "get_conn", lambda: sqlite3.connect(db))
    total = 0
    while True:
        r = v5g.run_backfill(end_date="2026-12-04", limit=20)
        total += len(r["done"])
        if not r["remaining"]:
            break
    assert total == 113
    with sqlite3.connect(db) as conn:
        rows, trades, stats = v5g.tab_data(conn)
        assert rows[-1]["trade_date"] == "2026-06-08" and rows[0]["trade_date"] == "2026-12-04"
        assert all(r["backfill"] for r in rows)
        assert round(stats["net_total"] / 1e5, 2) == 16.96
        assert sum(1 for r in rows if (r["net_rs"] or 0) < 0) == 5
        assert stats["blocked_days"] == {"one_loss_stop": 5, "vix_gate": 21}
        assert {r["replay"] for r in rows} == {"pramanaa_depth_ohlc", "pramanaa_depth", "ticks"}
