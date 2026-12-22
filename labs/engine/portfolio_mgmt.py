"""Portfolio Management: three Rs 1 Cr NIFTY + SENSEX option-selling paper books (Low / Mid / High).

Paper only. This module never calls a broker order API.

From the alphaIMB range-bound structures study (research/experiments/2026-11-21_capped_option_selling,
farotm_neutral.py, farotm_neutral_portfolio.py, farotm_liquidity_neutral.py, 2026-12-04, asked by Vipin). Each book
was the top pick of its risk bucket on NIFTY 2019-22 and was then checked on NIFTY 2023-26 and on SENSEX.

  events   every NIFTY weekly expiry (Tuesday) and every SENSEX weekly expiry (Thursday)
  entry    15:25 on the second session before the expiry day: sell at the bid, buy at the ask
  d        sigma x sqrt 2, sigma = sd of the index's last 20 daily log returns ending at the close before entry
  books    low   sell the call nearest spot x (1 + 2.5 d) and the put nearest spot x (1 - 2.5 d); 30 lots a leg
           mid   sell the ATM call and put (strike nearest spot); 30 lots a leg
           high  iron condor: sell spot x (1 +- 2 d), buy spot x (1 +- 4 d); 140 lots NIFTY, 147 lots SENSEX
  gates    no trade if India VIX closed >= 25 on the day before entry, or a Union Budget / Lok Sabha result falls
           between entry and expiry
  exit     none: every leg settles at intrinsic on the expiry day's official close (STT on an in-the-money leg)
  capital  Rs 1 Cr per book (NIFTY and SENSEX positions do not overlap in time since Sep 2025); Rs 90 L of it is
           assumed in a pledged liquid fund at 6.5% = Rs 11,250 a week, shown separately, not in the P&L.

Rows say where they come from (`period`):
  backtest  entries 4 Dec 2025 - 31 May 2026: research prices (NIFTY: NSE daily close - 0.25 a leg; SENSEX:
            NiftyTrader 15:25 last price - 0.5 a leg), shipped in seeds/portfolio_mgmt_backtest.csv
  backfill  entries 1 Jun 2026 - 3 Dec 2026: replayed on the labs bid/ask archive after the fact
  forward   entries from 4 Dec 2026: recorded by the paper loop after each expiry

A position held now is in portfolio_mgmt_open from the evening of its entry day (record_open). It is display only:
it never enters the P&L, and the settled event replaces it.
"""
from __future__ import annotations

import math
import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from labs.engine import expiry_strangle_tracker as es
from labs.engine import expiry_strangle_n2 as n2

STRATEGY_VERSION = "portfolio_mgmt_v1"
N_SESSIONS = 2
CAPITAL = 1e7
FUND_WEEK = 9e6 * 0.065 / 52
BACKFILL_FROM = "2025-12-04"           # one year of history
BIDASK_FROM = "2026-06-01"
FORWARD_FROM = "2026-12-04"
TARGET_TOL = 0.005
STT_EXERCISE = 0.00125
VIX_TOKEN = 264969                     # NSE:INDIA VIX
VIX_GATE = 25.0
EVENTS = ["2026-02-01", "2027-02-01", "2029-05-31"]   # Union Budgets (and a placeholder for the next Lok Sabha result)
# NSE / BSE weekday trading holidays, only used to tell which session is two before an expiry that has not come yet
# (settled events use the real calendar). 2026 = NSE's published list; add 2027 when NSE publishes it.
HOLIDAYS = {"2026-12-25", "2027-01-26"}
SEED = Path(__file__).resolve().parent / "seeds" / "portfolio_mgmt_backtest.csv"
BOOKS = {
    "low": {"label": "Low", "title": "Low · 2.5σ strangle", "legs": [("C", 2.5, -1), ("P", -2.5, -1)],
            "lots": {"NIFTY": 30, "SENSEX": 30}},
    "mid": {"label": "Mid", "title": "Mid · ATM straddle", "legs": [("C", 0.0, -1), ("P", 0.0, -1)],
            "lots": {"NIFTY": 30, "SENSEX": 30}},
    "high": {"label": "High", "title": "High · 2σ / 4σ iron condor",
             "legs": [("C", 2.0, -1), ("P", -2.0, -1), ("C", 4.0, 1), ("P", -4.0, 1)],
             "lots": {"NIFTY": 140, "SENSEX": 147}},
}
UNDS = ("NIFTY", "SENSEX")
SOURCES = {"backtest": "research prices: NIFTY NSE daily close - 0.25 a leg, SENSEX NiftyTrader 15:25 price - 0.5 a leg",
           "backfill": "labs bid/ask archive (15:25: sell at bid, buy at ask), replayed after the fact",
           "forward": "labs bid/ask archive, paper loop"}

