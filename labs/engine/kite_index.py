"""Broker (Kite) one-minute index candles for the paper books' regime inputs (proposer_px_tracker.OFFICIAL_CLOSE_BOOKS).

The collector's SENSEX / NIFTY spot files end at the 15:28 bar, so the last bar a replay sees is not the session's
close: the broker's 15:29 candle is (it closes at the official close; 30 Nov 2026 SENSEX 85,021.02 against the
collector's 15:28 84,673.10). The collector's 09:15 bar also differs from the broker's by 10-30 SENSEX points. The live
runner already reads the broker's 09:15 candle for the gap rule (live/proposer_runner.broker_open_candle), and
Pramanaa's Nifty Scalper V5 reads both from the broker's candles.

Candles come through the labs data-only session (config/zerodha_token.json), stamped at the minute they open (Kite's
convention), IST, tz-naive. A whole past session is fetched once and cached as data/kite_index_1min/<SYMBOL>_<day>.csv.
Today's 09:15 candle is asked for from 09:16 (at most every REFRESH_S) and kept in memory. LABS_KITE_INDEX_CSV (a
symbol,date,open,high,low,close file) replaces Kite, for local replays and tests.

Every reader returns None when the broker cannot be reached; the caller falls back to the collector's bars.
Nothing here places orders.
"""
from __future__ import annotations

import logging
import os
import time as _time
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from config.labs_config import DATA_DIR

log = logging.getLogger("labs.kite_index")

TOKENS = {"SENSEX": 265, "NIFTY": 256265}
CACHE_DIR = Path(DATA_DIR) / "kite_index_1min"
OPEN_BAR = time(9, 15)
LAST_BAR = time(15, 29)
REFRESH_S = 20.0
IST = ZoneInfo("Asia/Kolkata")

Bar = tuple  # (datetime, open, high, low, close)

_mem: dict[tuple[str, str], list] = {}
_open_mem: dict[tuple[str, str], Bar] = {}
_tried: dict[tuple[str, str], float] = {}
_csv: pd.DataFrame | None = None


def _rows_to_bars(rows) -> list:
    out = []
    for r in rows or []:
        ts = pd.Timestamp(r["date"])
        if ts.tzinfo is not None:
            ts = ts.tz_convert("Asia/Kolkata").tz_localize(None)
        out.append((ts.to_pydatetime(), float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])))
    return sorted(out)


def _override(symbol: str, day: str) -> list | None:
    global _csv
    path = os.environ.get("LABS_KITE_INDEX_CSV")
    if not path:
        return None
    if _csv is None:
        frame = pd.read_csv(path, parse_dates=["date"])
        frame["day"] = frame["date"].dt.strftime("%Y-%m-%d")
        _csv = frame
    x = _csv[(_csv["symbol"] == symbol) & (_csv["day"] == day)].sort_values("date")
    return [(t.to_pydatetime(), float(o), float(h), float(l), float(c))
            for t, o, h, l, c in zip(x["date"], x["open"], x["high"], x["low"], x["close"])]


def _kite(symbol: str, start: datetime, end: datetime) -> list:
    from labs.simulation.market_data import simulation_kite
    return _rows_to_bars(simulation_kite().historical_data(TOKENS[symbol], start, end, "minute"))


def _path(symbol: str, day: str) -> Path:
    return CACHE_DIR / f"{symbol}_{day}.csv"


def session_bars(symbol: str, day: str) -> list | None:
    """A whole past session's broker candles [(t, o, h, l, c)], or None (today, not served yet, or broker down)."""
    over = _override(symbol, day)
    if over is not None:
        return over or None
    if date.fromisoformat(day) >= datetime.now(IST).date():
        return None
    key = (symbol, day)
    if key in _mem:
        return _mem[key]
    p = _path(symbol, day)
    if p.is_file():
        f = pd.read_csv(p, parse_dates=["date"])
        _mem[key] = [(t.to_pydatetime(), float(o), float(h), float(l), float(c))
                     for t, o, h, l, c in zip(f["date"], f["open"], f["high"], f["low"], f["close"])]
        return _mem[key]
    if _time.monotonic() - _tried.get(key, -1e9) < REFRESH_S:
        return None
    _tried[key] = _time.monotonic()
    d = datetime.fromisoformat(day)
    try:
        bars = _kite(symbol, d.replace(hour=9, minute=0), d.replace(hour=15, minute=35))
    except Exception as exc:                                      # noqa: BLE001 - the caller falls back
        log.warning("Kite %s candles for %s failed: %s", symbol, day, exc)
        return None
    bars = [b for b in bars if OPEN_BAR <= b[0].time() <= LAST_BAR]
    if not bars or bars[-1][0].time() != LAST_BAR:              # not a complete session: do not cache
        return None
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    pd.DataFrame(bars, columns=["date", "open", "high", "low", "close"]).to_csv(tmp, index=False)
    tmp.replace(p)
    _mem[key] = bars
    return bars


def last_bar(symbol: str, day: str) -> Bar | None:
    """The session's 15:29 broker candle (its close is the session's close), or None."""
    bars = session_bars(symbol, day)
    if bars and bars[-1][0].time() == LAST_BAR:
        return bars[-1]
    return None


def open_bar(symbol: str, day: str, now: datetime | None = None) -> Bar | None:
    """The session's completed 09:15 broker candle, or None (before 09:16, not served yet, or broker down)."""
    key = (symbol, day)
    if key in _open_mem:
        return _open_mem[key]
    start = datetime.combine(date.fromisoformat(day), OPEN_BAR)
    if now is not None and now.date().isoformat() == day and now.replace(tzinfo=None) < start + timedelta(minutes=1):
        return None
    past = session_bars(symbol, day)
    if past is not None or _override(symbol, day) is not None:
        bar = next((b for b in past or [] if b[0] == start), None)
    else:
        if _time.monotonic() - _tried.get(("open",) + key, -1e9) < REFRESH_S:
            return None
        _tried[("open",) + key] = _time.monotonic()
        try:
            # through the next minute: a request that ends inside the candle returns it cut short
            bar = next((b for b in _kite(symbol, start, start + timedelta(minutes=1)) if b[0] == start), None)
        except Exception as exc:                                  # noqa: BLE001 - the caller falls back
            log.warning("Kite %s 09:15 candle for %s failed: %s", symbol, day, exc)
            return None
    if bar is not None and bar[4] > 0:
        _open_mem[key] = bar
        return bar
    return None


def with_last_bar(symbol: str, day: str, bars: list) -> list:
    """`bars` (a collector session, (t, ...) tuples of any width) with the broker's 15:29 candle in place of any
    collector bar at or after it: the session then ends at its official close. Unchanged when the broker has none."""
    last = last_bar(symbol, day)
    if last is None or not bars:
        return bars
    width = len(bars[0])
    row = last if width == 5 else (last[0], last[4])
    return [b for b in bars if b[0] < last[0]] + [row]
