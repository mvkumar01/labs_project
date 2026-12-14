"""Bank Nifty Selective decisions for the live runner: the paper book's rule and data, read at the mark.

The rule is the book's (labs/engine/bn_selective_tracker.py v2, "live timing"); its constants, inputs and entry rule
are imported, never copied:
  entry   one trade a day. At a 5-minute mark alpha (prev close +/-400, nearest monthly expiry, settled-OI baseline)
          crosses +/-30 and lands at |alpha| 60..200. ATM option (nearest 100) to the close of minute T-1.
  exits   200-point spot stop from entry; trail 50 behind the best once 100 ahead (best as of the last mark);
          alpha +/-100 target and -/+30 stop at a mark; 15:25.

What live does differently from the book, and why:
  - the book needs the mark minute's own spot bar (known a minute later) only to list the mark. Live reads the mark
    from the option snapshot and takes the spot from minute T-1, the same number the book uses;
  - the book fills a stop or trail at its level when a later mark finds it was touched. Live watches the index price
    against that same level between marks (runner) and sells when it is touched; the marks re-check it;
  - live needs the official previous close from Kite and the previous session's baseline. Where the book falls back
    to an older one, live does not trade;
  - no entry after the 15:15 mark (the book would hold it for at most two marks).
"""
from __future__ import annotations

import re
from datetime import datetime, time, timedelta
from typing import Optional

from labs.engine import bn_alpha_tracker as core
from labs.engine import bn_selective_tracker as book

KEY = "bn_selective"
UNDERLYING = "BANKNIFTY"
ABI = "bn-selective-pc400-cross30-land60-max1-trail100_50-stop200-tgt100-sl30-livetiming-live-v1"
LOT = core.LOT_SIZE
STOP_PTS, TRAIL_ARM, TRAIL_DIST = book.STOP_PTS, core.TRAIL_ARM, core.TRAIL_DIST
FRESH_S = 90                     # an entry later than this after its mark is skipped: the price has moved on
COMPLETE_WAIT_S = 20             # wait this long after the mark for a snapshot with all its strikes
LAST_ENTRY, EXIT_AT = time(15, 15), time(15, 25)
MINUTE = timedelta(minutes=1)


class NotReady(Exception):
    """The mark's snapshot or the bar before it is not in the store yet: ask again next cycle."""


def selected(version) -> bool:
    return version == KEY


def mark_at(now: datetime) -> Optional[datetime]:
    """The 5-minute mark `now` (IST, naive) belongs to, or None outside 09:15..15:25."""
    m = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
    if m.time() < core.FIRST_MARK:
        return None
    return min(m, datetime.combine(now.date(), core.LAST_MARK))


def reference(day: str, kite=None, frame=None) -> dict:
    """The day's locked inputs: official previous close and its session. Raises BnAlphaInputError when Kite cannot
    give the official close (the book's collector fallback is not traded live)."""
    close, close_date, source = core.prev_close(day, kite)
    if source != "kite_daily":
        raise core.BnAlphaInputError("official previous Bank Nifty close not available from Kite")
    return {"day": day, "close": close, "close_date": close_date}


def inputs(day: str, mark: datetime, ref: dict, strict: bool = True) -> dict:
    """The session up to and including `mark`, as the book sees it (live timing). Raises NotReady while the
    snapshot of `mark` or the spot bar of the minute before it is missing. `strict` also waits when the snapshot
    holds fewer of the range's strikes than an earlier mark did (it may still be being written); after that a
    missing strike counts 0, as in the book."""
    frame = core.options_frame(day)
    if frame.empty:
        raise NotReady("no option rows yet")
    expiry = core.nearest_expiry(frame["expiry"].astype(str).str.upper().unique(), day)
    if expiry is None:
        raise core.BnAlphaInputError(f"No live {UNDERLYING} expiry on {day}")
    base, base_date = core.baseline(day, expiry)
    if base_date < ref["close_date"]:            # a file dated on a holiday after it holds the same settled OI
        raise core.BnAlphaInputError(f"baseline is from {base_date}, the previous session was {ref['close_date']}")
    bars = dict(core.spot_bars(day))
    if mark not in bars:
        before = bars.get(mark - MINUTE)
        if before is None:
            if mark.time() != core.FIRST_MARK:
                raise NotReady(f"no spot bar for {(mark - MINUTE):%H:%M}")
            raise NotReady("first bar not in yet")
        bars[mark] = (before[3],) * 4            # only lists the mark: live timing reads minute T-1
    inp = core.session_inputs(day, close=ref["close"], frame=frame, bars=bars, base=base, now=mark + MINUTE)
    if not inp["marks"] or inp["marks"][-1] != mark:
        raise NotReady(f"no option snapshot for {mark:%H:%M}")
    legs = _legs(inp)
    if strict and len(legs) > 1 and legs[-1] < max(legs[:-1]):
        raise NotReady(f"snapshot {mark:%H:%M} has {legs[-1]} of {max(legs[:-1])} strikes")
    if len(inp["marks"]) > 1 and mark - MINUTE not in bars:
        raise NotReady(f"no spot bar for {(mark - MINUTE):%H:%M}")
    return book.live_timing(inp, bars)