COLUMNS = ["und", "expiry", "book", "entry_date", "status", "reason", "period", "source", "spot0", "sigma", "vix",
           "lots", "qty", "call_strike", "put_strike", "call_wing", "put_wing", "call_in", "put_in", "call_wing_in",
           "put_wing_in", "credit", "close_exit", "settle", "gross_rs", "charges_rs", "net_rs", "strategy_version",
           "updated_at"]


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        f"""CREATE TABLE IF NOT EXISTS portfolio_mgmt_events (
            und TEXT NOT NULL, expiry TEXT NOT NULL, book TEXT NOT NULL, entry_date TEXT, status TEXT NOT NULL,
            reason TEXT, period TEXT, source TEXT, spot0 REAL, sigma REAL, vix REAL, lots INTEGER, qty INTEGER,
            call_strike REAL, put_strike REAL, call_wing REAL, put_wing REAL, call_in REAL, put_in REAL,
            call_wing_in REAL, put_wing_in REAL, credit REAL, close_exit REAL, settle REAL, gross_rs REAL,
            charges_rs REAL, net_rs REAL, strategy_version TEXT, updated_at TEXT,
            PRIMARY KEY (und, expiry, book));
        CREATE TABLE IF NOT EXISTS portfolio_mgmt_open (
            und TEXT NOT NULL, expiry TEXT NOT NULL, book TEXT NOT NULL, entry_date TEXT NOT NULL, status TEXT NOT NULL,
            reason TEXT, spot0 REAL, sigma REAL, vix REAL, lots INTEGER, qty INTEGER, call_strike REAL, put_strike REAL,
            call_wing REAL, put_wing REAL, call_in REAL, put_in REAL, call_wing_in REAL, put_wing_in REAL, credit REAL,
            updated_at TEXT, PRIMARY KEY (und, expiry, book));
        CREATE TABLE IF NOT EXISTS portfolio_mgmt_vix (trade_date TEXT PRIMARY KEY, close REAL NOT NULL, fetched_at TEXT);""")
    conn.commit()


def load_seed(conn: sqlite3.Connection) -> int:
    if not SEED.exists():
        return 0
    s = pd.read_csv(SEED, dtype={"expiry": str, "entry_date": str})
    s = s.astype(object).where(s.notna(), None)
    before = conn.total_changes
    conn.executemany(f"INSERT OR IGNORE INTO portfolio_mgmt_events ({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})",
                     [tuple(r.get(c) for c in COLUMNS) for r in s.to_dict("records")])
    conn.commit()
    return conn.total_changes - before


def _persist(conn: sqlite3.Connection, rows: list[dict]) -> None:
    stamp = datetime.now(es.IST).isoformat(timespec="seconds")
    conn.executemany(f"INSERT OR REPLACE INTO portfolio_mgmt_events ({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})",
                     [tuple({**r, "updated_at": stamp}.get(c) for c in COLUMNS) for r in rows])
    conn.commit()


def update_vix(conn: sqlite3.Connection, kite, today: date) -> int:
    last = conn.execute("SELECT MAX(trade_date) FROM portfolio_mgmt_vix").fetchone()[0]
    frm = date.fromisoformat(last) - timedelta(days=7) if last else date.fromisoformat("2026-05-01")
    rows = kite.historical_data(VIX_TOKEN, datetime.combine(frm, time(0, 0)), datetime.combine(today, time(23, 59)), "day")
    now = datetime.now(es.IST).replace(tzinfo=None)
    stamp = now.isoformat(timespec="seconds")
    out = [(pd.Timestamp(c["date"]).date().isoformat(), float(c["close"]), stamp) for c in rows
           if pd.Timestamp(c["date"]).date() < now.date() or now.time() >= time(15, 35)]
    conn.executemany("INSERT OR REPLACE INTO portfolio_mgmt_vix (trade_date, close, fetched_at) VALUES (?,?,?)", out)
    conn.commit()
    return len(out)


