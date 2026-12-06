"""India VIX one-minute closes for the paper books' VIX gate (proposer_px_tracker.Guard).

Bars come from Kite (NSE:INDIA VIX, instrument token 264969) through the labs data-only session
(config/zerodha_token.json), stamped at the minute they open (Kite's convention), IST, tz-naive. A bar is complete one
minute after its stamp: the 10:00 bar counts from 10:01. Only complete bars are ever kept, so a forming bar can never
enter a gate.

Each session is cached as data/india_vix_1min/<day>.csv. A past session is fetched once; today's is re-fetched when a
gate needs a minute it does not have yet (at most every REFRESH_S). LABS_INDIA_VIX_CSV (a date,open,high,low,close file)
replaces Kite, for local replays and tests.

Nothing here places orders.
"""
from __future__ import annotations

import logging
import os
import time as _time
from datetime import datetime, time, timedelta
from pathlib import Path

import pandas as pd

from config.labs_config import DATA_DIR
from live.engine import vix_gate

log = logging.getLogger("labs.india_vix")

TOKEN = vix_gate.VIX_TOKEN
CACHE_DIR = Path(DATA_DIR) / "india_vix_1min"
SESSION_OPEN = time(9, 15)
SESSION_LAST_BAR = time(15, 29)
REFRESH_S = 20.0

_mem: dict[str, pd.Series] = {}
_fetched_at: dict[str, float] = {}
_csv: pd.Series | None = None


class VixUnavailable(RuntimeError):
    pass


def _override() -> pd.Series | None:
    global _csv
    path = os.environ.get("LABS_INDIA_VIX_CSV")
    if not path:
        return None
    if _csv is None:
        frame = pd.read_csv(path, parse_dates=["date"])
        _csv = frame.set_index("date")["close"].astype(float).sort_index()
    return _csv


def _kite_bars(day: str, upto: datetime) -> pd.Series:
    from labs.simulation.market_data import simulation_kite
    d = datetime.fromisoformat(day)
    rows = simulation_kite().historical_data(TOKEN, d.replace(hour=9, minute=0), d.replace(hour=15, minute=35), "minute")
    out = {}
    for r in rows:
        ts = pd.Timestamp(r["date"])
        if ts.tzinfo is not None:
            ts = ts.tz_convert("Asia/Kolkata").tz_localize(None)
        if ts + timedelta(minutes=1) <= upto:                  # complete bars only
            out[ts] = float(r["close"])
    return pd.Series(out, dtype=float).sort_index()


def _path(day: str) -> Path:
    return CACHE_DIR / f"{day}.csv"


def _read_cache(day: str) -> pd.Series | None:
    p = _path(day)
    if not p.is_file():
        return None
    frame = pd.read_csv(p, parse_dates=["date"])
    return frame.set_index("date")["close"].astype(float).sort_index()


def _write_cache(day: str, bars: pd.Series) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _path(day).with_suffix(".tmp")
    bars.rename("close").rename_axis("date").to_csv(tmp)
    tmp.replace(_path(day))


def bars(day: str, now: datetime | None = None) -> pd.Series:
    """The session's complete 1-min closes known at `now` (a whole past session when `now` is None or after the
    close). Raises VixUnavailable when Kite cannot be reached and nothing is cached."""
    end = datetime.combine(datetime.fromisoformat(day).date(), SESSION_LAST_BAR) + timedelta(minutes=1)
    upto = min(now.replace(tzinfo=None), end) if now is not None else end
    over = _override()
    if over is not None:
        x = over[pd.Timestamp(day): pd.Timestamp(upto) - timedelta(minutes=1)]
        return x[x.index.date == datetime.fromisoformat(day).date()]
    have = _mem.get(day)
    if have is None:
        have = _read_cache(day)
    need = pd.Timestamp(upto) - timedelta(minutes=1)              # the newest bar complete at `upto`
    complete = have is not None and len(have) and have.index[-1] >= min(need, pd.Timestamp(end) - timedelta(minutes=1))
    if not complete and _time.monotonic() - _fetched_at.get(day, -1e9) >= REFRESH_S:
        _fetched_at[day] = _time.monotonic()
        try:
            fresh = _kite_bars(day, datetime.now() if upto >= end else upto)
        except Exception as exc:                                  # noqa: BLE001 - the caller blocks the entry
            log.warning("India VIX fetch for %s failed: %s", day, exc)
            if have is None:
                raise VixUnavailable(f"India VIX unavailable: {type(exc).__name__}: {exc}"[:200]) from exc
        else:
            if len(fresh) and (have is None or len(fresh) >= len(have)):
                have = fresh
                _write_cache(day, have)
    if have is None:
        raise VixUnavailable("India VIX unavailable: no bars")
    _mem[day] = have
    return have[have.index <= need]


def sticky_high(day: str, now: datetime) -> float | None:
    """live.engine.vix_gate.sticky_high on this session's bars: the highest complete close from 09:15, or None when
    the data is missing or stale."""
    try:
        x = bars(day, now)
    except VixUnavailable:
        return None
    return vix_gate.sticky_high({t.to_pydatetime(): float(c) for t, c in x.items()}, now)
