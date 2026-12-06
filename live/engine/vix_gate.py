"""Nifty Scalper V5 guard's two entry rules, shared by the paper book (labs proposer_nifty_tracker) and the live runner
(live/proposer_runner.py). Pure apart from LiveVix's broker read; places no orders.

  one_loss_stop - no new entry after today's first trade that closed with a net loss (after charges).
  vix_gate      - no new entry once the highest India VIX close of today's complete 1-min bars from 09:15 is above
                  VIX_MAX (sticky: it never reopens that day), or when the VIX is unknown or stale. A bar is stamped at
                  the minute it opens and is complete one minute later: the 10:00 bar counts from 10:01. The forming
                  bar never counts.
An open trade always runs to its own exit. Vipin, 2026-12-06 (alphaIMB research/experiments/
2026-12-04_scalper_v5_loss_stop: floor40_vix_check.py, vix_gate2.py).
"""
from __future__ import annotations

import logging
import time as _time
from datetime import datetime, time, timedelta, timezone
from typing import Callable, Iterable, Mapping, Optional

log = logging.getLogger("live.vix_gate")
_IST = timezone(timedelta(hours=5, minutes=30))

VIX_TOKEN = 264969                     # NSE:INDIA VIX (Kite)
VIX_MAX = 16.0
SESSION_OPEN = time(9, 15)
# The newest complete bar may lag the clock by this much before the VIX counts as unknown.
MAX_LAG = timedelta(minutes=3)
REASON_ONE_LOSS = "one_loss_stop"
REASON_VIX = "vix_gate"


def complete_bars(rows: Iterable[tuple[datetime, float]], upto: datetime) -> dict[datetime, float]:
    """{bar start: close} of the bars complete at `upto` (start + 1 min <= upto), tz-naive IST."""
    upto = upto.replace(tzinfo=None)
    return {t: float(c) for t, c in rows if t + timedelta(minutes=1) <= upto and c is not None and float(c) > 0}


def sticky_high(bars: Mapping[datetime, float], now: datetime) -> Optional[float]:
    """The highest close of `now`'s session's complete bars from 09:15, or None when there is none or the newest one
    is more than MAX_LAG older than the bar that completed at the start of this minute."""
    now = now.replace(tzinfo=None)
    need = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
    seen = [(t, c) for t, c in bars.items()
            if t.date() == now.date() and t.time() >= SESSION_OPEN and t <= need]
    if not seen:
        return None
    if need - max(t for t, _ in seen) > MAX_LAG:
        return None
    return max(c for _, c in seen)


def block_reason(day_nets: Iterable[Optional[float]], vix_high: Optional[float],
                 vix_max: float = VIX_MAX) -> Optional[str]:
    """Why a fresh entry is held, or None. `day_nets`: today's closed trades' net P&L (None = still open)."""
    if any(n is not None and float(n) < 0 for n in day_nets):
        return REASON_ONE_LOSS
    if vix_high is None or vix_high > vix_max:
        return REASON_VIX
    return None


class LiveVix:
    """Today's India VIX 1-min closes from the Kite data session, re-read when a gate needs a minute it does not have
    yet (at most every refresh_s). `fetch(start, end)` returns Kite historical rows (dicts with date and close)."""

    def __init__(self, fetch: Callable[[datetime, datetime], list] | None = None, refresh_s: float = 15.0,
                 clock: Callable[[], float] = _time.monotonic):
        self._fetch, self.refresh_s, self._clock = fetch or _kite_fetch, refresh_s, clock
        self.day, self.bars, self._last = None, {}, float("-inf")

    def high(self, now: datetime) -> Optional[float]:
        now = now.replace(tzinfo=None)
        if self.day != now.date():
            self.day, self.bars, self._last = now.date(), {}, float("-inf")
        need = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
        if (not self.bars or max(self.bars) < need) and self._clock() - self._last >= self.refresh_s:
            self._last = self._clock()
            start = datetime.combine(now.date(), SESSION_OPEN)
            try:
                rows = self._fetch(start, now + timedelta(minutes=1)) or []
            except Exception as e:                                # noqa: BLE001 - unknown VIX holds the entry
                log.warning("India VIX read failed: %s", type(e).__name__)
                rows = []
            parsed = []
            for r in rows:
                ts = r.get("date")
                if getattr(ts, "tzinfo", None) is not None:
                    ts = ts.astimezone(_IST).replace(tzinfo=None)
                if isinstance(ts, datetime):
                    parsed.append((ts, r.get("close")))
            self.bars.update(complete_bars(parsed, now))
        return sticky_high(self.bars, now)


def _kite_fetch(start: datetime, end: datetime) -> list:
    from auth.session_manager import get_kite
    return get_kite().historical_data(VIX_TOKEN, start, end, "minute")

