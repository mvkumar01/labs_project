"""Portfolio Management paper books (Low / Mid / High, NIFTY + SENSEX)."""
from __future__ import annotations

import sqlite3
from datetime import datetime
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


def test_entry_session_of_a_future_expiry(monkeypatch):
    monkeypatch.setattr(pm, "_codes", lambda und, day: ["26D22", "26D29", "26D24", "27105"])
    assert pm.expiry_entered_on("SENSEX", "2026-12-22") == ("2026-12-24", "26D24")
    assert pm.expiry_entered_on("NIFTY", "2026-12-18") == ("2026-12-22", "26D22")
    assert pm.expiry_entered_on("NIFTY", "2026-12-24") == ("2026-12-29", "26D29")   # Fri 25 Dec is a holiday
    assert pm.expiry_entered_on("NIFTY", "2026-12-23") is None
    monkeypatch.setattr(pm, "_codes", lambda und, day: ["27126"])                     # coded on a holiday: expires Mon 25 Jan
    assert pm.expiry_entered_on("NIFTY", "2027-01-21") == ("2027-01-25", "27126")


def test_open_position_shows_without_touching_the_figures_then_settles(market, tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / "labs.db")
    conn.row_factory = sqlite3.Row
    es._ensure_tables(conn)
    pm.ensure_tables(conn)
    c = _close_series()[:ENTRY]                                          # the expiry close is not known yet
    conn.executemany("INSERT INTO expiry_strangle_closes VALUES (?,?,?,?,?)", [("NIFTY", d, v, "test", None) for d, v in c.items()])
    prev = c.index[-2]
    monkeypatch.setattr(pm, "FORWARD_FROM", "2026-05-01")
    monkeypatch.setattr(es, "sessions", lambda und, start, end: [prev, ENTRY] if und == "NIFTY" else [])
    monkeypatch.setattr(pm, "_codes", lambda und, day: [CODE])
    load = es.load_options_frame
    monkeypatch.setattr(es, "load_options_frame", lambda und, day, **k: load(und, day, **k).assign(
        timestamp=lambda f: f.timestamp.str.replace(r"^\S+", day, regex=True)))
    early, late = datetime(2026, 5, 29, 15, 30), datetime(2026, 5, 29, 15, 42)
    assert pm.record_open(conn, now=early)["done"] == []                 # the entry day is not over
    assert pm.record_open(conn, now=late)["waiting"] == [f"NIFTY {EXPIRY}"]   # no VIX close yet
    conn.execute("INSERT INTO portfolio_mgmt_vix VALUES (?, 14.0, 'test')", (prev,))
    assert pm.record_open(conn, now=late)["done"] == [f"NIFTY {EXPIRY}"]
    assert pm.record_open(conn, now=late)["done"] == []                  # once
    settled = {r["book"]: r for r in _sim(vix=14.0)}
    for b in pm.BOOKS:
        (r,) = pm.open_rows(conn, b, now=late)
        assert r["status"] == "open" and not r["over"] and r["premium_rs"] == pytest.approx(r["credit"] * r["qty"])
        for k in ("call_strike", "put_strike", "call_in", "put_in", "credit", "spot0", "sigma"):
            assert r[k] == pytest.approx(settled[b][k])                  # the entry the settled event will record
    assert pm.open_rows(conn, "low", now=datetime(2026, 6, 2, 15, 31))[0]["over"]
    st = pm.tab_stats(conn, book="low")
    assert st["books"]["low"]["all"]["events"] == 0 and st["events"] == []
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / "templates")), autoescape=True)
    html = env.get_template("_portfolio_mgmt.html").render(portfolio_mgmt_stats=st)
    assert "Open now" in html and "No open position" not in html and EXPIRY in html
    pm._persist(conn, list(settled.values()))
    assert pm.open_rows(conn, "low") == []                               # replaced by the settled event
    assert "No open position" in env.get_template("_portfolio_mgmt.html").render(portfolio_mgmt_stats=pm.tab_stats(conn))
    pm.record_open(conn, now=late)
    assert conn.execute("SELECT COUNT(*) FROM portfolio_mgmt_open").fetchone()[0] == 0
    conn.close()


