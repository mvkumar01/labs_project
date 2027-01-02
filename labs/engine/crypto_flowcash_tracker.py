"""Crypto taker flow + long-or-cash trend, size ceiling 1.5: paper ledger (key crypto_xs_flowcash).

Paper only. This module never calls an exchange order API (it has no exchange credentials at all; it reads the
Binance public-archive panels the taker book keeps, see crypto_xs_data.py). The other crypto books are untouched.

The rule is in crypto_flowcash_engine.py and is fixed (alphaIMB research/experiments/2027-01-02_flow_btc_improve,
PLAN_CAP.md and cap.py, 2 Jan 2027). Asked for by Vipin on 2 Jan 2027 as a test, not as a proven edge: every year to
August 2026 was used to choose it, so only the days from FORWARD_FROM are its test.

Three stretches, never pooled:
  1 Jun - 30 Aug 2026        must reproduce the research ledger day by day (data/crypto_flowcash_research_ref.csv);
                             kept in its own table, only as a check of the code
  31 Aug 2026 to the start   warm-up: needed to work out position sizes. Its results are NOT stored or shown
  FORWARD_FROM onward        the paper book: starts from cash with $100,000

Like the other archive books it runs one to two days behind, and funding for a month is estimated from the premium
index until Binance publishes that month's file (then the days are rewritten with the actual rates).
"""
from __future__ import annotations

import csv
import json
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from labs.engine import crypto_flowcash_engine as engine
from labs.engine import crypto_xs_data as data
from labs.engine import crypto_xs_universe as universe
from storage.db import get_conn

KEY = "crypto_xs_flowcash"
VERSION = "crypto_flowcash_top50_cap15_v1"
FORWARD_FROM = "2027-01-03"                 # the first 00:00 UTC decision after the rule was committed
PARITY_FROM, PARITY_TO = "2026-06-01", "2026-08-30"
PARITY_TOLERANCE = 1e-6                     # of equity a day
EQUITY_START = 100_000.0
POSITION_DAYS = 3                           # positions are kept for the latest decisions only
CHECK_MINUTES = 30
SEED = data.ROOT / "data" / "crypto_flowcash_seed.json"
REFERENCE = data.ROOT / "data" / "crypto_flowcash_research_ref.csv"
PREMIUM_STORE = data.ROOT / "storage" / "state" / "crypto_flowcash"      # this book's own premium cache
DAILY_COLUMNS = ("decision_date", "complete", "exposure", "size_before", "ceiling_used", "flow_scale", "trend_scale", "pair_scale",
                 "btc_weight", "eth_weight", "n_long", "n_short", "turnover", "flow_pnl", "trend_pnl", "gross", "funding", "cost",
                 "net", "equity", "funding_source", "flags", "strategy_version", "updated_at")


# ------------------------------------------------------------------ compute ---
def _funding(actual: pd.DataFrame, manifest: dict, symbols: list[str], last_hour: pd.Timestamp, get, offline: bool):
    """(funding panel, first estimated hour): actual rates, then estimates for ``symbols`` after the last published month."""
    known = manifest.get("funding_through")
    estimate_from = (pd.Timestamp(known, tz="UTC") + pd.Timedelta(days=1)) if known else actual.index[0]
    if estimate_from > last_hour:
        return actual, estimate_from
    first, last = (estimate_from - pd.Timedelta(days=1)).date(), date.fromisoformat(manifest["through"])
    premium = data.load_panel("premium", PREMIUM_STORE) if offline else data.update_premium(symbols, first, last, PREMIUM_STORE, get)
    if premium is None or not len(premium):
        return actual, estimate_from
    premium = premium.reindex(columns=[s for s in symbols if s in premium.columns])
    premium = premium[premium.index >= estimate_from - pd.Timedelta(days=1)]
    guess = data.estimate_funding(premium, manifest.get("intervals", {}), estimate_from)
    funding = actual.reindex(actual.index.union(guess.index))
    funding[guess.columns] = funding[guess.columns].combine_first(guess.reindex(funding.index))
    return funding, estimate_from


def _names(name: str, store: Path) -> list[str]:
    """The contracts in a stored panel, from the file's header only."""
    path = store / f"{name}.parquet"
    try:
        import pyarrow.parquet as parquet
        found = parquet.ParquetFile(path).schema_arrow.names
    except ImportError:                                            # the labs server has fastparquet only
        import fastparquet
        found = fastparquet.ParquetFile(str(path)).columns
    return [c for c in found if c.endswith("USDT")]


def _panel(name: str, store: Path, symbols: list[str]) -> pd.DataFrame:
    """Only these contracts of a stored panel (the files are by column, so the rest is never read)."""
    there = set(_names(name, store))
    return pd.read_parquet(store / f"{name}.parquet", columns=[s for s in symbols if s in there]).reindex(columns=symbols)


