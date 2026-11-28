"""Far-OTM NIFTY strangle held for two sessions: paper books n2_k3 and n2_k35.

Paper only. This module never calls a broker order API.

From the alphaIMB distance x days study (research/experiments/2026-11-21_capped_option_selling, farotm*.py,
2026-11-28, asked by Vipin). Rules, fixed:

  events   every NIFTY weekly expiry (the day the contract really expires)
  entry    15:25 on the second session before the expiry day (Friday for a Tuesday expiry): sell 1 lot of the
           call and 1 lot of the put of the expiring contract, at the bid
  strikes  call nearest spot x (1 + k sigma sqrt 2), put nearest spot x (1 - k sigma sqrt 2), among strikes with a
           bid; k = 3 (n2_k3) or 3.5 (n2_k35); sigma = sd of the last 20 daily log returns ending at the close
           before the entry day (as the 2-sigma book). A strike more than 0.5% of spot from its target -> skipped.
  exit     none before expiry: no stop, no tail rule. Both legs settle at intrinsic on the expiry day's official
           close (a far-out leg normally expires worthless). Charges: the short-option round trip with the buy at
           the intrinsic value, plus STT 0.125% on an in-the-money leg's intrinsic.
  risk     worst_pair = the highest pair ask (call ask + put ask) seen after entry up to 15:25 on expiry day,
           with its multiple of the credit: the mark-to-market a holder would have sat through.

Rows say where they come from (`period` / `source`):
  backtest  expiries from 2025 whose entry was before 1 June 2026: NSE daily bhavcopy closes (the study's own
            prices: close - 0.25 a leg, settled at intrinsic), shipped in seeds/expiry_strangle_n2_backtest.csv.
            No bid/ask and no intraday path exists for them (worst_pair empty).
  backfill  entries from 1 June 2026 to FORWARD_FROM: replayed here on the labs bid/ask archive after the fact.
  forward   entries from FORWARD_FROM on: recorded by the paper loop after each expiry.

Evidence (research, all of it seen - this is description, the forward period is the test): NIFTY 2019-Sep 2026,
2 sessions at 3 sigma +3.19 bps of notional an event, 99% up, worst -127 bps (12 March 2020); at 3.5 sigma
+2.32 bps, 99% up, worst -37 bps. Small put hedges were tested and cost more profit than they saved.
"""
from __future__ import annotations

import math
import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from labs.engine import expiry_strangle_tracker as es

STRATEGY_VERSION = "expiry_strangle_n2_v1"
UND = "NIFTY"
N_SESSIONS = 2
VARIANTS = {"n2_k3": 3.0, "n2_k35": 3.5}
BIDASK_FROM = "2026-06-01"             # entries from here on are priced on the bid/ask archive
FORWARD_FROM = "2026-11-30"            # entries from here on are the forward period
TARGET_TOL = 0.005                     # chosen strike within 0.5% of spot of its target
STT_EXERCISE = 0.00125
SEED = Path(__file__).resolve().parent / "seeds" / "expiry_strangle_n2_backtest.csv"
SOURCES = {"backtest": "NSE daily close (bhavcopy), close - 0.25 a leg",
           "backfill": "labs bid/ask archive, replayed after the fact",
           "forward": "labs bid/ask archive, paper loop"}