def test_open_entry_is_a_no_trade_when_the_gate_closes_it(market):
    rows = pm.simulate("NIFTY", EXPIRY, ENTRY, CODE, _close_series()[:ENTRY], 26.0, settled=False)
    assert all(r["status"] == "skipped" and r["reason"].startswith("gate") for r in rows)


def test_seed_backfill_tab_card_and_group(market, tmp_path, monkeypatch):
    seed = pd.read_csv(pm.SEED, dtype={"expiry": str, "entry_date": str})
    assert set(seed.period) == {"backtest"} and set(seed.book) == set(pm.BOOKS) - {"low275"} and set(seed.und) == {"NIFTY", "SENSEX"}
    assert seed.entry_date.min() >= pm.BACKFILL_FROM and (seed.entry_date < pm.BIDASK_FROM).all()
    seed = seed[seed.expiry != EXPIRY]                                   # the test replays EXPIRY on bid/ask
    seed.to_csv(tmp_path / "seed.csv", index=False)
    monkeypatch.setattr(pm, "SEED", tmp_path / "seed.csv")
    monkeypatch.setattr(pm, "SEED_275", tmp_path / "none.csv")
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


def _with_mid_day(monkeypatch, share):
    """Quotes for 1 Jun 2026 (the session before EXPIRY) = the entry day's, with the asks scaled by `share`."""
    frame = es.frame

    def scaled(und, day):
        if day != "2026-06-01":
            return frame(und, day)
        f = frame(und, ENTRY).copy()
        f["minute"] = pd.to_datetime("2026-06-01 " + f["minute"].dt.strftime("%H:%M"))
        f["ask"] = f["ask"] * share
        return f
    monkeypatch.setattr(es, "frame", scaled)


def test_low275_books_nifty_at_70_percent_and_nothing_else(market, monkeypatch):
    _with_mid_day(monkeypatch, 0.01)
    rows = {r["book"]: r for r in _sim()}
    r, low = rows["low275"], rows["low"]
    assert (r["lots"], r["qty"]) == (45, 45 * 65) and r["call_strike"] >= low["call_strike"] and r["put_strike"] <= low["put_strike"]
    assert r["booked_on"] == "2026-06-01" and r["settle"] == pytest.approx(r["call_out"] + r["put_out"])
    assert r["settle"] <= 0.3 * r["credit"] and r["gross_rs"] == pytest.approx((r["credit"] - r["settle"]) * r["qty"])
    assert all(not rows[b].get("booked_on") for b in ("low", "mid", "high"))
    assert not pm.BOOKS["low275"]["book_at"].get("SENSEX")


def test_low275_holds_when_the_buy_back_is_dear_or_unquoted(market, monkeypatch):
    held = next(r for r in _sim() if r["book"] == "low275")               # no file for the session before expiry
    assert held["status"] == "closed" and not held.get("booked_on") and held["settle"] == 0
    _with_mid_day(monkeypatch, 1.0)
    assert not next(r for r in _sim() if r["book"] == "low275").get("booked_on")


def test_low275_is_forward_only_from_its_own_date():
    assert pm._period("2026-12-31", "low275") == "backfill" and pm._period("2026-12-31", "low") == "forward"
    assert pm._period("2027-01-05", "low275") == "forward"