def vix_before(conn: sqlite3.Connection, entry: str) -> float | None:
    r = conn.execute("SELECT close FROM portfolio_mgmt_vix WHERE trade_date < ? ORDER BY trade_date DESC LIMIT 1",
                     (entry,)).fetchone()
    return float(r[0]) if r else None


def gate(vix: float | None, entry: str, expiry: str) -> str | None:
    if vix is not None and vix >= VIX_GATE:
        return f"gate: India VIX {vix:.1f} >= {VIX_GATE:.0f}"
    hit = [d for d in EVENTS if entry <= d <= expiry]
    return f"gate: Budget / election day {hit[0]} inside the hold" if hit else None


def _codes(und: str, day: str) -> list[str]:
    try:
        f = es.load_options_frame(und, day, live_root=es.SHARED_LIVE_DIR, archive_root=es.SHARED_ARCHIVE_DIR,
                                  columns=["expiry"])
    except Exception:                                                 # noqa: BLE001
        return []
    return sorted({str(c).strip().upper() for c in f["expiry"].dropna().unique()})


def events(und: str, start: str, end: str, close: pd.Series) -> list[tuple[str, str]]:
    """(expiry day, contract code) for one index: the 2-session book's scan (expiry_strangle_n2.events), for
    either index - a holiday-dated contract expires the session before; a day missing from the archive is
    found from its entry day's file."""
    out = {e: code for e, _prev, code in es.events(und, start, end)}
    have = set(es.sessions(und, start, end))
    cal = list(close.index)
    for i, day in enumerate(cal[:-1]):
        if not (start <= day <= end) or day in out or day not in have:
            continue
        gap = [date.fromisoformat(day) + timedelta(days=j)
               for j in range(1, (date.fromisoformat(cal[i + 1]) - date.fromisoformat(day)).days)]
        holidays = {x.isoformat() for x in gap if x.weekday() < 5}
        if holidays:
            hit = [c for c in _codes(und, day) if (x := es.expiry_date_of(c, und)) is not None and x.isoformat() in holidays]
            if hit:
                out[day] = hit[0]
    for day in cal:
        if not (start <= day <= end) or day in have or day in out or date.fromisoformat(day).weekday() >= 5:
            continue
        entry = n2.entry_day(close, day)
        if entry is None or entry not in have:
            continue
        hit = [c for c in _codes(und, entry) if (x := es.expiry_date_of(c, und)) is not None and x.isoformat() == day]
        if hit:
            out[day] = hit[0]
    return sorted(out.items())


def _period(entry: str) -> str:
    return "forward" if entry >= FORWARD_FROM else "backfill"


def _leg_charges(und: str, side: int, px: float, intr: float, qty: int) -> float:
    sold, bought = (px, intr) if side < 0 else (intr, px)
    return es._charges(und, sold, bought, qty) + STT_EXERCISE * intr * qty