COLUMNS = ["und", "expiry", "variant", "k", "n_sessions", "entry_date", "status", "reason", "period", "source",
           "spot0", "sigma", "call_strike", "put_strike", "call_in", "put_in", "credit", "entry_minute", "close_exit",
           "call_out", "put_out", "buyback", "worst_pair", "worst_multiple", "worst_minute", "qty", "notional_rs",
           "margin_rs", "gross_rs", "charges_rs", "net_rs", "net_bps", "strategy_version", "updated_at"]


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS expiry_strangle_n2_events (
            und TEXT NOT NULL, expiry TEXT NOT NULL, variant TEXT NOT NULL, k REAL, n_sessions INTEGER,
            entry_date TEXT, status TEXT NOT NULL, reason TEXT, period TEXT, source TEXT,
            spot0 REAL, sigma REAL, call_strike REAL, put_strike REAL, call_in REAL, put_in REAL, credit REAL,
            entry_minute TEXT, close_exit REAL, call_out REAL, put_out REAL, buyback REAL,
            worst_pair REAL, worst_multiple REAL, worst_minute TEXT, qty INTEGER, notional_rs REAL, margin_rs REAL,
            gross_rs REAL, charges_rs REAL, net_rs REAL, net_bps REAL, strategy_version TEXT, updated_at TEXT,
            PRIMARY KEY (und, expiry, variant))""")
    conn.commit()


def load_seed(conn: sqlite3.Connection) -> int:
    """The backtest rows (NSE daily closes), once: rows already stored are left alone."""
    if not SEED.exists():
        return 0
    s = pd.read_csv(SEED, dtype={"expiry": str, "entry_date": str})
    s = s.astype(object).where(s.notna(), None)
    rows = [{c: r.get(c) for c in COLUMNS} for r in s.to_dict("records")]
    before = conn.total_changes
    conn.executemany(f"INSERT OR IGNORE INTO expiry_strangle_n2_events ({','.join(COLUMNS)}) "
                     f"VALUES ({','.join('?' * len(COLUMNS))})", [tuple(r[c] for c in COLUMNS) for r in rows])
    conn.commit()
    return conn.total_changes - before


def _persist(conn: sqlite3.Connection, rows: list[dict]) -> None:
    stamp = datetime.now(es.IST).isoformat(timespec="seconds")
    conn.executemany(f"INSERT OR REPLACE INTO expiry_strangle_n2_events ({','.join(COLUMNS)}) "
                     f"VALUES ({','.join('?' * len(COLUMNS))})",
                     [tuple({**r, "updated_at": stamp}.get(c) for c in COLUMNS) for r in rows])
    conn.commit()


def entry_day(close: pd.Series, expiry: str) -> str | None:
    """The second trading session before `expiry` (the daily-close calendar)."""
    before = [d for d in close.index if d < expiry]
    return before[-N_SESSIONS] if len(before) >= N_SESSIONS else None


def _codes(day: str) -> list[str]:
    try:
        f = es.load_options_frame(UND, day, live_root=es.SHARED_LIVE_DIR, archive_root=es.SHARED_ARCHIVE_DIR,
                                  columns=["expiry"])
    except Exception:                                                 # noqa: BLE001
        return []
    return sorted({str(c).strip().upper() for c in f["expiry"].dropna().unique()})


def events(start: str, end: str, close: pd.Series) -> list[tuple[str, str]]:
    """(expiry day, contract code). The 2-sigma book's scan finds an expiry from its own day's file. Added here: a
    contract whose coded expiry falls on a holiday (expires the session before), and a trading day with no file at
    all (the archive missed it), found from its entry day's file - settlement only needs the official close."""
    out = {e: code for e, _prev, code in es.events(UND, start, end)}
    have = set(es.sessions(UND, start, end))
    cal = list(close.index)
    # a contract whose expiry date is a holiday expires the session before (e.g. 26NOV: Tue 24 Nov 2026 was a
    # holiday, it expired Mon 23 Nov); only days followed by a skipped weekday are checked
    for i, day in enumerate(cal[:-1]):
        if not (start <= day <= end) or day in out or day not in have:
            continue
        gap = [date.fromisoformat(day) + timedelta(days=j) for j in range(1, (date.fromisoformat(cal[i + 1]) - date.fromisoformat(day)).days)]
        holidays = {d.isoformat() for d in gap if d.weekday() < 5}
        if not holidays:
            continue
        hit = [c for c in _codes(day) if (d := es.expiry_date_of(c, UND)) is not None and d.isoformat() in holidays]
        if hit:
            out[day] = hit[0]
    for day in cal:
        if not (start <= day <= end) or day in have or day in out or date.fromisoformat(day).weekday() >= 5:
            continue
        entry = entry_day(close, day)
        if entry is None or entry not in have:
            continue
        hit = [c for c in _codes(entry) if (d := es.expiry_date_of(c, UND)) is not None and d.isoformat() == day]
        if hit:
            out[day] = hit[0]
    return sorted(out.items())


def _period(entry: str) -> str:
    return "forward" if entry >= FORWARD_FROM else "backfill"