def test_low275_seed_and_an_old_database_gets_the_new_book_only(market, tmp_path, monkeypatch):
    seed = pd.read_csv(pm.SEED_275, dtype={"expiry": str, "entry_date": str})
    assert set(seed.book) == {"low275"} and set(seed.period) == {"backtest"} and (seed.entry_date < pm.BIDASK_FROM).all()
    old = pd.read_csv(pm.SEED, dtype={"expiry": str})
    assert set(zip(seed.und, seed.expiry)) == set(zip(old.und, old.expiry))
    conn = sqlite3.connect(tmp_path / "labs.db")
    conn.row_factory = sqlite3.Row
    es._ensure_tables(conn)
    pm.ensure_tables(conn)
    for t, gone in (("events", ("booked_on", "call_out", "put_out")), ("open", ("booked_on", "call_out", "put_out", "code", "checked_on"))):
        for c in gone:
            conn.execute(f"ALTER TABLE portfolio_mgmt_{t} DROP COLUMN {c}")  # the tables as they were before this book
    pm.ensure_tables(conn)
    c = _close_series()
    conn.executemany("INSERT INTO expiry_strangle_closes VALUES (?,?,?,?,?)", [("NIFTY", d, v, "test", None) for d, v in c.items()])
    conn.execute("INSERT INTO portfolio_mgmt_vix VALUES ('2026-05-28', 14.0, 'test')")
    monkeypatch.setattr(pm, "events", lambda und, start, end, close: [(EXPIRY, CODE)] if und == "NIFTY" else [])
    monkeypatch.setattr(pm, "BIDASK_FROM", "2026-05-01")
    monkeypatch.setattr(pm, "SEED", tmp_path / "none.csv")
    monkeypatch.setattr(pm, "SEED_275", tmp_path / "none.csv")
    pm._persist(conn, [{**r, "net_rs": 123.0} for r in _sim(vix=14.0) if r["book"] != "low275"])   # recorded before the new book
    out = pm.run_backfill(conn, end_date="2026-06-05", now=datetime(2026, 6, 5, 16, 0))
    assert out["done"] == [f"NIFTY {EXPIRY}"] and out["errors"] == {}
    net = {r["book"]: r["net_rs"] for r in conn.execute("SELECT book, net_rs FROM portfolio_mgmt_events")}
    assert {net[b] for b in ("low", "mid", "high")} == {123.0} and net["low275"] != 123.0             # old rows untouched
    st = pm.tab_stats(conn, book="low275")
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / "templates")), autoescape=True)
    html = env.get_template("_portfolio_mgmt.html").render(portfolio_mgmt_stats=st)
    assert "(entries from 2027-01-04)" in html and "Net + fund" in html and "added on 2 Jan 2027" in html and "45 lots a leg" in html
    from labs.services import book_overview_more as more
    card = more._portfolio(conn, "low275", "2026-06-02")
    assert card["key"] == "pm_low275" and "4 Jan 2027" in card["note"]
    conn.close()


def test_open_low275_shows_the_booking_the_evening_before_expiry(market, tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / "labs.db")
    pm.ensure_tables(conn)
    (r,) = pm.simulate("NIFTY", EXPIRY, ENTRY, CODE, _close_series()[:ENTRY], 14.0, settled=False, books=["low275"])
    conn.execute("INSERT INTO portfolio_mgmt_open (und, expiry, book, entry_date, status, code, lots, qty, call_strike, put_strike, "
                 "call_in, put_in, credit, spot0, sigma, vix) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 ("NIFTY", EXPIRY, "low275", ENTRY, r["status"], CODE, r["lots"], r["qty"], r["call_strike"], r["put_strike"],
                  r["call_in"], r["put_in"], r["credit"], r["spot0"], r["sigma"], r["vix"]))
    _with_mid_day(monkeypatch, 0.01)
    pm._check_booking(conn, datetime(2026, 6, 1, 15, 30))
    assert pm.open_rows(conn, "low275", now=datetime(2026, 6, 1, 15, 30))[0]["booked_on"] is None
    pm._check_booking(conn, datetime(2026, 6, 1, 15, 40))
    (o,) = pm.open_rows(conn, "low275", now=datetime(2026, 6, 1, 15, 40))
    assert o["booked_on"] == "2026-06-01" and o["call_out"] > 0
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / "templates")), autoescape=True)
    assert "profit booked 2026-06-01" in env.get_template("_portfolio_mgmt.html").render(portfolio_mgmt_stats=pm.tab_stats(conn, book="low275"))
    conn.close()