def simulate(und: str, expiry: str, entry: str, code: str, close: pd.Series, vix: float | None,
             *, settled: bool = True) -> list[dict]:
    """The three books for one event of one index, on the bid/ask archive. `settled=False`: the entry only
    (status "open"), for a position whose expiry has not come yet."""
    lot = es.lot_size(und)
    per = _period(entry)
    sig = es.sigma_before(close, entry)
    base = {"und": und, "expiry": expiry, "entry_date": entry, "period": per, "source": SOURCES[per], "sigma": sig,
            "vix": vix, "strategy_version": STRATEGY_VERSION}

    def skip_all(reason, **more):
        return [{**base, "book": b, "status": "skipped", "reason": reason, "lots": cfg["lots"][und],
                 "qty": cfg["lots"][und] * lot, **more} for b, cfg in BOOKS.items()]

    g = gate(vix, entry, expiry)
    if g:
        return skip_all(g)
    if not np.isfinite(sig):
        return skip_all("no sigma (too few daily closes)")
    try:
        g0 = es._grid(es.frame(und, entry), code)
    except es.StrangleInputError as exc:
        return skip_all(f"no quotes on the entry day ({exc})")
    t_entry = pd.Timestamp(datetime.combine(date.fromisoformat(entry), es.ENTRY_TIME))
    sp = g0["spot"].index
    near = sp[(sp <= t_entry) & (sp >= t_entry - pd.Timedelta(minutes=es.ENTRY_WAIT_MIN))]
    if not len(near):
        return skip_all("no snapshot near 15:25 on the entry day")
    m0 = near[-1]
    spot0 = float(g0["spot"].loc[m0])
    close_exit = float(close.get(expiry, np.nan))
    if settled and not np.isfinite(close_exit):
        return skip_all("no official close on the expiry day", spot0=spot0)
    d = math.sqrt(N_SESSIONS) * sig
    rows = []
    for book, cfg in BOOKS.items():
        lots = cfg["lots"][und]
        qty = lots * lot
        legs, fail = [], None
        for cp, k, side in cfg["legs"]:
            bid = g0[cp]["bid"].loc[m0] if m0 in g0[cp]["bid"].index else pd.Series(dtype=float)
            ask = g0[cp]["ask"].loc[m0] if m0 in g0[cp]["ask"].index else pd.Series(dtype=float)
            ok = bid[(bid > 0) & (ask.reindex(bid.index) >= bid)].index
            if not len(ok):
                fail = f"no quoted {cp} strikes"
                break
            target = spot0 * (1 + k * d)
            strike = float(ok[np.argmin(np.abs(ok.to_numpy() - target))])
            if abs(strike - target) > TARGET_TOL * spot0:
                fail = f"no quoted {'call' if cp == 'C' else 'put'} within 0.5% of the {abs(k):g} d target"
                break
            px = float(bid[strike]) if side < 0 else float(ask[strike])
            legs.append((cp, k, side, strike, px))
        if fail is None and len({(c, s) for c, _, _, s, _ in legs}) < len(legs):
            fail = "two legs landed on the same strike"
        if fail:
            rows.append({**base, "book": book, "status": "skipped", "reason": fail, "spot0": spot0, "lots": lots, "qty": qty})
            continue
        credit = settle = gross = charges = 0.0
        r = {**base, "book": book, "status": "closed", "reason": None, "spot0": spot0, "lots": lots, "qty": qty,
             "close_exit": close_exit}
        if not settled:
            r.update(status="open", close_exit=None)
        for cp, k, side, strike, px in legs:
            name = ("call" if cp == "C" else "put") + ("_wing" if side > 0 else "")
            r[name if side > 0 else f"{name}_strike"] = strike      # call_strike / put_strike / call_wing / put_wing
            r[f"{name}_in"] = px
            credit += -side * px
            if not settled:
                continue
            intr = max(close_exit - strike, 0.0) if cp == "C" else max(strike - close_exit, 0.0)
            settle += -side * intr
            gross += -side * (px - intr) * qty
            charges += _leg_charges(und, side, px, intr, qty)
        r["credit"] = credit
        if settled:
            r.update(settle=settle, gross_rs=gross, charges_rs=charges, net_rs=gross - charges)
        rows.append(r)
    return rows


# ----------------------------------------------------------- open positions ---
def _trading_day_before(day: date) -> date:
    day -= timedelta(days=1)
    while day.weekday() >= 5 or day.isoformat() in HOLIDAYS:
        day -= timedelta(days=1)
    return day


def expiry_entered_on(und: str, day: str) -> tuple[str, str] | None:
    """(expiry day, contract code) of the contract whose entry session is `day`, from the codes quoted that day."""
    for code in _codes(und, day):
        e = es.expiry_date_of(code, und)
        if e is None:
            continue
        if e.weekday() >= 5 or e.isoformat() in HOLIDAYS:                 # it expires the session before
            e = _trading_day_before(e)
        entry = e
        for _ in range(N_SESSIONS):
            entry = _trading_day_before(entry)
        if entry.isoformat() == day:
            return e.isoformat(), code
    return None


# a settled event of the same index after the entry day has replaced the open row
_OPEN_SQL = ("FROM portfolio_mgmt_open WHERE NOT EXISTS (SELECT 1 FROM portfolio_mgmt_events e "
             "WHERE e.und = portfolio_mgmt_open.und AND e.expiry > portfolio_mgmt_open.entry_date)")


