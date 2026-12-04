"""Portfolio Management paper books (Low / Mid / High, NIFTY + SENSEX)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import jinja2
import pandas as pd
import pytest

from labs.engine import expiry_strangle_tracker as es
from labs.engine import portfolio_mgmt as pm
from tests.test_expiry_strangle import CODE, EXPIRY, _close_series, market  # noqa: F401 - fixture

ROOT = Path(__file__).resolve().parents[1]
ENTRY = "2026-05-29"                     # the second session before EXPIRY on _close_series()


def _sim(vix=15.0, und="NIFTY"):
    return pm.simulate(und, EXPIRY, ENTRY, CODE, _close_series(), vix)


def test_three_books_strikes_lots_and_net(market):
    rows = {r["book"]: r for r in _sim()}
    assert set(rows) == set(pm.BOOKS) and all(r["status"] == "closed" for r in rows.values())
    low, mid, high = rows["low"], rows["mid"], rows["high"]
    assert mid["call_strike"] == mid["put_strike"] == 24000.0                      # ATM = strike nearest spot
    assert low["call_strike"] > 24000 > low["put_strike"]
    assert high["call_wing"] > high["call_strike"] > 24000 > high["put_strike"] > high["put_wing"]
    assert (low["lots"], low["qty"]) == (30, 30 * 65) and (high["lots"], high["qty"]) == (140, 140 * 65)
    for r in rows.values():
        assert r["net_rs"] == pytest.approx(r["gross_rs"] - r["charges_rs"]) and r["charges_rs"] > 0
        assert r["period"] == "backfill" and r["source"].startswith("labs bid/ask")
    # high: sold at the bid, bought at the ask; the net credit is shorts minus wings
    assert high["credit"] == pytest.approx(high["call_in"] + high["put_in"] - high["call_wing_in"] - high["put_wing_in"])
    # expiry close 24010: the ATM call pays 10 points, everything else expires worthless
    assert mid["settle"] == pytest.approx(10.0) and low["settle"] == 0 and high["settle"] == 0


def test_gates_skip_the_week(market, monkeypatch):
    rows = _sim(vix=26.0)
    assert all(r["status"] == "skipped" and r["reason"].startswith("gate: India VIX") for r in rows)
    monkeypatch.setattr(pm, "EVENTS", ["2026-06-01"])
    assert all("Budget" in r["reason"] for r in _sim())


def test_seed_backfill_tab_card_and_group(market, tmp_path, monkeypatch):
    seed = pd.read_csv(pm.SEED, dtype={"expiry": str, "entry_date": str})
    assert set(seed.period) == {"backtest"} and set(seed.book) == set(pm.BOOKS) and set(seed.und) == {"NIFTY", "SENSEX"}
    assert seed.entry_date.min() >= pm.BACKFILL_FROM and (seed.entry_date < pm.BIDASK_FROM).all()
    seed = seed[seed.expiry != EXPIRY]                                   # the test replays EXPIRY on bid/ask
    seed.to_csv(tmp_path / "seed.csv", index=False)
    monkeypatch.setattr(pm, "SEED", tmp_path / "seed.csv")
    conn = sqlite3.connect(tmp_path / "labs.db")
    conn.row_factory = sqlite3.Row                                       # as labs get_conn()
    es._ensure_tables(conn)
    pm.ensure_tables(conn)
    c = _close_series()
    conn.executemany("INSERT INTO expiry_strangle_closes VALUES (?,?,?,?,?)", [("NIFTY", d, v, "test", None) for d, v in c.items()])
    monkeypatch.setattr(es, "events", lambda und, start, end: [])
    monkeypatch.setattr(pm, "events", lambda und, start, end, close: [(EXPIRY, CODE)] if und == "NIFTY" else [])
    monkeypatch.setattr(pm, "BIDASK_FROM", "2026-05-01")
    # no VIX yet: the event waits instead of being recorded
    out = es.run_backfill(end_date="2026-06-05", kite=False, connection=conn)
    assert out["pm"]["seeded"] == len(seed) and out["pm"]["done"] == [] and out["pm"]["waiting"] == [f"NIFTY {EXPIRY}"]
    conn.execute("INSERT INTO portfolio_mgmt_vix VALUES ('2026-05-28', 14.0, 'test')")
    out = es.run_backfill(end_date="2026-06-05", kite=False, connection=conn)
    assert out["pm"]["done"] == [f"NIFTY {EXPIRY}"] and "PM NIFTY 2026-06-02" in out["done"] and out["remaining"] == 0
    again = es.run_backfill(end_date="2026-06-05", kite=False, connection=conn)
    assert again["pm"]["seeded"] == 0 and again["pm"]["done"] == []
    st = pm.tab_stats(conn)
    low = st["books"]["low"]
    assert low["backfill"]["events"] == 1 and low["forward"]["events"] == 0
    assert low["backtest"]["events"] == ((seed.book == "low") & (seed.status == "closed")).sum()
    assert low["all"]["net_rs"] == pytest.approx(low["backtest"]["net_rs"] + low["backfill"]["net_rs"])
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / "templates")), autoescape=True)
    html = env.get_template("_portfolio_mgmt.html").render(portfolio_mgmt_stats=st)
    assert "Back-filled history" in html and "High · 2σ / 4σ iron condor" in html and "none yet" in html
    assert "backtest (back-filled)" in html and "Refresh backfill" in html
    assert "&amp;sigma;" not in html and "&amp;#8377;" not in html
    one = pm.tab_stats(conn, book="low")                                # the Low tile's own page: Low only
    assert list(one["books"]) == ["low"] and one["book"] == "low" and all(set(e) & set(pm.BOOKS) == {"low"} for e in one["events"])
    html1 = env.get_template("_portfolio_mgmt.html").render(portfolio_mgmt_stats=one)
    assert "Low · 2.5σ strangle (paper)" in html1 and "ATM straddle" not in html1 and "iron condor" not in html1
    assert "Average a week" in html1 and 'id="pm-low"' in html1 and 'id="pm-mid"' not in html1
    assert "unavailable (boom)" in env.get_template("_portfolio_mgmt.html").render(portfolio_mgmt_stats={"error": "boom"})
    from labs.services import book_overview_more as more
    from labs.services.overview_navigation import asset_for, build_navigation
    cards = [more._portfolio(conn, b, "2026-06-02") for b in ("low", "mid", "high")]
    assert [c["key"] for c in cards] == ["pm_low", "pm_mid", "pm_high"] and all("tab" not in c for c in cards)   # own tab each
    assert "average Rs" in cards[0]["note"]
    assert all(c["note"].startswith("BACKFILLED") and c["capital"] == pm.CAPITAL for c in cards)
    assert cards[0]["trades"] == low["all"]["events"]
    assert all(asset_for(c) == "portfolio" for c in cards)
    nav = build_navigation(cards)
    assert nav["groups"][0]["key"] == "portfolio" and nav["groups"][0]["label"] == "Portfolio Management" and nav["groups"][0]["count"] == 3
    with pytest.raises(sqlite3.OperationalError):
        more._portfolio(sqlite3.connect(":memory:"), "low", "2026-06-02")
    conn.close()