def _legs(inp: dict) -> list[int]:
    """In-range option legs present at each mark."""
    count = {m: 0 for m in inp["marks"]}
    for (m, strike, _typ) in inp["quotes"]:
        if m in count and inp["range_lo"] <= strike <= inp["range_hi"]:
            count[m] += 1
    return [count[m] for m in inp["marks"]]


def entry_signal(inp: dict) -> Optional[dict]:
    """The day's one entry when it is at the last mark of `inp`, else None. An entry at an earlier mark has used the
    day, whether or not it was traded."""
    closed, opened = book.simulate(dict(inp, session_done=False), stop_pts=STOP_PTS)
    if closed or not opened or opened["entry_ts"] != inp["marks"][-1]:
        return None
    if opened["entry_ts"].time() > LAST_ENTRY:
        return None
    spot, side = float(opened["entry_spot"]), opened["side"]
    strike = int(round(spot / core.STRIKE_STEP) * core.STRIKE_STEP)
    bid, ask, symbol = inp["quotes"].get((opened["entry_ts"], float(strike), "ce" if side == "CALL" else "pe"),
                                         (None, None, None))
    return {"mark": opened["entry_ts"], "side": side, "spot": spot, "alpha": float(opened["entry_alpha"]),
            "strike": strike, "ask": float(ask) if ask and ask > 0 else None, "symbol": symbol}


def review(inp: dict, entry_mark: datetime, side: str, entry_spot: float) -> dict:
    """The open trade at the last mark: {"exit": reason} when the book's rule has closed it at this or an earlier
    mark, else {"exit": None, "level": spot level to sell at, "level_reason": "SPOT_STOP" | "TRAIL"} for the minutes
    until the next mark. Same order of checks as the book's simulate()."""
    pos = 1 if side == "CALL" else -1
    alpha, high, low, marks = inp["alpha"], inp["win_high"], inp["win_low"], inp["marks"]
    best, entry = float(entry_spot), float(entry_spot)
    for i, mark in enumerate(marks):
        if mark <= entry_mark:
            continue
        level, reason = level_for(entry, best, pos)
        if (pos == 1 and low[i] <= level) or (pos == -1 and high[i] >= level):
            return {"exit": reason, "mark": mark}
        seen = high[i] if pos == 1 else low[i]
        if seen == seen:                              # not NaN (a mark with no bars before it)
            best = max(best, float(seen)) if pos == 1 else min(best, float(seen))
        if abs(alpha[i]) <= core.ALPHA_SKIP:
            if alpha[i] * pos >= core.ALPHA_TGT:
                return {"exit": "ALPHA_TGT", "mark": mark}
            if alpha[i] * pos <= core.ALPHA_SL:
                return {"exit": "ALPHA_SL", "mark": mark}
    level, reason = level_for(entry, best, pos)
    return {"exit": None, "level": level, "level_reason": reason, "best": best}


def level_for(entry: float, best: float, pos: int) -> tuple[float, str]:
    """The nearer of the fixed stop and, once armed, the trail."""
    fixed = entry - STOP_PTS * pos
    if (best - entry) * pos >= TRAIL_ARM:
        return best - TRAIL_DIST * pos, "TRAIL"       # at least 50 ahead of entry: always nearer than the stop
    return fixed, "SPOT_STOP"


_BROKER_SYMBOL = re.compile(r"^BANKNIFTY\d{2}([A-Z]{3})(\d{2})(\d{5})(CE|PE)$")


def kite_from_broker(symbol: str) -> str:
    """Angel's BANKNIFTY29DEC2659500PE -> Kite's BANKNIFTY26DEC59500PE (monthly contracts only); else unchanged."""
    m = _BROKER_SYMBOL.match(str(symbol or "").strip().upper())
    return f"BANKNIFTY{m.group(2)}{m.group(1)}{m.group(3)}{m.group(4)}" if m else symbol


def touched(spot: Optional[float], level: float, side: str) -> bool:
    return spot is not None and (spot <= level if side == "CALL" else spot >= level)