def compute(store: Path = data.STORE, get=data.fetch, offline: bool = False) -> dict | None:
    """The whole book over the stored panels. Volume decides which contracts were ever among the most traded; the other
    panels are read for those only."""
    if not all((store / f"{n}.parquet").exists() for n in ("close", "quote_volume", "taker_buy")):
        return None
    manifest = data.load_manifest(store)
    labels = universe.load_labels()
    names = [s for s in _names("quote_volume", store)
             if s not in engine.EXTRA_EXCLUDED and labels.get(s, universe.CRYPTO_TYPE) == universe.CRYPTO_TYPE]
    volume = _panel("quote_volume", store, names)
    unlabelled = [s for s in names if s not in labels]
    allowed = pd.DataFrame(True, volume.index[volume.index.hour == 0], names)
    if unlabelled:
        allowed[unlabelled] = universe.crypto_allowed(volume[unlabelled], volume[unlabelled], {})
    symbols = engine.shortlist(volume, allowed)
    volume, allowed = volume[symbols], allowed[symbols]
    close, taker = _panel("close", store, symbols), _panel("taker_buy", store, symbols)
    if close[list(engine.TREND_COINS)].isna().all().any():
        return None
    daily = engine.to_daily(close, volume, taker, allowed)
    last_hour, index = close.index[-1], close.index
    del close, volume, taker

    seed = json.loads(SEED.read_text(encoding="utf-8")) if SEED.exists() else {}
    flow, _ = engine.flow_weights(daily)
    trend = engine.trend_weights(daily["c"], seed.get("midnight_close"))
    decisions = flow.index
    actual = (_panel("funding", store, symbols) if (store / "funding.parquet").exists()
              else pd.DataFrame(index=index, columns=symbols)).astype("float64")
    known = manifest.get("funding_through")
    reach = (pd.Timestamp(known, tz="UTC") if known else index[0]) - pd.Timedelta(days=1)
    held = ((flow != 0) | (trend != 0))[decisions >= reach].any()
    estimated = sorted(held.index[held]) or list(engine.TREND_COINS)
    funding, estimate_from = _funding(actual, manifest, estimated, last_hour, get, offline)
    paid = engine.funding_marks(funding, decisions, symbols)
    out = engine.pair(flow, trend, daily["px"], paid, seed)
    out.update(px=daily["px"], paid=paid, decisions=decisions, symbols=symbols, manifest=manifest, estimate_from=estimate_from)
    return out


# ------------------------------------------------------------------- ledger ---
def _ensure_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        f"""
        CREATE TABLE IF NOT EXISTS {KEY}_daily (
            decision_date TEXT PRIMARY KEY, complete INTEGER NOT NULL, exposure REAL, size_before REAL, ceiling_used INTEGER,
            flow_scale REAL, trend_scale REAL, pair_scale REAL, btc_weight REAL, eth_weight REAL, n_long INTEGER, n_short INTEGER,
            turnover REAL, flow_pnl REAL, trend_pnl REAL, gross REAL, funding REAL, cost REAL, net REAL, equity REAL,
            funding_source TEXT, flags TEXT, strategy_version TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS {KEY}_positions (
            decision_date TEXT NOT NULL, symbol TEXT NOT NULL, weight REAL NOT NULL, flow_part REAL, trend_part REAL,
            entry_price REAL, price_return REAL, pnl REAL, PRIMARY KEY (decision_date, symbol)
        );
        CREATE TABLE IF NOT EXISTS {KEY}_parity (decision_date TEXT PRIMARY KEY, book_net REAL, research_net REAL);
        CREATE TABLE IF NOT EXISTS {KEY}_state (k TEXT PRIMARY KEY, v TEXT);
        """
    )
    conn.commit()


def _state(conn: sqlite3.Connection) -> dict:
    return dict(conn.execute(f"SELECT k, v FROM {KEY}_state").fetchall())


def _set_state(conn: sqlite3.Connection, **values) -> None:
    conn.executemany(f"INSERT OR REPLACE INTO {KEY}_state (k, v) VALUES (?, ?)",
                     [(k, None if v is None else str(v)) for k, v in values.items()])
    conn.commit()


def _f(v):
    return None if v is None or not np.isfinite(v) else float(v)


def _reference() -> dict:
    if not REFERENCE.exists():
        return {}
    with REFERENCE.open(encoding="utf-8", newline="") as f:
        return {r["decision_date"]: float(r["net"]) for r in csv.DictReader(f)}


def _day(ts: pd.Timestamp) -> str:
    return ts.strftime("%Y-%m-%d")