def simulate(expiry: str, entry: str, code: str, close: pd.Series) -> list[dict]:
    """Both variants of one event, on the bid/ask archive."""
    qty = es.lot_size(UND)
    per = _period(entry)
    base = {"und": UND, "expiry": expiry, "entry_date": entry, "n_sessions": N_SESSIONS, "qty": qty,
            "period": per, "source": SOURCES[per], "strategy_version": STRATEGY_VERSION}
    sig = es.sigma_before(close, entry)
    close_exit = float(close.get(expiry, np.nan))
    rows = []

    def skip(reason, **more):
        for v, k in VARIANTS.items():
            rows.append({**base, "variant": v, "k": k, "status": "skipped", "reason": reason, "sigma": sig, **more})
        return rows

    if not np.isfinite(sig):
        return skip("no sigma (too few daily closes)")
    try:
        g0 = es._grid(es.frame(UND, entry), code)
    except es.StrangleInputError as exc:
        return skip(f"no quotes on the entry day ({exc})")
    t_entry = pd.Timestamp(datetime.combine(date.fromisoformat(entry), es.ENTRY_TIME))
    t_exit = pd.Timestamp(datetime.combine(date.fromisoformat(expiry), es.EXIT_TIME))
    sp = g0["spot"].index
    near = sp[(sp <= t_entry) & (sp >= t_entry - pd.Timedelta(minutes=es.ENTRY_WAIT_MIN))]
    if not len(near):
        return skip("no snapshot near 15:25 on the entry day")
    m0 = near[-1]
    spot0 = float(g0["spot"].loc[m0])
    # the hold: every later session up to 15:25 on expiry day, pair asks minute by minute (missing days skipped)
    later = [d for d in close.index if entry < d <= expiry]
    hold, missing = [], []
    for d in later:
        try:
            hold.append(es._grid(es.frame(UND, d), code))
        except es.StrangleInputError:
            missing.append(d)
    dist = math.sqrt(N_SESSIONS) * sig
    for variant, k in VARIANTS.items():
        legs = {}
        for cp, target in (("C", spot0 * (1 + k * dist)), ("P", spot0 * (1 - k * dist))):
            bid = g0[cp]["bid"].loc[m0] if m0 in g0[cp]["bid"].index else pd.Series(dtype=float)
            ask = g0[cp]["ask"].loc[m0] if m0 in g0[cp]["ask"].index else pd.Series(dtype=float)
            ok = bid[(bid > 0) & (ask.reindex(bid.index) >= bid)].index
            if not len(ok):
                break
            strike = float(ok[np.argmin(np.abs(ok.to_numpy() - target))])
            if abs(strike - target) > TARGET_TOL * spot0:
                break
            legs[cp] = {"strike": strike, "bid": float(bid[strike])}
        if len(legs) < 2:
            rows.append({**base, "variant": variant, "k": k, "status": "skipped", "sigma": sig, "spot0": spot0,
                         "reason": "no quoted strike within 0.5% of the target on one side"})
            continue
        if not np.isfinite(close_exit):
            rows.append({**base, "variant": variant, "k": k, "status": "skipped", "sigma": sig, "spot0": spot0,
                         "reason": "no official close on the expiry day"})
            continue
        credit = legs["C"]["bid"] + legs["P"]["bid"]
        worst, worst_at = None, None
        for g in hold:
            parts = []
            for cp in ("C", "P"):
                a = g[cp]["ask"][legs[cp]["strike"]] if legs[cp]["strike"] in g[cp]["ask"].columns else pd.Series(dtype=float)
                parts.append(a.where(a > 0))
            idx = g["spot"].index[g["spot"].index <= t_exit]
            pair = (parts[0].reindex(idx).ffill() + parts[1].reindex(idx).ffill()).dropna()
            if len(pair) and (worst is None or pair.max() > worst):
                worst, worst_at = float(pair.max()), pair.idxmax()
        out = {"C": max(close_exit - legs["C"]["strike"], 0.0), "P": max(legs["P"]["strike"] - close_exit, 0.0)}
        gross = (credit - out["C"] - out["P"]) * qty
        charges = sum(es._charges(UND, legs[cp]["bid"], out[cp], qty) + STT_EXERCISE * out[cp] * qty for cp in ("C", "P"))
        net = gross - charges
        notional = spot0 * qty
        rows.append({**base, "variant": variant, "k": k, "status": "closed",
                     "reason": (f"no quotes on {', '.join(missing)}: worst pair leaves it out" if missing and hold
                                else "no quotes after entry (worst pair unknown)" if missing else None),
                     "spot0": spot0, "sigma": sig, "call_strike": legs["C"]["strike"], "put_strike": legs["P"]["strike"],
                     "call_in": legs["C"]["bid"], "put_in": legs["P"]["bid"], "credit": credit,
                     "entry_minute": m0.isoformat(), "close_exit": close_exit, "call_out": out["C"], "put_out": out["P"],
                     "buyback": out["C"] + out["P"], "worst_pair": worst,
                     "worst_multiple": worst / credit if worst is not None and credit > 0 else None,
                     "worst_minute": worst_at.isoformat() if worst_at is not None else None,
                     "notional_rs": notional, "margin_rs": notional * es.MARGIN_RATE, "gross_rs": gross,
                     "charges_rs": charges, "net_rs": net, "net_bps": net / notional * 1e4})
    return rows


