"""Paper-only CRUDEOILM rank-1 EMA20/engulfing strategy.

The signal/exit specification is frozen in the 2026-09-22 Strategy Tester
export ``crudeoilm_24bf_rank1``. Orders are never sent to a broker.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
import math
import sqlite3

import numpy as np
import pandas as pd

from labs.engine.charges import mcx_futures_round_trip_charges
from labs.engine import crude_macd_st_tracker as mcx
from storage.db import get_conn


IST = mcx.IST
STRATEGY_VERSION = "crudeoilm_24bf_rank1_ema20_bear_engulf_sma20_sl1_tp1p5_v1"
UNDERLYING = "CRUDEOILM"
LOT_QTY = 10
LOTS = 1
QTY = LOTS * LOT_QTY
TICK_SIZE = 1.0
SLIPPAGE_TICKS = 1.0
STOP_PCT = 0.01
TARGET_R = 1.5
COOLDOWN_BARS = 30
FINAL_AFTER = mcx.FINAL_AFTER
REPLAY_LOOKBACK_DAYS = 60

# Kite no longer lists expired futures. The September instrument and its
# minute candles are present in the operator's frozen Strategy Tester export.
# Current and future contracts continue to come from Kite instruments(MCX).
HISTORICAL_CONTRACTS = (
    {"tradingsymbol": "CRUDEOILM26SEPFUT", "instrument_token": 144870407,
     "expiry": "2026-09-21"},
)
_INSTRUMENTS: dict = {"date": None, "rows": []}


class CrudeMiniInputError(RuntimeError):
    """The required mini futures bars or contract are unavailable."""


def _book_prefix(prefix: str) -> str:
    if prefix not in {"crudeoilm_ma20", "crudeoilm_keltner"}:
        raise ValueError(f"Unknown CRUDEOILM paper book: {prefix}")
    return prefix


def _ensure_tables(conn: sqlite3.Connection, prefix: str = "crudeoilm_ma20") -> None:
    prefix = _book_prefix(prefix)
    mcx._ensure_tables(conn)  # shared immutable minute-candle cache schema
    conn.executescript(
        f"""
        CREATE TABLE IF NOT EXISTS {prefix}_daily (
            trade_date TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            tradingsymbol TEXT,
            expiry TEXT,
            valid_bars INTEGER,
            n_signals INTEGER NOT NULL DEFAULT 0,
            n_trades INTEGER NOT NULL DEFAULT 0,
            open_trades INTEGER NOT NULL DEFAULT 0,
            wins INTEGER NOT NULL DEFAULT 0,
            gross_rs REAL NOT NULL DEFAULT 0,
            charges_rs REAL NOT NULL DEFAULT 0,
            slippage_rs REAL NOT NULL DEFAULT 0,
            net_rs REAL NOT NULL DEFAULT 0,
            qty INTEGER NOT NULL,
            strategy_version TEXT NOT NULL,
            error TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS {prefix}_trades (
            trade_date TEXT NOT NULL,
            seq INTEGER NOT NULL,
            tradingsymbol TEXT NOT NULL,
            signal_ts TEXT NOT NULL,
            entry_ts TEXT NOT NULL,
            exit_ts TEXT,
            entry_price REAL NOT NULL,
            exit_price REAL,
            stop_price REAL NOT NULL,
            target_price REAL NOT NULL,
            stop_dist REAL NOT NULL,
            r_multiple REAL,
            points REAL,
            qty INTEGER NOT NULL,
            gross_rs REAL,
            charges_rs REAL,
            slippage_rs REAL,
            net_rs REAL,
            status TEXT NOT NULL,
            exit_reason TEXT,
            bars_held INTEGER,
            notional_rs REAL,
            margin_rs REAL,
            margin_source TEXT,
            PRIMARY KEY (trade_date, seq)
        );
        """
    )
    conn.commit()


def _broadcast(g: dict, bars: dict, values: np.ndarray) -> np.ndarray:
    """Use only the most recently completed higher-timeframe bar."""
    if len(values) == 0:
        return np.zeros(g["n"], dtype=bool)
    base_close = (g["ts"] + np.timedelta64(1, "m")).astype("datetime64[ns]").astype(np.int64)
    tf_close = bars["close_ts"].astype("datetime64[ns]").astype(np.int64)
    idx = np.searchsorted(tf_close, base_close, side="right") - 1
    return np.where(idx >= 0, values[np.maximum(idx, 0)], False) & g["valid"]


def _bear_engulfing(bars: dict) -> np.ndarray:
    o, c = bars["open"], bars["close"]
    po, pc = np.r_[np.nan, o[:-1]], np.r_[np.nan, c[:-1]]
    body = np.abs(c - o)
    with np.errstate(invalid="ignore"):
        return (
            bars["valid"] & (c < o) & (pc > po)
            & (o >= np.maximum(po, pc)) & (c <= np.minimum(po, pc))
            & (body > np.abs(pc - po))
        )


def replay(frame: pd.DataFrame, cutoff: datetime | None = None) -> tuple[dict, pd.DataFrame]:
    """Replay on completed one-minute candles with Tester-style HTF visibility."""
    g = mcx.build_grid(frame, cutoff)
    empty = pd.DataFrame(columns=[
        "signal_ts", "entry_ts", "exit_ts", "entry_price", "exit_price",
        "stop_price", "target_price", "stop_dist", "r_multiple", "points",
        "status", "exit_reason", "bars_held", "trade_date",
    ])
    n = g["n"]
    g["fires"] = np.zeros(n, dtype=bool)
    if n < 2:
        return g, empty

    five = mcx._five_minute(g, 5)
    fifteen = mcx._five_minute(g, 15)
    c15, valid15 = fifteen["close"], fifteen["valid"]
    ema15 = mcx._on_valid(valid15, lambda x: mcx.ema(x, 20), c15)
    sma15 = mcx._on_valid(
        valid15,
        lambda x: pd.Series(x).rolling(20, min_periods=20).mean().to_numpy(),
        c15,
    )
    prev_close = np.r_[np.nan, c15[:-1]]
    prev_ema = np.r_[np.nan, ema15[:-1]]
    with np.errstate(invalid="ignore"):
        cross_below = (prev_close >= prev_ema) & (c15 < ema15)
        gate15 = c15 < sma15
    pattern5 = _bear_engulfing(five)
    states = _broadcast(g, fifteen, cross_below) & _broadcast(g, five, pattern5)
    gate = _broadcast(g, fifteen, gate15)
    fires = mcx.rearm(mcx.rising_edge(states) & gate, COOLDOWN_BARS)
    g["fires"] = fires

    return g, _trades_from_fires(g, fires, TARGET_R, empty)


def _trades_from_fires(g: dict, fires: np.ndarray, target_r: float,
                       empty: pd.DataFrame | None = None) -> pd.DataFrame:
    """Tester-style one-position-at-a-time execution shared by CRUDEOILM books."""
    n = g["n"]
    rows = []
    busy_until = -1
    for i in np.flatnonzero(fires):
        if i < busy_until or i + 1 >= n:
            continue
        nxt = i + 1
        if not (
            g["valid"][i] and g["valid"][nxt]
            and g["day_ok"][g["day_id"][nxt]]
            and g["day_id"][i] == g["day_id"][nxt]
        ):
            continue
        dist = float(g["open"][nxt]) * STOP_PCT
        if not (math.isfinite(dist) and dist > 0):
            continue
        res = mcx._simulate(g, i, dist, target_r=target_r)
        entry_ts = pd.Timestamp(g["ts"][nxt])
        row = {
            "signal_ts": pd.Timestamp(g["ts"][i]),
            "entry_ts": entry_ts,
            "entry_price": float(res["entry"]),
            "stop_price": float(res["stop"]),
            "target_price": float(res["target"]),
            "stop_dist": dist,
            "trade_date": entry_ts.date().isoformat(),
            "bars_held": int(res["held"]),
        }
        if res["status"] == "open":
            mark = g["close"][res["mark_idx"]] if res["mark_idx"] >= 0 else res["entry"]
            row.update({
                "exit_ts": None, "exit_price": float(mark), "status": "open",
                "exit_reason": None, "points": float(mark - res["entry"]),
                "r_multiple": float((mark - res["entry"]) / dist),
            })
            rows.append(row)
            break
        points = float(res["exit"] - res["entry"])
        row.update({
            "exit_ts": pd.Timestamp(g["ts"][res["exit_idx"]]),
            "exit_price": float(res["exit"]), "status": "closed",
            "exit_reason": res["reason"], "points": points,
            "r_multiple": points / dist,
        })
        rows.append(row)
        busy_until = res["exit_idx"]
    return pd.DataFrame(rows) if rows else (empty if empty is not None else pd.DataFrame())


def _mini_futures(kite) -> list[dict]:
    today = datetime.now(IST).date()
    if _INSTRUMENTS["date"] != today or not _INSTRUMENTS["rows"]:
        rows = [r for r in kite.instruments("MCX")
                if r.get("name") == UNDERLYING and r.get("instrument_type") == "FUT"]
        by_symbol = {r["tradingsymbol"]: r for r in [*HISTORICAL_CONTRACTS, *rows]}
        _INSTRUMENTS.update(date=today, rows=list(by_symbol.values()))
    return _INSTRUMENTS["rows"]


def _priced(trades: pd.DataFrame) -> list[dict]:
    out = []
    for seq, t in enumerate(trades.itertuples(index=False), 1):
        gross = float(t.points) * QTY
        charges = mcx_futures_round_trip_charges(t.entry_price, t.exit_price, QTY)["raw_total"]
        slippage = 2 * SLIPPAGE_TICKS * TICK_SIZE * QTY
        out.append({
            "seq": seq,
            "signal_ts": str(t.signal_ts), "entry_ts": str(t.entry_ts),
            "exit_ts": None if t.exit_ts is None or pd.isna(t.exit_ts) else str(t.exit_ts),
            "entry_price": float(t.entry_price), "exit_price": float(t.exit_price),
            "stop_price": float(t.stop_price), "target_price": float(t.target_price),
            "stop_dist": float(t.stop_dist), "r_multiple": float(t.r_multiple),
            "points": float(t.points), "gross_rs": round(gross, 2),
            "charges_rs": round(charges, 2), "slippage_rs": slippage,
            "net_rs": round(gross - charges - slippage, 2), "status": t.status,
            "exit_reason": t.exit_reason, "bars_held": int(t.bars_held),
            "notional_rs": round(float(t.entry_price) * QTY, 2),
        })
    return out


def _attach_capital(conn, trade_date: str, symbol: str, trades: list[dict], kite=None,
                    prefix: str = "crudeoilm_ma20") -> None:
    prefix = _book_prefix(prefix)
    known = {r[0]: (r[1], r[2]) for r in conn.execute(
        f"SELECT entry_ts,margin_rs,margin_source FROM {prefix}_trades "
        "WHERE trade_date=? AND margin_rs IS NOT NULL", (trade_date,))}
    for t in trades:
        if t["entry_ts"] in known:
            t["margin_rs"], t["margin_source"] = known[t["entry_ts"]]
            continue
        margin = mcx._kite_margin(kite, symbol) if kite is not None else None
        if margin is not None:
            t["margin_rs"], t["margin_source"] = round(margin, 2), "kite_at_entry"
        else:
            t["margin_rs"], t["margin_source"] = t["notional_rs"], "notional_proxy"


def _persist(conn, trade_date: str, status: str, contract: dict | None,
             summary: dict, trades: list[dict], error: str | None = None,
             *, prefix: str = "crudeoilm_ma20", strategy_version: str = STRATEGY_VERSION) -> None:
    prefix = _book_prefix(prefix)
    now = datetime.now(IST).isoformat(timespec="seconds")
    conn.execute(f"DELETE FROM {prefix}_trades WHERE trade_date=?", (trade_date,))
    conn.executemany(
        f"INSERT INTO {prefix}_trades "
        "(trade_date,seq,tradingsymbol,signal_ts,entry_ts,exit_ts,entry_price,exit_price,"
        "stop_price,target_price,stop_dist,r_multiple,points,qty,gross_rs,charges_rs,"
        "slippage_rs,net_rs,status,exit_reason,bars_held,notional_rs,margin_rs,margin_source) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [(trade_date, t["seq"], contract["tradingsymbol"], t["signal_ts"], t["entry_ts"],
          t["exit_ts"], t["entry_price"], t["exit_price"], t["stop_price"],
          t["target_price"], t["stop_dist"], t["r_multiple"], t["points"], QTY,
          t["gross_rs"], t["charges_rs"], t["slippage_rs"], t["net_rs"],
          t["status"], t["exit_reason"], t["bars_held"], t["notional_rs"],
          t["margin_rs"], t["margin_source"]) for t in trades],
    )
    conn.execute(
        f"INSERT OR REPLACE INTO {prefix}_daily "
        "(trade_date,status,tradingsymbol,expiry,valid_bars,n_signals,n_trades,open_trades,"
        "wins,gross_rs,charges_rs,slippage_rs,net_rs,qty,strategy_version,error,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (trade_date, status, contract and contract["tradingsymbol"],
         contract and contract["expiry"], summary.get("valid_bars"),
         summary.get("n_signals", 0), len(trades),
         sum(t["status"] == "open" for t in trades),
         sum(t["status"] == "closed" and t["net_rs"] > 0 for t in trades),
         round(sum(t["gross_rs"] for t in trades), 2),
         round(sum(t["charges_rs"] for t in trades), 2),
         round(sum(t["slippage_rs"] for t in trades), 2),
         round(sum(t["net_rs"] for t in trades), 2), QTY, strategy_version,
         error, now),
    )
    conn.commit()


def run_day(trade_date: str | None = None, *, kite=None, now: datetime | None = None,
            rebuild: bool = False, connection: sqlite3.Connection | None = None,
            prefix: str = "crudeoilm_ma20", replay_fn=None,
            strategy_version: str = STRATEGY_VERSION) -> dict:
    prefix = _book_prefix(prefix)
    replay_fn = replay_fn or replay
    now = now or datetime.now(IST)
    now_naive = mcx._to_ist_naive(now)
    session = date.fromisoformat(trade_date) if trade_date else now_naive.date()
    trade_date = session.isoformat()
    if session.weekday() >= 5:
        return {"trade_date": trade_date, "status": "weekend"}
    if session > now_naive.date():
        return {"trade_date": trade_date, "status": "future"}
    own = connection is None
    conn = connection or get_conn()
    _ensure_tables(conn, prefix)
    try:
        row = conn.execute(f"SELECT status FROM {prefix}_daily WHERE trade_date=?",
                           (trade_date,)).fetchone()
        if row and row[0] in ("final", "no_session") and not rebuild:
            return {"trade_date": trade_date, "status": row[0], "skipped": True}
        if session < date.fromisoformat(HISTORICAL_CONTRACTS[0]["expiry"]):
            contract = dict(HISTORICAL_CONTRACTS[0])
        else:
            if kite is None:
                from auth.session_manager import get_kite
                kite = get_kite()
            contract = mcx.front_contract(_mini_futures(kite), session)
        start = session - timedelta(days=REPLAY_LOOKBACK_DAYS)
        mcx.ensure_minute_bars(kite, contract, start, session, now_naive, conn)
        frame = mcx.load_minute_bars(contract["tradingsymbol"], start, session, conn)
        in_progress = session == now_naive.date() and now_naive.time() < FINAL_AFTER
        cutoff = now_naive.replace(second=0, microsecond=0) if in_progress else None
        today_rows = frame[frame["ts"].dt.date == session]
        if today_rows.empty:
            status = "live" if in_progress else "no_session"
            _persist(conn, trade_date, status, contract, {}, [],
                     prefix=prefix, strategy_version=strategy_version)
            return {"trade_date": trade_date, "status": status,
                    "tradingsymbol": contract["tradingsymbol"], "n_trades": 0}
        g, all_trades = replay_fn(frame, cutoff)
        day_idx = int(np.flatnonzero(g["days"] == session)[0])
        summary = {
            "valid_bars": int(g["valid_counts"][day_idx]),
            "n_signals": int((g["fires"] & (g["day_id"] == day_idx)).sum()),
        }
        todays = all_trades[all_trades["trade_date"] == trade_date]
        priced = _priced(todays)
        _attach_capital(conn, trade_date, contract["tradingsymbol"], priced,
                        kite if in_progress else None, prefix=prefix)
        status = "live" if in_progress else "final"
        _persist(conn, trade_date, status, contract, summary, priced,
                 prefix=prefix, strategy_version=strategy_version)
        return {"trade_date": trade_date, "status": status,
                "tradingsymbol": contract["tradingsymbol"], "n_trades": len(priced),
                "open": sum(t["status"] == "open" for t in priced),
                "net_rs": round(sum(t["net_rs"] for t in priced), 2)}
    finally:
        if own:
            conn.close()


def run_live(now: datetime | None = None, *, prefix: str = "crudeoilm_ma20",
             replay_fn=None, strategy_version: str = STRATEGY_VERSION) -> dict:
    prefix = _book_prefix(prefix)
    now = now or datetime.now(IST)
    today = mcx._to_ist_naive(now).date().isoformat()
    conn = get_conn()
    _ensure_tables(conn, prefix)
    try:
        stale = [r[0] for r in conn.execute(
            f"SELECT trade_date FROM {prefix}_daily WHERE status='live' "
            "AND trade_date<? ORDER BY trade_date", (today,))]
    finally:
        conn.close()
    for session in stale:
        run_day(session, now=now, prefix=prefix, replay_fn=replay_fn,
                strategy_version=strategy_version)
    result = run_day(today, now=now, prefix=prefix, replay_fn=replay_fn,
                     strategy_version=strategy_version)
    if stale:
        result = {**result, "frozen": stale}
    return result


if __name__ == "__main__":
    import json
    import sys
    print(json.dumps(run_day(sys.argv[1] if len(sys.argv) > 1 else None),
                     indent=2, default=str))