def _render(stats):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / "templates")), autoescape=True)
    return env.get_template("_portfolio_mgmt.html").render(portfolio_mgmt_stats=stats)


def _row(expiry, net, period="backfill", status="closed", und="NIFTY", book="low"):
    return {"und": und, "expiry": expiry, "book": book, "entry_date": expiry, "status": status, "period": period, "net_rs": net,
            "reason": "gate" if status == "skipped" else None, "call_strike": 1, "put_strike": 1, "call_in": 1, "put_in": 1,
            "call_wing": 1, "put_wing": 1, "call_wing_in": 1, "put_wing_in": 1, "credit": 1, "settle": 0, "close_exit": 1}


CAP_ROWS = [_row("2026-06-30", 1000.4), _row("2026-07-02", -300.3, und="SENSEX"),          # one week over two months
            _row("2026-08-04", None, status="skipped"), _row("2026-09-01", -5000.0),
            _row("2026-12-01", 200.0), _row("2026-12-08", 50.0, "forward"), _row("2027-01-05", 70.0, "forward")]


def test_capital_table_adds_up_to_the_summary():
    c, s = pm.capital_table(CAP_ROWS), pm.summary(CAP_ROWS)
    assert c["start"] == pm.CAPITAL and c["now"] == pytest.approx(pm.CAPITAL + s["net_rs"])
    assert sum(m["net_rs"] for m in c["months"]) == pytest.approx(s["net_rs"]) and c["pct"] == pytest.approx(s["pct_capital"])
    assert sum(m["fund_rs"] for m in c["months"]) == pytest.approx(s["fund_rs"]) and c["now_fund"] == pytest.approx(c["now"] + s["fund_rs"])
    assert c["replayed_rs"] + c["forward_rs"] == pytest.approx(s["net_rs"]) and c["forward_rs"] == pytest.approx(120.0)
    m = {x["month"]: x for x in c["months"]}
    assert list(m) == ["Jun 2026", "Jul 2026", "Aug 2026", "Sep 2026", "Oct 2026", "Nov 2026", "Dec 2026", "Jan 2027"]
    assert [x["kind"] for x in c["months"]] == ["replayed", "replayed", "none", "replayed", "none", "none", "mixed", "forward"]
    assert m["Jun 2026"]["fund_rs"] == pytest.approx(pm.FUND_WEEK) and m["Jul 2026"]["fund_rs"] == 0   # the week counts once
    assert (m["Dec 2026"]["replayed_rs"], m["Dec 2026"]["forward_rs"]) == (200.0, 50.0)
    assert m["Aug 2026"]["capital"] == m["Jul 2026"]["capital"] and c["months"][-1]["capital"] == pytest.approx(c["now"])


def test_capital_table_without_trades():
    c = pm.capital_table([_row("2026-08-04", None, status="skipped")])
    assert c["months"] == [] and c["now"] == c["now_fund"] == pm.CAPITAL


@pytest.mark.parametrize("book", list(pm.BOOKS))
def test_capital_table_on_the_page_ignores_the_date_filter(tmp_path, book):
    conn = sqlite3.connect(tmp_path / "labs.db")
    pm.ensure_tables(conn)
    pm._persist(conn, [{c: {**r, "book": b}.get(c) for c in pm.COLUMNS} for r in CAP_ROWS for b in pm.BOOKS])
    whole = pm.tab_stats(conn, book=book)
    some = pm.tab_stats(conn, " AND trade_date >= ?", ("2026-12-01",), book=book)
    assert some["books"][book]["capital_table"] == whole["books"][book]["capital_table"]
    assert some["books"][book]["all"]["events"] == 3 and whole["books"][book]["all"]["events"] == 6
    html, cut = _render(whole), _render(some)
    for h in (html, cut):
        assert h.index("Capital, month by month") < h.index("Results by period") < h.index("&middot; events")
        assert "&#8377;9,996,020" in h and "-&#8377;3,980" in h and "part back-filled, part forward" in h
    assert "will not match the filtered figures" in cut and "will not match the filtered figures" not in html
    conn.close()