def record_open(conn: sqlite3.Connection, *, now: datetime) -> dict:
    """Store the entry of every position held now (entry day over, expiry not settled yet). Display only."""
    ensure_tables(conn)
    conn.execute(f"DELETE FROM portfolio_mgmt_open WHERE rowid NOT IN (SELECT portfolio_mgmt_open.rowid {_OPEN_SQL})")
    conn.commit()
    known = {(r[0], r[1]) for r in conn.execute("SELECT DISTINCT und, entry_date FROM portfolio_mgmt_open")}
    have_vix = {r[0] for r in conn.execute("SELECT trade_date FROM portfolio_mgmt_vix")}
    today, done, waiting = now.date().isoformat(), [], []
    for und in UNDS:
        close = es.closes(conn, und)
        last = conn.execute("SELECT MAX(expiry) FROM portfolio_mgmt_events WHERE und=?", (und,)).fetchone()[0] or ""
        days = es.sessions(und, (now.date() - timedelta(days=12)).isoformat(), today)
        for prev, day in list(zip(days, days[1:]))[-4:]:
            if day < last or day < FORWARD_FROM or (und, day) in known or (day == today and now.time() < time(15, 35)):
                continue
            hit = expiry_entered_on(und, day)
            if hit is None or hit[0] <= last:
                continue
            if prev not in close.index or prev not in have_vix or not np.isfinite(es.sigma_before(close, day)):
                waiting.append(f"{und} {hit[0]}")                         # the closes are not in yet
                continue
            rows = simulate(und, hit[0], day, hit[1], close, vix_before(conn, day), settled=False)
            if not any(r["status"] == "open" or str(r["reason"]).startswith("gate") for r in rows):
                waiting.append(f"{und} {hit[0]}: {rows[0]['reason']}")    # quotes not readable yet: try again
                continue
            cols = [c for c in COLUMNS if c not in ("period", "source", "close_exit", "settle", "gross_rs", "charges_rs",
                                                    "net_rs", "strategy_version")]
            stamp = now.isoformat(timespec="seconds")
            conn.executemany(f"INSERT OR REPLACE INTO portfolio_mgmt_open ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                             [tuple({**r, "updated_at": stamp}.get(c) for c in cols) for r in rows])
            conn.commit()
            done.append(f"{und} {hit[0]}")
    return {"done": done, "waiting": waiting}


def open_rows(conn: sqlite3.Connection, book: str, now: datetime | None = None) -> list[dict]:
    """The positions of one book held now, nearest expiry first."""
    now = (now or datetime.now(es.IST)).replace(tzinfo=None)
    cur = conn.execute(f"SELECT * {_OPEN_SQL} AND book=? ORDER BY expiry, und", (book,))
    cols = [c[0] for c in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in rows:
        r["over"] = (r["expiry"], time(15, 30)) <= (now.date().isoformat(), now.time())
        r["premium_rs"] = r["credit"] * r["qty"] if r["status"] == "open" else None
    return rows


def run_backfill(conn: sqlite3.Connection, *, end_date: str, now: datetime, limit: int = 8, kite=None) -> dict:
    """Seed the backtest rows, then replay up to `limit` bid/ask events not yet recorded, oldest first.
    Daily index closes come from the 2-sigma book's expiry_strangle_closes; India VIX is kept here."""
    ensure_tables(conn)
    seeded = load_seed(conn)
    vix_error = None
    if kite:
        try:
            update_vix(conn, kite, now.date())
        except Exception as exc:                                      # noqa: BLE001 - stored VIX may be enough
            vix_error = f"{type(exc).__name__}: {exc}"[:200]
    done_keys = {(r[0], r[1]) for r in conn.execute("SELECT DISTINCT und, expiry FROM portfolio_mgmt_events")}  # Row-safe
    have_vix = {r[0] for r in conn.execute("SELECT trade_date FROM portfolio_mgmt_vix")}
    todo, waiting = [], []
    start = (date.fromisoformat(BIDASK_FROM) + timedelta(days=1)).isoformat()
    for und in UNDS:
        close = es.closes(conn, und)
        for expiry, code in events(und, start, end_date, close):
            if (und, expiry) in done_keys:
                continue
            if expiry == now.date().isoformat() and now.time() < time(15, 35):
                continue
            entry = n2.entry_day(close, expiry)
            if entry is None or entry < BIDASK_FROM:
                continue
            prev = [x for x in close.index if x < entry]
            if expiry not in close.index or not np.isfinite(es.sigma_before(close, entry)) or not prev or prev[-1] not in have_vix:
                waiting.append(f"{und} {expiry}")
                continue
            todo.append((expiry, und, entry, code))
    done, errors = [], {}
    for expiry, und, entry, code in sorted(todo)[:max(1, int(limit))]:
        try:
            _persist(conn, simulate(und, expiry, entry, code, es.closes(conn, und), vix_before(conn, entry)))
            done.append(f"{und} {expiry}")
        except Exception as exc:                                      # noqa: BLE001
            errors[f"{und} {expiry}"] = f"{type(exc).__name__}: {exc}"
            break
    if vix_error and waiting:
        errors.setdefault("vix", vix_error)
    try:
        opened = record_open(conn, now=now)
    except Exception as exc:                                          # noqa: BLE001 - display only, never blocks a book
        opened = {"done": [], "error": f"{type(exc).__name__}: {exc}"[:200]}
    return {"seeded": seeded, "done": done, "errors": errors, "waiting": waiting, "open": opened,
            "remaining": max(0, len(todo) - len(done))}


# ---------------------------------------------------------------- dashboard ---
def weekly(rows: list[dict]) -> list[dict]:
    """Net Rs per expiry week (both indices), closed rows only, oldest first."""
    by = {}
    for r in rows:
        if r["status"] == "closed":
            by[r["expiry"]] = by.get(r["expiry"], 0.0) + float(r["net_rs"] or 0)
    return [{"trade_date": d, "net": n} for d, n in sorted(by.items())]


def summary(rows: list[dict]) -> dict:
    closed = [r for r in rows if r["status"] == "closed"]
    out = {"events": len(closed), "skipped": len(rows) - len(closed)}
    if not closed:
        return out
    wk = {}
    for r in closed:
        w = date.fromisoformat(r["expiry"]).isocalendar()[:2]
        wk[w] = wk.get(w, 0.0) + float(r["net_rs"])
    vals = np.array(list(wk.values()))
    eq = np.cumsum([wk[k] for k in sorted(wk)])
    worst = min(closed, key=lambda r: float(r["net_rs"]))
    out.update({"net_rs": float(vals.sum()), "weeks": len(vals), "up_weeks": int((vals > 0).sum()),
                "nifty_rs": sum(float(r["net_rs"]) for r in closed if r["und"] == "NIFTY"),
                "sensex_rs": sum(float(r["net_rs"]) for r in closed if r["und"] == "SENSEX"),
                "worst_week_rs": float(vals.min()), "max_dd_rs": float((eq - np.maximum.accumulate(eq)).min()),
                "worst_event": f"{worst['und']} {worst['expiry']}", "worst_event_rs": float(worst["net_rs"]),
                "pct_capital": float(vals.sum() / CAPITAL * 100), "fund_rs": FUND_WEEK * len(vals)})
    return out


def tab_stats(conn: sqlite3.Connection, date_clause: str = "", date_params=(), book: str | None = None) -> dict:
    """One book's tab (/labs/live?tab=pm_<book>), or all three when `book` is None."""
    ensure_tables(conn)
    clause = date_clause.replace("trade_date", "expiry")
    picked = [book] if book in BOOKS else list(BOOKS)
    cur = conn.execute(f"SELECT * FROM portfolio_mgmt_events WHERE book IN ({','.join('?' * len(picked))}) {clause} "
                       "ORDER BY expiry DESC, und, book", (*picked, *date_params))
    cols = [c[0] for c in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    books = {}
    for b, cfg in ((b, BOOKS[b]) for b in picked):
        sel = [r for r in rows if r["book"] == b]
        books[b] = {**cfg, **{p: summary([r for r in sel if r["period"] == p]) for p in ("backtest", "backfill", "forward")},
                    "all": summary(sel), "open": open_rows(conn, b)}
    by_event = {}
    for r in rows:
        by_event.setdefault((r["expiry"], r["und"]), {})[r["book"]] = r
    events = [{"expiry": e, "und": u, "entry_date": next(iter(v.values()))["entry_date"],
               "period": next(iter(v.values()))["period"], **{b: v.get(b) for b in picked}}
              for (e, u), v in sorted(by_event.items(), reverse=True)]
    return {"books": books, "book": book if book in BOOKS else None, "events": events, "sources": SOURCES, "forward_from": FORWARD_FROM,
            "bidask_from": BIDASK_FROM, "backfill_from": BACKFILL_FROM, "fund_week": FUND_WEEK, "capital": CAPITAL}