def forward_rows(out: dict, stamp: str) -> tuple[list[tuple], list[tuple]]:
    """(daily rows, position rows) from FORWARD_FROM on: its own ledger, opened from cash on the first day."""
    keep = out["decisions"] >= pd.Timestamp(FORWARD_FROM, tz="UTC")
    if not keep.any():
        return [], []
    w = out["weights"][keep]
    led = engine.ledger(w, out["px"][keep], out["paid"][keep])
    frame, moves, funds = led["frame"], led["move"], led["fund"]
    flow, trend = out["flow_part"][keep].to_numpy(), out["trend_part"][keep].to_numpy()
    W, px = w.to_numpy(), out["px"][keep].to_numpy()
    daily, lines, equity = [], [], EQUITY_START
    for i, ts in enumerate(w.index):
        row, done = frame.iloc[i], bool(frame["complete"].iloc[i])
        if done:
            equity *= 1.0 + float(row["net"])
        part = lambda p: float((p[i] * (moves[i] - funds[i])).sum()) if done else None      # noqa: E731
        held = np.flatnonzero(np.abs(W[i]) > 1e-12)
        flags = []
        if done:
            big = [j for j in held if abs(W[i, j] * (moves[i, j] - funds[i, j])) > 0.03]
            if big:
                flags.append("one coin over 3% of equity: " + ", ".join(out["symbols"][j] for j in big))
        source = "actual" if ts + pd.Timedelta(hours=25) < out["estimate_from"] else "estimated"
        daily.append((_day(ts), int(done), float(row["exposure"]), float(out["size_before"][ts]), int(out["shrink"][ts] < 1),
                      _f(out["k_flow"][ts]), _f(out["k_trend"][ts]), _f(out["k_pair"][ts]),
                      float(w.at[ts, "BTCUSDT"]), float(w.at[ts, "ETHUSDT"]), int((W[i] > 1e-12).sum()), int((W[i] < -1e-12).sum()),
                      float(row["turnover"]), part(flow), part(trend), float(row["gross"]) if done else None,
                      float(row["funding"]) if done else None, float(row["cost"]), float(row["net"]) if done else None,
                      round(equity, 2) if done else None, source, "; ".join(flags) or None, VERSION, stamp))
        if i >= len(w) - POSITION_DAYS:
            lines += [(_day(ts), out["symbols"][j], float(W[i, j]), float(flow[i, j]), float(trend[i, j]), _f(px[i, j]),
                       float(moves[i, j]) if done else None, float(W[i, j] * (moves[i, j] - funds[i, j])) if done else None) for j in held]
    return daily, lines


def parity_rows(out: dict) -> list[tuple]:
    want = _reference()
    full = engine.ledger(out["weights"], out["px"], out["paid"])["frame"]
    return [(_day(ts), float(full.at[ts, "net"]), want[_day(ts)]) for ts in full.index if _day(ts) in want and full.at[ts, "complete"]]


def rebuild(conn: sqlite3.Connection, store: Path = data.STORE, get=data.fetch, offline: bool = False) -> dict:
    """Recompute the forward ledger and the June - August check from the stored panels (idempotent)."""
    _ensure_tables(conn)
    out = compute(store, get, offline)
    if out is None:
        return {"error": "no panels stored yet"}
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    daily, lines = forward_rows(out, stamp)
    checked = parity_rows(out)
    conn.execute(f"DELETE FROM {KEY}_daily")
    conn.executemany(f"INSERT INTO {KEY}_daily ({','.join(DAILY_COLUMNS)}) VALUES ({','.join('?' * len(DAILY_COLUMNS))})", daily)
    conn.execute(f"DELETE FROM {KEY}_positions")
    conn.executemany(f"INSERT INTO {KEY}_positions VALUES (?,?,?,?,?,?,?,?)", lines)
    conn.execute(f"DELETE FROM {KEY}_parity")
    conn.executemany(f"INSERT INTO {KEY}_parity VALUES (?,?,?)", checked)
    conn.commit()
    manifest = out["manifest"]
    _set_state(conn, built_at=stamp, data_through=manifest.get("through"), funding_through=manifest.get("funding_through"),
               signature=signature(manifest), version=VERSION, error=None)
    done = [r for r in daily if r[1]]
    return {"forward_days": len(done), "through": done[-1][0] if done else None, "data_through": manifest.get("through"),
            "parity": parity(conn)["ok"]}


def signature(manifest: dict) -> str:
    """Changes when a new day or a month of actual funding has arrived. A file published late is picked up by the next
    day's rebuild, which recomputes every day: one rebuild a day keeps the server's CPU allowance free."""
    return f"{VERSION}|{FORWARD_FROM}|{manifest.get('through')}|{manifest.get('funding_through')}"