def run_backfill(conn: sqlite3.Connection, *, end_date: str, now: datetime, limit: int = 8) -> dict:
    """Seed the backtest rows, then replay up to `limit` bid/ask events not yet recorded, oldest first.
    The daily closes are kept by the 2-sigma book (expiry_strangle_closes)."""
    ensure_tables(conn)
    seeded = load_seed(conn)
    done_keys = {e for (e,) in conn.execute("SELECT DISTINCT expiry FROM expiry_strangle_n2_events WHERE und=?", (UND,))}
    close = es.closes(conn, UND)
    todo, waiting = [], []
    start = (date.fromisoformat(BIDASK_FROM) + timedelta(days=1)).isoformat()
    for expiry, code in events(start, end_date, close):
        if expiry in done_keys:
            continue
        if expiry == now.date().isoformat() and now.time() < time(15, 35):
            continue                                                  # the expiry day is not over
        entry = entry_day(close, expiry)
        if entry is None or expiry not in close.index or not np.isfinite(es.sigma_before(close, entry)):
            waiting.append(expiry)                                    # the daily closes are not in yet: later
            continue
        if entry < BIDASK_FROM:
            continue                                                  # a backtest-seed event
        todo.append((expiry, entry, code))
    done, errors = [], {}
    for expiry, entry, code in sorted(todo)[:max(1, int(limit))]:
        try:
            _persist(conn, simulate(expiry, entry, code, close))
            done.append(expiry)
        except Exception as exc:                                      # noqa: BLE001
            errors[expiry] = f"{type(exc).__name__}: {exc}"
            break
    return {"seeded": seeded, "done": done, "errors": errors, "waiting": waiting,
            "remaining": max(0, len(todo) - len(done))}


def _summary(rows: list[dict]) -> dict:
    closed = [r for r in rows if r["status"] == "closed"]
    out = {"events": len(closed), "skipped": len(rows) - len(closed)}
    if not closed:
        return out
    net = np.array([r["net_rs"] for r in closed], dtype=float)
    bps = np.array([r["net_bps"] for r in closed], dtype=float)
    worst = min(closed, key=lambda r: r["net_bps"])
    wm = [r["worst_multiple"] for r in closed if r.get("worst_multiple") is not None]
    out.update({"net_rs": float(net.sum()), "mean_bps": float(bps.mean()), "up": int((net > 0).sum()),
                "win": float((net > 0).mean()),
                "t": float(bps.mean() / (bps.std(ddof=1) / math.sqrt(len(bps)))) if len(bps) > 2 and bps.std(ddof=1) > 0 else None,
                "worst_rs": float(worst["net_rs"]), "worst_bps": float(worst["net_bps"]), "worst_event": worst["expiry"],
                "worst_multiple": float(max(wm)) if wm else None})
    return out


def tab_stats(conn: sqlite3.Connection, date_clause: str = "", date_params=()) -> dict:
    """Books, events (newest first) and labels for the /labs/live?tab=expiry_strangle_n2 tab."""
    ensure_tables(conn)
    clause = date_clause.replace("trade_date", "expiry")
    cur = conn.execute(f"SELECT * FROM expiry_strangle_n2_events WHERE 1=1 {clause} ORDER BY expiry DESC, variant",
                       tuple(date_params))
    cols = [c[0] for c in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    books = {}
    for v, k in VARIANTS.items():
        sel = [r for r in rows if r["variant"] == v]
        books[v] = {"k": k, **{p: _summary([r for r in sel if r["period"] == p]) for p in ("backtest", "backfill", "forward")},
                    "all": _summary(sel)}
    by_event = {}
    for r in rows:
        by_event.setdefault(r["expiry"], {})[r["variant"]] = r
    events = [{"expiry": e, "entry_date": next(iter(v.values()))["entry_date"], "period": next(iter(v.values()))["period"],
               **{var: v.get(var) for var in VARIANTS}} for e, v in sorted(by_event.items(), reverse=True)]
    return {"books": books, "events": events, "forward_from": FORWARD_FROM, "bidask_from": BIDASK_FROM,
            "sources": SOURCES, "variants": VARIANTS, "lot": es.lot_size(UND)}