def parity(conn: sqlite3.Connection) -> dict:
    """June - August 2026: how closely the code reproduces the research ledger, day by day."""
    rows = conn.execute(f"SELECT decision_date, book_net, research_net FROM {KEY}_parity ORDER BY 1").fetchall()
    want = len(_reference())
    gaps = [abs(r[1] - r[2]) for r in rows]
    match = sum(1 for g in gaps if g <= PARITY_TOLERANCE)
    return {"days": len(rows), "want": want, "match": match, "largest": max(gaps) if gaps else None, "from": PARITY_FROM, "to": PARITY_TO,
            "ok": bool(want) and match == want == len(rows)}


# ---------------------------------------------------------------------- run ---
_worker: threading.Thread | None = None
_last: dict = {}


def refresh(*, store: Path = data.STORE, get=data.fetch, force: bool = False, connection: sqlite3.Connection | None = None) -> dict:
    """Rebuild only when the stored panels have moved on since the last build."""
    own = connection is None
    conn = connection or get_conn()
    try:
        _ensure_tables(conn)
        stale = force or _state(conn).get("signature") != signature(data.load_manifest(store))
        result = rebuild(conn, store, get) if stale else {"unchanged": True}
        _set_state(conn, checked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        return result
    except Exception as exc:
        _set_state(conn, checked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), error=f"{type(exc).__name__}: {exc}"[:300])
        raise
    finally:
        if own:
            conn.close()


def _background() -> None:
    global _last
    try:
        _last = refresh()
    except Exception as exc:
        _last = {"error": f"{type(exc).__name__}: {exc}"[:200]}


def run_live(now: datetime | None = None) -> dict:
    """The paper loop's entry point. Never blocks the loop, and waits while another crypto book is updating (they share
    the panels, and one at a time keeps memory down)."""
    global _worker
    now = now or datetime.now(timezone.utc)
    now = now if now.tzinfo is not None else now.replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))
    from labs.engine import crypto_trend_tracker, crypto_xs_tracker
    if any(w is not None and w.is_alive() for w in (_worker, crypto_xs_tracker._worker, crypto_trend_tracker._worker)):
        return {"status": "updating"}
    conn = get_conn()
    try:
        _ensure_tables(conn)
        state = _state(conn)
    finally:
        conn.close()
    checked = state.get("checked_at")
    if checked is None or (now - datetime.fromisoformat(checked)) >= timedelta(minutes=CHECK_MINUTES):
        _worker = threading.Thread(target=_background, name="crypto-flowcash-refresh", daemon=True)
        _worker.start()
        return {"status": "updating"}
    return {"status": "idle", "data_through": state.get("data_through"),
            **{k: v for k, v in _last.items() if k in ("error", "through", "forward_days", "parity")}}


# ---------------------------------------------------------------- dashboard ---
def tab_data(conn: sqlite3.Connection, date_clause: str = "", date_params=()) -> dict:
    """{rows newest first, positions of the latest decision, stats} for the /labs/live tab."""
    from labs.engine.crypto_xs_tracker import _period
    clause = date_clause.replace("trade_date", "decision_date")
    cur = conn.execute(f"SELECT * FROM {KEY}_daily WHERE 1=1 {clause} ORDER BY decision_date", tuple(date_params))
    cols = [c[0] for c in cur.description]
    every = [dict(zip(cols, r)) for r in cur.fetchall()]
    done = [r for r in every if r["complete"]]
    positions = []
    if every:
        cur = conn.execute(f"SELECT * FROM {KEY}_positions WHERE decision_date=(SELECT MAX(decision_date) FROM {KEY}_positions) "
                           "ORDER BY weight DESC")
        names = [c[0] for c in cur.description]
        positions = [dict(zip(names, r)) for r in cur.fetchall()]
    stats = {"forward_from": FORWARD_FROM, "forward": _period(done), "parity": parity(conn), "state": _state(conn),
             "latest": every[-1] if every else None, "last_done": done[-1] if done else None, "filtered": bool(clause),
             "equity": done[-1]["equity"] if done else EQUITY_START, "equity_start": EQUITY_START, "ceiling": engine.SIZE_CEILING,
             "ceiling_days": sum(r["ceiling_used"] for r in every), "highest_size": max((r["exposure"] for r in every), default=None),
             "cost_bps": engine.COST_BPS, "top": engine.TOP, "coin_cap": engine.COIN_CAP}
    return {"rows": list(reversed(every))[:600], "positions": positions, "stats": stats}


if __name__ == "__main__":
    print(json.dumps(refresh(force=True), indent=2, default=str))
