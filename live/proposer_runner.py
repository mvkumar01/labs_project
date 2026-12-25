"""SENSEX Proposer live runner - its own always-on PA task (pa_proposer_runner.py).

Runs only connections whose strategy_version is the Proposer (live_runner skips them), and
reuses everything that protects real money in the NIFTY path: live_executor's mode machine,
gates, idempotent order ledger and pre-SELL long check; live_service trade state, P&L buckets
and daily-loss halt; the broker adapters (switched to BFO/SENSEX per connection).

Per cycle (1 s while a position is open, 2 s flat):
  1. the Predictor feed publishes a print every 5 min from the collector's SENSEX bars
     (drift + 5-class, live/engine/proposer_predictor.py; regime from the opening gap, measured
     at the close of the broker's 09:15 candle);
  2. each Proposer connection evaluates live/engine/proposer_engine.py on the latest print,
     the live SENSEX spot and the held option's live price (labs Kite data session);
  3. ENTER -> IOC BUY of ATM +/- 200 ITM, nearest weekly, priced from the ask after the gates;
     EXIT  -> marketable DAY SELL; 15:25 IST flat.
DRY_RUN never reaches a broker order call (live_executor short-circuits it).
"""
from __future__ import annotations

import io
import json
import logging
import math
import os
import tarfile
import threading
import time
import uuid
from datetime import date, datetime, time as dtime, timedelta, timezone
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from config.labs_config import ARCHIVE_DIR, DATA_DIR, SHARED_LIVE_DIR, UNDERLYINGS
from storage.live_db import get_live_conn, init_live_db
from live import live_executor as ex
from live.brokers import order_transport as ot
from live import live_runner as lr
from live import live_service as svc
from live import strategy_slots as slots
from live import hand_close
from live import proposer_sizing as sizing
from live.engine import entry_blocks as eb
from live.engine import vix_gate as vg
from live.engine import oi_unwind_engine as oi
from live.engine import proposer_engine as pe
from live.engine import proposer_predictor as pp
from live.engine import proposer_reverse as reverse_v3
from live.engine import proposer_strike as ps
from live.notify import notify_telegram
from market_data import tick_feed
from market_data.expiry import expiry_code_from_symbol, select_expiry_code

log = logging.getLogger("live.proposer_runner")

UNDERLYING, SEGMENT, LOT_SIZE = "SENSEX", "BFO", 20


@dataclass(frozen=True)
class Instrument:
    underlying: str
    segment: str
    lot_size: int
    spot_key: str
    kite_token: int


SENSEX_I = Instrument("SENSEX", "BFO", 20, "BSE:SENSEX", 265)
NIFTY_I = Instrument("NIFTY", "NFO", int(UNDERLYINGS["NIFTY"]["lot_size"]), "NSE:NIFTY 50", 256265)


def instrument_for(strategy_version) -> Instrument:
    return NIFTY_I if strategy_version in pe.NIFTY_VERSIONS else SENSEX_I


POLL_OPEN_S, POLL_FLAT_S = 1.0, 2.0
FAST_CYCLE_S = 0.25            # with a position open and ticks flowing: next tick, but no sooner than this
HEARTBEAT_EVERY_S = 2.0        # owner/ABI writes at most this often per connection (fast cycles)
TICKS_ON = os.environ.get("PROPOSER_TICKS", "1") != "0"
PRINT_EVERY_MIN = 5
ENTRY_CUTOFF = dtime(15, 20)
EOD_FLAT = dtime(15, 25)
STARTUP_ACT_SECS = 60          # a print older than this at boot is history, not a signal
SENSEX_KITE_TOKEN = 265
OPEN_BAR = dtime(9, 15)        # the gap regime reads this candle's close
OPEN_READY = dtime(9, 16, 10)  # ten seconds after it closes, so the broker serves it whole
OPEN_VERIFY_UNTIL = dtime(9, 20)   # ask the broker for it until then, afterwards the collector's bar
LAST_BAR = dtime(15, 29)     # the broker candle that closes at the official close (the collector ends at 15:28)
OPEN_RETRY_S = 15
# Strike choice: live/engine/proposer_strike.py (Sentinel's |delta| >= 0.60 rule, from 2026-10-16).
SLOW_CYCLE_S = 5.0             # a cycle this long is logged with the time each step took
# Print clocks, by strategy version: every PRINT_EVERY_MIN minutes, or every 3 minutes for Nifty Scalper V3.
# Both print first once seven completed 1-min bars exist (09:22); each clock's prints have their own table.
PRINT_CLOCK_5MIN, PRINT_CLOCK_3MIN = "5min", "3min"
PRINT_GAP_S = {PRINT_CLOCK_5MIN: PRINT_EVERY_MIN * 60.0, PRINT_CLOCK_3MIN: 180.0}
# The 3-minute clock prints on fixed slots, 09:22:25 and every three minutes after, as the paper books do
# (proposer_px_tracker.PRINT_LAG_S). Timed from the previous print instead, every slow cycle pushed all later prints
# back: 14 Dec 2026 printed at 10:07:53, 28 s after paper, and bought after paper had already sold at its target.
PRINT_SLOT_FIRST = {PRINT_CLOCK_3MIN: dtime(9, 22, 25)}
SLOT_BAR_WAIT_S = 15.0         # a slot waits this long for the minute before it (broker candle, else collector)
CANDLE_RETRY_S = 1.0           # the broker's candle for that minute is asked for at most this often
SLOT_RESTART_LATE_S = 60.0     # a restart still takes the slot it landed in when it is no later than this
PRINTS_TABLE = {PRINT_CLOCK_5MIN: "live_proposer_prints", PRINT_CLOCK_3MIN: "live_proposer_prints_3min"}
PRINT_CLOCK_BY_VERSION = {pe.STRATEGY_VERSION_NIFTY_SCALPER_V3: PRINT_CLOCK_3MIN,
                          pe.STRATEGY_VERSION_NIFTY_SCALPER_V3_REVERSE: PRINT_CLOCK_3MIN,
                          pe.STRATEGY_VERSION_NIFTY_SCALPER_V4: PRINT_CLOCK_3MIN,
                          pe.STRATEGY_VERSION_NIFTY_SCALPER_V5_GUARD: PRINT_CLOCK_3MIN}
IST = timezone(timedelta(hours=5, minutes=30))


def now_ist() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


# ═══════════════════════════════════════════════════════════════ prints table ══
def ensure_schema(conn=None) -> None:
    own = conn is None
    conn = conn or get_live_conn()
    try:
        with conn:
            for table in PRINTS_TABLE.values():
                conn.execute(
                    f"CREATE TABLE IF NOT EXISTS {table} ("
                    " asof TEXT PRIMARY KEY, trade_date TEXT NOT NULL, regime TEXT, regime_conf REAL,"
                    " x5 TEXT, x5_conf REAL, probs_json TEXT, drift_state TEXT, drift_dist REAL,"
                    " drift_slope REAL, source TEXT, created_at TEXT)")
    finally:
        if own:
            conn.close()


def ensure_regime_schema(conn=None) -> None:
    own = conn is None
    conn = conn or get_live_conn()
    try:
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS live_proposer_regimes ("
                " trade_date TEXT NOT NULL, source TEXT NOT NULL, regime TEXT, p_bull REAL,"
                " p_bear REAL, p_chop REAL, confidence REAL, trigger TEXT, payload_json TEXT,"
                " created_at TEXT, PRIMARY KEY (trade_date, source))")
    finally:
        if own:
            conn.close()


def save_regime(trade_date: str, source: str, out: dict, conn=None) -> None:
    own = conn is None
    conn = conn or get_live_conn()
    try:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO live_proposer_regimes VALUES (?,?,?,?,?,?,?,?,?,?)",
                (trade_date, source, out.get("regime"), out.get("p_bull"), out.get("p_bear"),
                 out.get("p_chop"), out.get("confidence"), out.get("trigger"),
                 json.dumps(out, default=str), datetime.now(timezone.utc).isoformat()))
    finally:
        if own:
            conn.close()


def get_regime(trade_date: str, source: str, conn=None) -> dict | None:
    own = conn is None
    conn = conn or get_live_conn()
    try:
        row = conn.execute("SELECT payload_json FROM live_proposer_regimes WHERE trade_date=? AND source=?",
                           (trade_date, source)).fetchone()
        return json.loads(row[0]) if row else None
    finally:
        if own:
            conn.close()


def regime_source() -> str:
    """Which daily regime drives entries: 'gap' (default) or 'deepseek' (falls back to gap)."""
    return (os.environ.get("PROPOSER_REGIME_SOURCE") or "gap").strip().lower()


def save_print(p: dict, conn=None, table: str = PRINTS_TABLE[PRINT_CLOCK_5MIN]) -> None:
    own = conn is None
    conn = conn or get_live_conn()
    try:
        with conn:
            conn.execute(
                f"INSERT OR IGNORE INTO {table} VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (p["x5_asof"], p["trade_date"], p["regime"], p.get("regime_conf"), p["x5"],
                 p["x5_conf"], json.dumps(p.get("probs5") or {}), p.get("drift_state"),
                 p.get("drift_dist"), p.get("drift_slope"), p.get("source", "proposer_rules_v1"),
                 datetime.now(timezone.utc).isoformat()))
    finally:
        if own:
            conn.close()


def prints_today(trade_date: str, conn=None, table: str = PRINTS_TABLE[PRINT_CLOCK_5MIN]) -> list[dict]:
    own = conn is None
    conn = conn or get_live_conn()
    try:
        rows = conn.execute(f"SELECT * FROM {table} WHERE trade_date=? ORDER BY asof",
                            (trade_date,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        if own:
            conn.close()


# ═════════════════════════════════════════════════════════════ market reads ══
class KiteMarket:
    """Read-only SENSEX market data from the labs Kite data session (never the broker)."""

    def _kite(self):
        from auth.session_manager import get_kite
        return get_kite()

    def spot(self, profile: Instrument = SENSEX_I) -> float | None:
        try:
            return float(self._kite().ltp(profile.spot_key)[profile.spot_key]["last_price"])
        except Exception as e:
            log.warning("SENSEX spot read failed: %s", type(e).__name__)
            return None

    def spots(self) -> dict[str, float | None]:
        """Both signal and execution spots in one broker read."""
        try:
            quotes = self._kite().ltp([SENSEX_I.spot_key, NIFTY_I.spot_key])
            return {p.underlying: float(quotes.get(p.spot_key, {}).get("last_price") or 0) or None
                    for p in (SENSEX_I, NIFTY_I)}
        except Exception as e:
            log.warning("paired spot read failed: %s", type(e).__name__)
            return {}

    def quote(self, symbol: str, profile: Instrument = SENSEX_I) -> dict | None:
        """{'ltp', 'bid', 'ask'} for a SENSEX option, or None."""
        q = self._raw_quote(symbol, profile)
        return None if q is None else _quote_fields(q)

    def _raw_quote(self, symbol: str, profile: Instrument) -> dict | None:
        key = f"{profile.segment}:{symbol}"
        try:
            return self._kite().quote(key)[key]
        except Exception as e:
            log.warning("quote failed %s: %s", symbol, type(e).__name__)
            return None


def _quote_fields(q: dict) -> dict:
    depth = q.get("depth") or {}
    bids = [float(x.get("price") or 0) for x in depth.get("buy") or [] if float(x.get("price") or 0) > 0]
    asks = [float(x.get("price") or 0) for x in depth.get("sell") or [] if float(x.get("price") or 0) > 0]
    return {"ltp": float(q.get("last_price") or 0) or None,
            "bid": max(bids) if bids else None, "ask": min(asks) if asks else None}


class TickMarket(KiteMarket):
    """KiteMarket with the Kite websocket in front (market_data/tick_feed.py): index and held-option prices
    from ticks while they are fresh, the REST read when the feed is down, stale or not yet subscribed.
    The option's instrument token comes from its first REST quote, which also subscribes it."""

    REPORT_EVERY_S = 300.0

    def __init__(self, feed: tick_feed.TickFeed | None = None):
        self.feed = feed or tick_feed.TickFeed(self._credentials)
        self._tokens: dict[str, int] = {}
        self.reads = {"tick": 0, "rest": 0}
        self._reported = time.monotonic()

    def _credentials(self):
        kite = self._kite()
        return kite.api_key, kite.access_token

    def _count(self, kind: str) -> None:
        self.reads[kind] += 1
        if time.monotonic() - self._reported >= self.REPORT_EVERY_S:
            log.info("tick feed live=%s reads tick=%d rest=%d", self.feed.live(),
                     self.reads["tick"], self.reads["rest"])
            self.reads, self._reported = {"tick": 0, "rest": 0}, time.monotonic()

    def _tick_spot(self, profile: Instrument) -> float | None:
        self.feed.watch(profile.kite_token, always=True)
        p = self.feed.price(profile.kite_token)
        return (p or {}).get("ltp")

    def spot(self, profile: Instrument = SENSEX_I) -> float | None:
        x = self._tick_spot(profile)
        self._count("tick" if x else "rest")
        return x or super().spot(profile)

    def spots(self) -> dict[str, float | None]:
        out = {p.underlying: self._tick_spot(p) for p in (SENSEX_I, NIFTY_I)}
        if all(out.values()):
            self._count("tick")
            return out
        self._count("rest")
        return super().spots()

    def spot_at(self, when: datetime, profile: Instrument) -> float | None:
        """The index at IST second `when` (the last 90 s) from the ticks, or None."""
        return self.feed.price_at(profile.kite_token, when.replace(tzinfo=IST).timestamp())

    def minute_open(self, minute: datetime, upto: datetime, profile: Instrument) -> float | None:
        """The index's first tick in IST minute `minute`, received no later than `upto`, or None."""
        start = minute.replace(tzinfo=IST).timestamp()
        return self.feed.first_between(profile.kite_token, start, min(start + 60, upto.replace(tzinfo=IST).timestamp()))

    def quote(self, symbol: str, profile: Instrument = SENSEX_I) -> dict | None:
        key = f"{profile.segment}:{symbol}"
        token = self._tokens.get(key)
        if token is not None:
            self.feed.watch(token)
            p = self.feed.price(token)
            if p and p["ltp"] and (p["bid"] or p["ask"]):
                self._count("tick")
                return p
        self._count("rest")
        q = self._raw_quote(symbol, profile)
        if q is None:
            return None
        if q.get("instrument_token"):
            self._tokens[key] = int(q["instrument_token"])
            self.feed.watch(self._tokens[key])
        return _quote_fields(q)

    def ticking(self) -> bool:
        return self.feed.live()

    def wait_tick(self, timeout: float) -> bool:
        return self.feed.wait(timeout)


def broker_open_candle(day: date, token: int = SENSEX_KITE_TOKEN) -> dict | None:
    """The broker's completed 09:15 one-minute SENSEX candle (open/high/low/close), or None."""
    from auth.session_manager import get_kite
    start = datetime.combine(day, OPEN_BAR)
    try:
        # through the next minute: a request that ends inside the candle returns it cut short
        rows = get_kite().historical_data(token, start, start + timedelta(minutes=1), "minute")
    except Exception as e:
        log.warning("09:15 candle read failed: %s", type(e).__name__)
        return None
    for c in rows or []:
        ts = c.get("date")
        if getattr(ts, "tzinfo", None) is not None:
            ts = ts.astimezone(IST).replace(tzinfo=None)
        if ts == start and float(c.get("close") or 0) > 0:
            return {k: float(c[k]) for k in ("open", "high", "low", "close")}
    return None


def day_move(bars: list, open_ref: float | None = None) -> float | None:
    """SENSEX's last completed 1-min close minus the 09:15 close - the with-the-day entry filter's
    input. `open_ref` is the 09:15 close the gap rule decided on (the broker's candle); without it
    the collector's own 09:15 bar is used. None when either price is missing."""
    if not bars:
        return None
    ref = open_ref or next((c for t, c in bars if t.time() == OPEN_BAR), None)
    return None if not ref else float(bars[-1][1]) - float(ref)


# ════════════════════════════════════════════════════════════ predictor feed ══
def _read_bars(path: Path) -> list[tuple[datetime, float]]:
    f = pd.read_csv(path)
    f["ts"] = pd.to_datetime(f["timestamp"].astype(str).str.slice(0, 19))
    f = f.drop_duplicates("ts").sort_values("ts")
    return [(t.to_pydatetime(), float(c)) for t, c in zip(f["ts"], f["close"])]


def spot_bars(day: date) -> list[tuple[datetime, float]]:
    """Collector SENSEX 1-min bars for a session: live dir first, then the day's archive."""
    live = DATA_DIR / f"{day.isoformat()}_{UNDERLYING}_spot_1min.csv"
    if live.is_file():
        return _read_bars(live)
    tar = ARCHIVE_DIR / f"{day.isoformat()}.tar.gz"
    if tar.is_file():
        with tarfile.open(tar) as tf:
            m = next((x for x in tf.getmembers() if x.name.endswith(f"_{UNDERLYING}_spot_1min.csv")), None)
            if m is not None:
                tmp = pd.read_csv(io.BytesIO(tf.extractfile(m).read()))
                tmp["ts"] = pd.to_datetime(tmp["timestamp"].astype(str).str.slice(0, 19))
                tmp = tmp.drop_duplicates("ts").sort_values("ts")
                return [(t.to_pydatetime(), float(c)) for t, c in zip(tmp["ts"], tmp["close"])]
    return []


class SessionBars:
    """Today's completed SENSEX 1-min closes for the bar exit, available as a minute rolls over.

    The collector's bar file is the source. The runner also remembers the last spot it polled in
    each minute, and uses it for minutes after the collector's latest bar, so the exit does not
    wait for the collector to write the minute that just closed. Restart-safe: the collector
    file refills the session."""
    REFRESH_S = 3.0

    def __init__(self, bars_fn=None):
        self.bars_fn = bars_fn
        self.day: date | None = None
        self.polled: dict[datetime, float] = {}
        self._bars: list[tuple[datetime, float]] = []
        self._read_at: datetime | None = None

    def note(self, now: datetime, spot: float | None) -> None:
        if self.day != now.date():
            self.day, self.polled, self._bars, self._read_at = now.date(), {}, [], None
        if spot:
            self.polled[now.replace(second=0, microsecond=0)] = float(spot)

    def completed(self, now: datetime) -> list[tuple[datetime, float]]:
        current = now.replace(second=0, microsecond=0)
        if self._read_at is None or (now - self._read_at).total_seconds() >= self.REFRESH_S:
            try:
                self._bars = (self.bars_fn or spot_bars)(now.date())
            except Exception as e:
                log.warning("spot bars read failed: %s", type(e).__name__)
            self._read_at = now
        bars = [b for b in self._bars if b[0] < current]
        last = bars[-1][0] if bars else None
        extra = sorted((m, px) for m, px in self.polled.items()
                       if m < current and (last is None or m > last))
        return bars + extra


def entry_time_ist(entry_time_utc: str | None) -> datetime | None:
    """The stored entry fill time (UTC ISO) as a naive IST datetime, the runner's clock; None when unreadable."""
    try:
        t = datetime.fromisoformat(str(entry_time_utc))
    except (TypeError, ValueError):
        return None
    return t.astimezone(IST).replace(tzinfo=None) if t.tzinfo is not None else t


def entry_bar_index(bars: list[tuple[datetime, float]], entry_time_utc: str | None) -> int | None:
    """Index of the 1-min bar the entry happened in (len(bars) while that bar is still forming)."""
    try:
        t = datetime.fromisoformat(str(entry_time_utc))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is not None:
        t = t.astimezone(IST).replace(tzinfo=None)
    t = t.replace(second=0, microsecond=0)
    return next((i for i, b in enumerate(bars) if b[0] >= t), len(bars))


def official_close(symbol: str, day: str, bars: list) -> list:
    """A past session's collector bars ending at the broker's 15:29 candle - the official close - in place of the
    collector's last bar (15:28). labs/engine/kite_index.py; unchanged when the broker cannot be reached."""
    if not bars:
        return bars
    try:
        from labs.engine import kite_index
        return kite_index.with_last_bar(symbol, day, bars)
    except Exception as e:
        log.warning("%s %s 15:29 candle read failed: %s", symbol, day, type(e).__name__)
        return bars


def _closes_at_1529(bars: list) -> bool:
    return bool(bars) and bars[-1][0].time() == LAST_BAR


def nifty_bars(day: str) -> list[tuple]:
    """Collector NIFTY 1-min bars (t, o, h, l, c) - the paper book's source."""
    from labs.engine.proposer_nifty_tracker import nifty_bars as read
    return read(day)


def broker_candle(minute: datetime, token: int = NIFTY_I.kite_token) -> tuple | None:
    """The broker's finished 1-min candle starting at `minute` (o, h, l, c) - the collector's own source - or None."""
    from auth.session_manager import get_kite
    try:
        rows = get_kite().historical_data(token, minute, minute + timedelta(minutes=1), "minute")
    except Exception as e:
        log.warning("%s candle read failed: %s", minute.time(), type(e).__name__)
        return None
    for c in rows or []:
        ts = c.get("date")
        if getattr(ts, "tzinfo", None) is not None:
            ts = ts.astimezone(IST).replace(tzinfo=None)
        if ts == minute and float(c.get("close") or 0) > 0:
            return tuple(float(c[k]) for k in ("open", "high", "low", "close"))
    return None


def entry_block(now: datetime, side: str, spot: float, cache: dict, bars_fn=None, candle_fn=None) -> str | None:
    """Nifty Scalper V4: why a fresh ENTER is held (live/engine/entry_blocks.py), or None. CPR from the previous
    session's collector bars (none found: that block passes). The candle is the one that finished at the start of
    this minute, from the collector's file as the paper book reads it, else the broker's own candle; when neither
    has it yet the entry is held ("candle_unknown") rather than judged on an older candle."""
    official = bars_fn is None                   # the real collector files: the previous session ends at 15:29
    bars_fn, candle_fn = bars_fn or nifty_bars, candle_fn or broker_candle
    day = now.date()
    cpr = cache.get(day)
    if cpr is None:
        cpr_bars = (lambda d: official_close("NIFTY", d, bars_fn(d))) if official else bars_fn
        cpr = eb.previous_cpr(day, cpr_bars)
        if cpr:
            cache.clear()
            cache[day] = cpr
    if eb.cpr_room_blocked(side, spot, cpr):
        return eb.REASON_CPR
    minute = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
    if minute.time() < OPEN_BAR:
        return None
    try:
        bars = bars_fn(day.isoformat())
    except Exception as e:
        log.warning("NIFTY bars read failed: %s", type(e).__name__)
        bars = []
    candle = next((tuple(b[1:5]) for b in bars if b[0].replace(second=0, microsecond=0) == minute), None)
    if candle is None:
        candle = candle_fn(minute)
    if candle is None:
        return "candle_unknown"
    return eb.REASON_CANDLE if eb.small_body(*candle) else None


STAND_DOWN_KEY = "stand_down_day"


def forming_open(judged: datetime, market, profile: Instrument = NIFTY_I, candle_fn=None) -> float | None:
    """The open of the 1-min NIFTY candle forming at `judged`: the first index tick of that minute, else the broker's
    candle for the minute (the collector's source, cut short while it forms); None when neither has it."""
    minute = judged.replace(second=0, microsecond=0)
    read = getattr(market, "minute_open", None)
    first = read(minute, judged, profile) if read is not None else None
    if first:
        return float(first)
    candle = (candle_fn or broker_candle)(minute)
    return float(candle[0]) if candle and candle[0] else None


def stand_down(user_id: str, conn_id: str, trade_date: str, dry_run: bool, judged: datetime, side: str, spot: float,
               market, open_fn=None) -> str | None:
    """Nifty Scalper V5 guard stand-down: why a fresh ENTER is held, or None. Once an entry's forming candle is against
    it the day takes no more entries; the day is stored on the connection (per mode), so a restart keeps it. An
    unknown forming open holds this entry only."""
    day = f"{trade_date}|{'dry' if dry_run else 'live'}"
    if svc.get_config(user_id, conn_id, STAND_DOWN_KEY) == day:
        return eb.REASON_STAND_DOWN
    minute_open = (open_fn or forming_open)(judged, market)
    if minute_open is None:
        return eb.REASON_FORMING_UNKNOWN
    if eb.forming_against(side, spot, minute_open):
        svc.set_config(user_id, conn_id, STAND_DOWN_KEY, day)
        log.warning("stand-down: %s entry with the forming candle against it (NIFTY %.2f, minute open %.2f at %s); "
                    "no more entries today | conn=%s", side, spot, minute_open, judged.strftime("%H:%M:%S"), conn_id)
        return eb.REASON_STAND_DOWN
    return None


def guard_block(user_id: str, conn_id: str, trade_date: str, dry_run: bool, now: datetime, ctx: dict,
                trades_fn=None) -> tuple[str | None, float | None]:
    """Nifty Scalper V5 guard: (why a fresh ENTER is held, India VIX high) - live/engine/vix_gate.py. The one-loss stop
    reads today's closed trades of this connection in this mode (net after charges); the VIX is today's highest complete
    1-min close (unknown -> held)."""
    today, _ = (trades_fn or _today_trades)(user_id, conn_id, trade_date, dry_run)
    if vg.block_reason([t.get("net_pnl") for t in today], 0.0) == vg.REASON_ONE_LOSS:
        return vg.REASON_ONE_LOSS, None
    vix = ctx.setdefault("vix", vg.LiveVix()).high(now)
    return vg.block_reason([], vix), vix


def option_chain(day: date, profile: Instrument = SENSEX_I, next_expiry: bool = False,
                 before: datetime | None = None) -> pd.DataFrame:
    """Latest minute of today's collector SENSEX option chain (nearest expiry rows only).
    `next_expiry` takes the nearest one strictly after today, on every index. `before`: the latest
    snapshot stamped before that minute (a complete one; the collector may be writing the next)."""
    path = SHARED_LIVE_DIR / day.isoformat() / f"{profile.underlying}_options_1min.csv"
    if not path.is_file():
        return pd.DataFrame()
    f = pd.read_csv(path, usecols=["timestamp", "tradingsymbol", "strike", "option_type",
                                   "expiry", "ltp", "oi", "spot"])
    if before is not None:
        f = f[f["timestamp"].astype(str).str.slice(0, 19) < before.strftime("%Y-%m-%d %H:%M:%S")]
    if f.empty:
        return f
    f = f[f["timestamp"] == f["timestamp"].max()].copy()
    f["expiry"] = f["expiry"].astype(str).str.upper()
    if next_expiry:
        code = oi.next_expiry_code(f["expiry"].unique(), day, profile.underlying)
    else:
        code = (ps.nifty_expiry_code(f["expiry"].unique(), day) if profile == NIFTY_I
                else select_expiry_code(f["expiry"].unique(), day, "nearest_weekly"))
    return f[f["expiry"] == code] if code else pd.DataFrame()


def collector_open(day: date, profile: Instrument) -> float | None:
    """Only the collector's exact 09:15 candle open can substitute for the broker candle."""
    path = DATA_DIR / f"{day.isoformat()}_{profile.underlying}_spot_1min.csv"
    try:
        frame = pd.read_csv(path, usecols=["timestamp", "open"])
        row = frame[frame["timestamp"].astype(str).str.slice(0, 19) ==
                    datetime.combine(day, OPEN_BAR).isoformat(sep=" ")]
        if row.empty:
            # Collector snapshots may use ISO 'T' rather than a space.
            stamps = pd.to_datetime(frame["timestamp"].astype(str).str.slice(0, 19), errors="coerce")
            row = frame[stamps == datetime.combine(day, OPEN_BAR)]
        value = float(row["open"].iloc[0]) if not row.empty else 0.0
        return value if value > 0 else None
    except (OSError, ValueError, KeyError, IndexError):
        return None


def opening_ratio(now: datetime, cache: dict) -> float | None:
    """Resolve once per day, retry slowly while unavailable; never invent a scaling ratio."""
    if now.time() < OPEN_READY:
        return None
    day = now.date()
    state = cache.setdefault(day, {})
    if state.get("ratio"):
        return state["ratio"]
    if state.get("retry_at") and now < state["retry_at"]:
        return None
    state["retry_at"] = now + timedelta(seconds=OPEN_RETRY_S)
    values = []
    for p in (SENSEX_I, NIFTY_I):
        candle = broker_open_candle(day, p.kite_token)
        values.append((candle or {}).get("open") or collector_open(day, p))
    if all(v and float(v) > 0 for v in values):
        ratio = float(values[1]) / float(values[0])
        if math.isfinite(ratio):
            state["ratio"] = ratio
            log.info("NIFTY opening ratio %s: %.8f (NIFTY=%s SENSEX=%s)", day, ratio, values[1], values[0])
            return ratio
    return None


def recent_day_closes(today: date, bars_fn=spot_bars, n: int = 60) -> list[tuple[float, float]]:
    """(first close, last close) of the last n sessions before today, for the regime base rates."""
    days, d = [], today - timedelta(days=1)
    while len(days) < n and d > today - timedelta(days=150):
        bars = bars_fn(d) if d.weekday() < 5 else []
        if bars:
            days.append((bars[0][1], bars[-1][1]))
        d -= timedelta(days=1)
    return days


class LlmRegimeJob:
    """Scores today's regime from overnight news with DeepSeek, once per weekday from 09:00.

    Runs in a background thread so a slow feed or API never stalls the trading loop; retries every
    2 minutes until 09:14. The result is stored in live_proposer_regimes (source 'deepseek'); it only
    drives trading when PROPOSER_REGIME_SOURCE=deepseek (shadow otherwise)."""
    START, LAST_TRY, RETRY_S = dtime(9, 0), dtime(9, 14), 120

    def __init__(self, fetch=None, score=None, bars_fn=spot_bars, store=save_regime,
                 lookup=get_regime, spawn: bool = True):
        from live.engine import proposer_regime_llm as rl
        self.fetch, self.score = fetch or rl.fetch_news, score or rl.daily_regime
        self.bars_fn, self.store, self.lookup, self.spawn = bars_fn, store, lookup, spawn
        self.done: set[str] = set()
        self.running = False
        self.last_try: datetime | None = None
        self._warned = False

    def step(self, now: datetime) -> None:
        if not os.environ.get("DEEPSEEK_API_KEY"):
            if not self._warned:
                log.info("DEEPSEEK_API_KEY not set - LLM regime disabled (gap rule only)")
                self._warned = True
            return
        if now.weekday() >= 5 or not (self.START <= now.time() <= self.LAST_TRY):
            return
        day = now.date().isoformat()
        if day in self.done or self.running:
            return
        if self.last_try is not None and (now - self.last_try).total_seconds() < self.RETRY_S:
            return
        if self.lookup(day, "deepseek"):
            self.done.add(day)
            return
        self.last_try, self.running = now, True
        if self.spawn:
            threading.Thread(target=self.run_now, args=(now,), daemon=True, name="proposer-regime").start()
        else:
            self.run_now(now)

    def run_now(self, now: datetime) -> dict | None:
        day = now.date().isoformat()
        try:
            items, skipped = self.fetch(now=now)
            from live.engine import proposer_regime_llm as rl
            br = rl.base_rates_from_days(recent_day_closes(now.date(), self.bars_fn))
            out = self.score(items, br)
            out.update(_n_headlines=len(items), _skipped_feeds=skipped, _base_rates=br,
                       _headlines=[it.get("title") for it in items[:15]])
            self.store(day, "deepseek", out)
            self.done.add(day)
            log.info("deepseek regime %s (bull %.2f bear %.2f chop %.2f conf %.2f) - %s",
                     out.get("regime"), *(float(out.get(k) or 0) for k in ("p_bull", "p_bear", "p_chop", "confidence")),
                     out.get("trigger"))
            return out
        except Exception as e:
            log.warning("deepseek regime failed (%s): %s", type(e).__name__, str(e)[:160])
            return None
        finally:
            self.running = False


class PredictorFeed:
    """Publishes Proposer prints on one print clock (PRINT_GAP_S): the first once 7 completed bars of
    today exist, then one every gap - counted from the previous print, or on fixed slots (PRINT_SLOT_FIRST)."""

    def __init__(self, bars_fn=spot_bars, chain_fn=option_chain, store=None,
                 store_regime=save_regime, lookup_regime=get_regime, open_fn=broker_open_candle,
                 clock: str = PRINT_CLOCK_5MIN, close_fn=None, candle_fn=None):
        self.clock = clock
        # the slotted clock prints on time: the minute before its slot comes from the broker's finished candle
        # (the collector's own source) when the collector has not written it yet
        self.candle_fn = candle_fn if candle_fn is not None else (
            (lambda m: broker_candle(m, SENSEX_KITE_TOKEN)) if bars_fn is spot_bars else None)
        self._candle_try: dict = {}
        # the previous session's last close is the broker's 15:29 candle (official_close) when the bars are the
        # collector's own files; injected bars (tests) are taken as they are unless close_fn is given
        self.close_fn = close_fn if close_fn is not None else (
            (lambda d, bars: official_close(UNDERLYING, d.isoformat(), bars)) if bars_fn is spot_bars else None)
        self.prior_day: date | None = None
        self.table = PRINTS_TABLE[clock]
        store = store or (lambda p: save_print(p, table=self.table))
        self.bars_fn, self.chain_fn, self.store = bars_fn, chain_fn, store
        self.store_regime, self.lookup_regime, self.open_fn = store_regime, lookup_regime, open_fn
        self._open_try: datetime | None = None
        self.open_ref: float | None = None          # today's 09:15 close, as the gap rule read it
        self.day: date | None = None
        self.prior: list = []
        self.regime: pp.Regime | None = None
        self.latest: dict = {}
        self.next_due: datetime | None = None

    def _new_day(self, day: date) -> None:
        self.day, self.regime, self.latest, self.next_due = day, None, {}, None
        self.open_ref = None
        self.prior, self.prior_day = [], None
        for back in range(1, 11):
            d = day - timedelta(days=back)
            bars = self.bars_fn(d)
            if bars:
                self.prior, self.prior_day = (self.close_fn(d, bars) if self.close_fn else bars), d
                break
        for row in prints_today(day.isoformat(), table=self.table):
            self.latest = {"regime": row["regime"], "x5": row["x5"], "x5_conf": row["x5_conf"],
                           "x5_asof": row["asof"], "drift_state": row["drift_state"]}

    def _slot(self, now: datetime) -> datetime:
        """The fixed clock's latest slot at or before `now` (its first slot, before that)."""
        first = datetime.combine(now.date(), PRINT_SLOT_FIRST[self.clock])
        gap = PRINT_GAP_S[self.clock]
        return first + timedelta(seconds=max(0, (now - first).total_seconds() // gap) * gap)

    def _first_due(self, now: datetime) -> datetime:
        """The slot to print next when the day starts here or the runner was restarted."""
        slot = self._slot(now)
        printed = self.latest.get("x5_asof")
        if ((printed and datetime.fromisoformat(printed) >= slot)
                or (now - slot).total_seconds() > SLOT_RESTART_LATE_S):
            slot += timedelta(seconds=PRINT_GAP_S[self.clock])
        return slot

    def snapshot(self) -> dict:
        return dict(self.latest)

    def step(self, now: datetime) -> dict | None:
        """Publish a print when due. Returns the new print, else None."""
        slotted = self.clock in PRINT_SLOT_FIRST
        if self.day != now.date():
            self._new_day(now.date())
            if slotted:
                self.next_due = self._first_due(now)
        waiting = self.next_due is not None and now < self.next_due
        # the fixed clock still settles the day's regime before its first slot
        if waiting and not (slotted and self.regime is None):
            return None
        minute = now.replace(second=0, microsecond=0)
        today = [b for b in self.bars_fn(now.date()) if b[0] < minute]
        if not today:
            return None
        if self.regime is None:
            gap = self._gap_regime(now, today)
            if gap is None:
                return None                     # still waiting for the broker's 09:15 candle
            day = now.date().isoformat()
            self.regime = gap
            if regime_source() == "deepseek":
                from live.engine import proposer_regime_llm as rl
                out = self.lookup_regime(day, "deepseek")
                if out:
                    self.regime = rl.to_regime(out)
                else:
                    log.warning("PROPOSER_REGIME_SOURCE=deepseek but no DeepSeek regime today - using the gap rule")
            log.info("regime %s (conf %.2f, source %s); gap rule says %s",
                     self.regime.label, self.regime.confidence, self.regime.source, gap.label)
        if waiting:
            return None
        before = minute - timedelta(minutes=1)
        if slotted and today[-1][0] == before - timedelta(minutes=1) and self.candle_fn is not None:
            last_try = self._candle_try.get(before)
            if last_try is None or (now - last_try).total_seconds() >= CANDLE_RETRY_S:
                self._candle_try = {before: now}
                c = self.candle_fn(before)
                if c:
                    today = today + [(before, float(c[3]))]
                    log.info("print slot %s: %s bar from the broker's candle (collector not written yet)",
                             minute.time(), before.time())
        if (slotted and today[-1][0] < before
                and (now - self.next_due).total_seconds() < SLOT_BAR_WAIT_S):
            return None                         # paper's print has that bar too: give the collector a moment
        if slotted:
            # the chain the print can see on time: the last complete snapshot before its minute, ATM+-3 strikes
            # around the last bar's close, quoted strikes only (as the paper print reads it)
            chain_rows = (self.chain_fn(now.date(), before=minute) if self.chain_fn is option_chain
                          else self.chain_fn(now.date()))
            if not chain_rows.empty and "ltp" in chain_rows:
                chain_rows = chain_rows[chain_rows["ltp"] > 0]
            under = today[-1][1]
        else:
            chain_rows = self.chain_fn(now.date())
            under = float(chain_rows["spot"].iloc[-1]) if not chain_rows.empty else None
        chain = None
        if not chain_rows.empty:
            piv = chain_rows.pivot_table(index="strike", columns="option_type", values="oi",
                                         aggfunc="last").fillna(0)
            chain = pp.chain_features(
                [{"strike": float(k), "ce_oi": float(v.get("CE", 0)), "pe_oi": float(v.get("PE", 0))}
                 for k, v in piv.iterrows()], under)
        x = pp.predict_x5(self.prior, today, chain, self.regime)
        if not x:
            return None
        asof = now.replace(microsecond=0)
        p = {"trade_date": now.date().isoformat(), "x5_asof": asof.isoformat(),
             "regime": self.regime.label, "regime_conf": self.regime.confidence,
             "x5": x["x5"], "x5_conf": x["x5_conf"], "probs5": x["probs5"],
             "drift_state": pp.drift_state(x["micro"]), "drift_dist": x["micro"].get("dist_pct"),
             "drift_slope": x["micro"].get("slope_pct")}
        self.store(p)
        self.latest = {k: p[k] for k in ("regime", "x5", "x5_conf", "x5_asof", "drift_state")}
        self.next_due = (self._slot(now) if slotted else asof) + timedelta(seconds=PRINT_GAP_S[self.clock])
        log.info("print%s %s regime=%s x5=%s conf=%.2f drift=%s",
                 "" if self.clock == PRINT_CLOCK_5MIN else f" [{self.clock}]",
                 asof.time(), p["regime"], p["x5"], p["x5_conf"], p["drift_state"])
        return p

    def _gap_regime(self, now: datetime, today: list) -> pp.Regime | None:
        """Today's gap-rule regime: the 09:15 candle's close against the previous session's last
        close. The broker's candle is asked for until OPEN_VERIFY_UNTIL (None while it is not
        served - no print is due before 09:22), then the collector's own 09:15 bar stands in.
        Decided once a day: a restart reads the stored decision back."""
        day = now.date().isoformat()
        stored = self.lookup_regime(day, "gap_rule")
        if stored:
            self.open_ref = stored.get("open_ref")
            return pp.Regime(stored["regime"], float(stored["p_bull"]), float(stored["p_bear"]),
                             float(stored["p_chop"]), float(stored["confidence"]))
        if now.time() < OPEN_READY:
            return None
        if self._open_try is not None and (now - self._open_try).total_seconds() < OPEN_RETRY_S:
            return None
        self._open_try = now
        candle = self.open_fn(now.date())
        if candle is None and now.time() < OPEN_VERIFY_UNTIL:
            return None
        if candle:
            ref, src = candle["close"], f"broker 09:15 candle, open {candle['open']}"
        else:
            ref = next((c for t, c in today if t.time() == OPEN_BAR), None)
            src = "collector 09:15 bar" if ref else "no 09:15 candle"
        if self.close_fn and self.prior_day and not _closes_at_1529(self.prior):
            self.prior = self.close_fn(self.prior_day, self.prior)      # the broker was down at the day roll
        prev_close = self.prior[-1][1] if self.prior else None
        prev_src = "15:29 broker close" if _closes_at_1529(self.prior) else (
            f"collector {self.prior[-1][0].time()} bar" if self.prior else "none")
        gap = pp.regime_from_gap(prev_close, ref)
        trigger = f"09:15 close {ref} ({src}) vs prev close {prev_close} ({self.prior_day}, {prev_src})"
        self.store_regime(day, "gap_rule", {
            "regime": gap.label, "p_bull": gap.p_bull, "p_bear": gap.p_bear, "p_chop": gap.p_chop,
            "confidence": gap.confidence, "trigger": trigger, "open_ref": ref})
        self.open_ref = ref
        log.info("gap rule %s: %s", gap.label, trigger)
        return gap


# ═══════════════════════════════════════════════════════ per-connection logic ══
def itm_symbol(chain: pd.DataFrame, side: str, spot: float) -> tuple[str | None, int, str]:
    strike, typ = pe.itm_strike(spot, side)
    if chain.empty:
        return None, strike, typ
    hit = chain[(chain["strike"].astype(float) == strike) & (chain["option_type"] == typ)]
    return (str(hit["tradingsymbol"].iloc[0]) if len(hit) else None), strike, typ


def _today_trades(user_id: str, conn_id: str, trade_date: str, dry_run: bool) -> list[dict]:
    with get_live_conn() as c:
        rows = c.execute(
            "SELECT * FROM live_trades WHERE user_id=? AND conn_id=? AND dry_run=? "
            "AND strategy LIKE 'proposer%' ORDER BY exit_time", (user_id, conn_id, int(dry_run))).fetchall()
    out = [dict(r) for r in rows]
    for r in out:
        r["_ist_date"] = svc._parse_iso_to_ist_date(r.get("exit_time"))
    return [r for r in out if r["_ist_date"] == trade_date], out


class ProposerConnection:
    """Engine + restart-safe state for one (user, connection)."""

    def __init__(self, user_id: str, conn_id: str, params: pe.ProposerParams | None = None,
                 strategy: str | None = None, day_target: float | None = None,
                 ratio: float | None = None, print_clock: str = PRINT_CLOCK_5MIN):
        self.user_id, self.conn_id, self.strategy, self.day_target = user_id, conn_id, strategy, day_target
        self.ratio, self.print_clock = ratio, print_clock
        params = params or pe.params_for(strategy, day_target)
        self.engine = pe.ProposerEngine(pe.scaled_for_nifty(params, ratio) if ratio is not None else params)
        self.day: str | None = None
        self.mode: str | None = None

    def ensure_session(self, trade_date: str, dry_run: bool, feed: PredictorFeed, now: datetime) -> None:
        mode = "dry" if dry_run else "live"
        if self.day == trade_date and self.mode == mode:
            return
        self.engine.reset_session()
        prints = prints_today(trade_date, table=getattr(feed, "table", PRINTS_TABLE[PRINT_CLOCK_5MIN]))
        regime = prints[-1]["regime"] if prints else None
        stale_asof = None
        if prints:
            last = datetime.fromisoformat(prints[-1]["asof"])
            if (now - last).total_seconds() > STARTUP_ACT_SECS:
                stale_asof = prints[-1]["asof"]
        self.day, self.mode = trade_date, mode
        if self.strategy == pe.STRATEGY_VERSION_NIFTY_SCALPER_V3_REVERSE:
            self.engine.restore(regime=regime, x5_today=[p["x5"] for p in prints], last_acted_asof=stale_asof)
            return
        today, _ = _today_trades(self.user_id, self.conn_id, trade_date, dry_run)
        licence_key = "proposer_regime_entry_date_" + mode
        self.engine.restore(
            regime=regime, x5_today=[p["x5"] for p in prints],
            regime_entry_used=svc.get_config(self.user_id, self.conn_id, licence_key) == trade_date,
            day_target_banked=any(t.get("reason") == "daily_target" for t in today),
            last_entry_capital=(float(today[-1]["entry_price"]) * int(today[-1]["qty"])) if today else 0.0,
            last_acted_asof=stale_asof)

    def book(self, trade_date: str, dry_run: bool) -> tuple[float, float, int]:
        """(today's gross, lifetime gross, today's losing trades) of this connection's Proposer book."""
        today, all_rows = _today_trades(self.user_id, self.conn_id, trade_date, dry_run)
        day_gross = sum(float(t.get("gross_pnl") or 0) for t in today)
        book_gross = sum(float(t.get("gross_pnl") or 0) for t in all_rows)
        return day_gross, book_gross, sum(1 for t in today if float(t.get("gross_pnl") or 0) < 0)


def print_slot(asof: str | None, clock: str) -> datetime | None:
    """The fixed slot a print of `clock` belongs to; None for a clock without slots."""
    first = PRINT_SLOT_FIRST.get(clock)
    if first is None or not asof:
        return None
    at = datetime.fromisoformat(asof)
    start = datetime.combine(at.date(), first)
    return None if at < start else start + timedelta(seconds=(at - start).total_seconds() // PRINT_GAP_S[clock] * PRINT_GAP_S[clock])


def entry_view(snap: dict, clock: str, now: datetime, spot: float | None, market, profile: Instrument
               ) -> tuple[datetime, float | None]:
    """(time, index price) a fresh entry is judged on: the print's own slot, as the paper book judges it, however many
    seconds later this cycle runs. 8 Dec 2026: one second moved the index across a filter and the entry by 15 minutes.
    The present moment when the print is not from a slot, is old, or the ticks do not reach back to it."""
    slot = print_slot(snap.get("x5_asof"), clock)
    read = getattr(market, "spot_at", None)
    if slot is None or read is None or not 0 <= (now - slot).total_seconds() <= SLOT_RESTART_LATE_S:
        return now, spot
    then = read(slot, profile)
    return (slot, then) if then else (now, spot)


def print_clock_for(strategy_version) -> str:
    return PRINT_CLOCK_BY_VERSION.get(str(strategy_version or ""), PRINT_CLOCK_5MIN)


def publish_heartbeat(user_id: str, conn_id: str, task_id: str) -> bool:
    if not ex.is_proposer_strategy(svc.get_config(user_id, conn_id, "strategy_version")):
        return False
    if not lr.claim_runner_owner(user_id, conn_id, task_id):
        return False
    svc.set_config_if_changed(user_id, conn_id, "runner_decision_abi", ex.PROPOSER_DECISION_ABI)
    svc.set_config_if_changed(user_id, conn_id, "runner_decision_owner", task_id)
    return True


class StepClock:
    """Seconds each step of one cycle took, so a late order names the step that held it."""

    def __init__(self):
        self.started = self.last = time.monotonic()
        self.steps: list[tuple[str, float]] = []

    def mark(self, name: str) -> None:
        now = time.monotonic()
        self.steps.append((name, now - self.last))
        self.last = now

    def total(self) -> float:
        return time.monotonic() - self.started

    def text(self) -> str:
        return " ".join(f"{name}={took:.1f}s" for name, took in self.steps)


def _adapter(user_id, conn_id, adapters, adapter_factory):
    profile = instrument_for(svc.get_config(user_id, conn_id, "strategy_version"))
    a = lr._ensure_connected_adapter(user_id, conn_id, adapters=adapters, adapter_factory=adapter_factory)
    if a is not None and getattr(a, "_proposer_segment", None) != profile.segment:
        if hasattr(a, "use_segment"):
            a.use_segment(profile.segment, profile.underlying)
        a._proposer_segment = profile.segment
    if a is not None and hasattr(a, "warm_symbols"):
        a.warm_symbols()        # the contract list is in memory before any order needs it
    return a


def _reconcile(adapter, user_id: str, conn_id: str) -> bool:
    """Block entries when the broker book and the DB disagree (exits stay allowed)."""
    st = svc.get_trade_state(user_id, conn_id)
    db_open = st.get("position") == "OPEN"
    try:
        pos = adapter.get_position()
    except Exception as e:
        msg = f"broker position read failed: {type(e).__name__}"
        ok = False
    else:
        if not db_open and int(pos.qty or 0) == 0:
            ok, msg = True, "both flat"
        elif db_open and pos.symbol == st.get("symbol") and int(pos.qty or 0) == int(st.get("qty") or 0):
            ok, msg = True, "both open, agree"
        else:
            ok = False
            msg = (f"db={st.get('symbol')}/{st.get('qty') if db_open else 0} "
                   f"broker={pos.symbol}/{pos.qty} differ")
    # 2026-10-28: logged only - the DB trade state is not kept current, so a
    # disagreement no longer blocks new entries.
    if not ok:
        log.warning("reconcile conn=%s %s", conn_id, msg)
    svc.set_config(user_id, conn_id, "reconcile_blocked", "0")
    svc.set_config(user_id, conn_id, "reconcile_message", "")
    return True


def _route(adapter, user_id, conn_id, *, action, side, symbol, qty, price, dry_run,
           key_ts: str, entry_rule="none", price_fn=None):
    trade_date = svc.today_ist_iso()
    strategy_version = svc.get_config(user_id, conn_id, "strategy_version")
    idem = ex.build_idem_key(conn_id=conn_id, trade_date=trade_date, strategy_version=strategy_version,
                             bar_timestamp=key_ts, action=action, side=side or "none",
                             entry_rule=entry_rule, symbol=symbol)
    return ex.place_idempotent(
        adapter, user_id=user_id, conn_id=conn_id, idem_key=idem, side=side or "", symbol=symbol,
        qty=qty, price=price, action=action, dry_run=dry_run, trade_date=trade_date,
        strategy_version=strategy_version, bar_timestamp=key_ts, entry_rule=entry_rule,
        intent_seq=lr.next_intent_seq(user_id, conn_id, trade_date), price_fn=price_fn)


def _attempt_suffix(user_id: str, conn_id: str, symbol: str, since: str | None) -> str:
    """'|rN' after the first live exit order of the day for this symbol, so a re-send after a
    cancel is a new order even within the same minute (the idempotency key is minute-granular)."""
    n = ex.exit_attempts(user_id, conn_id, symbol, since or "")
    return f"|r{n}" if n else ""


def _entry_price_fn(market: KiteMarket, symbol: str, cap: float, sent: dict,
                    profile: Instrument = SENSEX_I):
    def fn():
        q = (market.quote(symbol, profile) if profile == NIFTY_I else market.quote(symbol)) or {}
        ref = max([v for v in (q.get("ask"), q.get("ltp")) if v] or [0]) or None
        if ref is None or ref > cap:
            sent.update(ask=ref, limit=None)
            return None
        limit = min(lr._round_tick(ref * (1 + lr.ENTRY_LIMIT_BUFFER_PCT)), lr._round_tick(cap))
        sent.update(ask=ref, limit=limit)
        return limit
    return fn


def _oi_unwind_signal(user_id: str, conn_id: str, ctx: dict, book, st: dict, is_open: bool, spot: float | None,
                      now: datetime) -> tuple[pe.Signal, dict | None]:
    """OI Unwind's decision for this cycle: (signal, the entry's levels when it is an ENTER)."""
    bars = ctx.setdefault("oi_bars", {}).get(book.key)
    if bars is None:
        bars = ctx["oi_bars"][book.key] = SessionBars(oi.close_bars(book))
    walls = ctx.setdefault("oi_walls", {}).get(book.key)
    if walls is None:
        walls = ctx["oi_walls"][book.key] = oi.WallFeed(book)
    bars.note(now, spot)
    walls.step(now)
    if is_open:
        side = st.get("side")
        levels = oi.load_levels(svc.get_config(user_id, conn_id, oi.LEVELS_KEY), st.get("symbol"))
        if levels is None:
            log.error("OI Unwind position without its levels, exiting | conn=%s %s", conn_id, st.get("symbol"))
            return pe.Signal("EXIT", side, "oi_levels_missing"), None
        reason = oi.exit_reason(side, spot, levels) if spot else None
        return (pe.Signal("EXIT", side, reason) if reason else pe.Signal("HOLD")), None
    label = oi.candle_label(now)
    decided = ctx.setdefault("oi_decided", {})
    if label is None or decided.get(conn_id) == label:
        return pe.Signal("HOLD"), None
    signal, why = oi.decide(label, bars.completed(now), walls)
    if why != "ok":
        if now.second >= oi.SIGNAL_WINDOW_S - 3:
            log.warning("OI Unwind candle %s undecided: %s | conn=%s", label.time(), why, conn_id)
        return pe.Signal("HOLD"), None
    decided[conn_id] = label
    if signal is None:
        return pe.Signal("HOLD"), None
    log.info("OI Unwind %s %s through wall %s at %s | stop %s target %s | conn=%s", book.symbol, signal["side"],
             signal["wall"], signal["entry_spot"], signal["stop"], signal["target"], conn_id)
    return pe.Signal("ENTER", signal["side"], oi.ENTRY_REASON), signal


def process_connection(user_id: str, conn_id: str, *, ctx: dict, feed: PredictorFeed,
                       market: KiteMarket, now: datetime, adapter_factory=None,
                       feeds: dict | None = None) -> bool:
    """One cycle for one Proposer connection. Returns True while a position is open."""
    clock = ctx.setdefault("clocks", {})[conn_id] = StepClock()
    beats = ctx.setdefault("beats", {})
    if time.monotonic() - beats.get(conn_id, float("-inf")) >= HEARTBEAT_EVERY_S:
        if not publish_heartbeat(user_id, conn_id, ctx["task_id"]):
            beats.pop(conn_id, None)
            if ctx.get("funds_cache") is not None:
                ctx["funds_cache"].unwatch((user_id, conn_id))
            return False
        beats[conn_id] = time.monotonic()
    mode = ex.get_mode(user_id, conn_id)
    st = svc.get_trade_state(user_id, conn_id)
    is_open = (st.get("position") or "NONE").upper() == "OPEN"
    if mode == ex.Mode.DISARMED:
        if ctx.get("funds_cache") is not None:
            ctx["funds_cache"].unwatch((user_id, conn_id))
        if is_open and not int(st.get("virtual") or 0):
            adapter = _adapter(user_id, conn_id, ctx["adapters"], adapter_factory)
            try:
                if adapter is not None and hasattr(adapter, "account_snapshot"):
                    hand_close.settle_if_differs(user_id, conn_id, adapter, st, now)     # books a close by hand
                elif adapter is not None and int(adapter.get_position().qty or 0) == 0:
                    svc.reset_trade_state(user_id, conn_id)
                    log.warning("disarmed manual-exit reconcile cleared DB state conn=%s", conn_id)
            except Exception as e:
                log.warning("disarmed reconcile failed conn=%s: %s", conn_id, type(e).__name__)
        return False
    if not lr.market_session_available(now.replace(tzinfo=None)):
        if ctx.get("funds_cache") is not None:
            ctx["funds_cache"].unwatch((user_id, conn_id))
        return False
    dry_run = mode == ex.Mode.DRY_RUN
    clock.mark("state")
    adapter = _adapter(user_id, conn_id, ctx["adapters"], adapter_factory)
    clock.mark("broker_session")
    if adapter is None:
        if ctx.get("funds_cache") is not None:
            ctx["funds_cache"].unwatch((user_id, conn_id))
        return is_open
    sizing_mode = svc.get_config(user_id, conn_id, "proposer_sizing_mode") or sizing.FIXED
    funds_key = (user_id, conn_id)
    funds_cache = ctx.get("funds_cache")
    if sizing_mode == sizing.DYNAMIC and OPEN_BAR <= now.time() < EOD_FLAT:
        if funds_cache is None:
            funds_cache = ctx["funds_cache"] = sizing.FundsCache(
                on_result=lambda key, funds, error: svc.update_connection_funds(*key, funds, error))
        funds_cache.watch(funds_key, adapter)
    elif funds_cache is not None:
        funds_cache.unwatch(funds_key)
    if not dry_run and is_open and int(st.get("virtual") or 0):
        log.warning("LIVE mode clearing leftover DRY position conn=%s", conn_id)
        svc.reset_trade_state(user_id, conn_id)
        st, is_open = svc.get_trade_state(user_id, conn_id), False
    if is_open and not dry_run and hand_close.is_stale(st, now):
        # From an earlier day: intraday positions do not carry over, and its orders have left the day's order book.
        hand_close.settle_stale(user_id, conn_id, adapter, st, now, False)
        return False
    key = (conn_id, mode.value)
    if key not in ctx["reconciled"]:
        if dry_run:
            svc.set_config(user_id, conn_id, "reconcile_blocked", "0")
        else:
            _reconcile(adapter, user_id, conn_id)
        ctx["reconciled"].add(key)
    blocked = (not dry_run) and svc.get_config(user_id, conn_id, "reconcile_blocked") == "1"

    trade_date = now.date().isoformat()
    strategy = svc.get_config(user_id, conn_id, "strategy_version")
    profile = instrument_for(strategy)
    oi_book = oi.book_for(strategy)
    oi_signal = None
    scaled = strategy in pe.NIFTY_SCALPER_VERSIONS
    ratio = None
    if scaled:
        ratio = opening_ratio(now, ctx.setdefault("opening_ratios", {}))
        # Persist only a resolved session ratio so a restart with temporarily unavailable data
        # can still manage a held NIFTY position with the original, correctly scaled exits.
        if ratio is None:
            saved = svc.get_config(user_id, conn_id, "proposer_nifty_ratio_" + trade_date)
            try:
                value = float(saved or 0)
                ratio = value if math.isfinite(value) and value > 0 else None
            except ValueError:
                pass
    day_target = pe.parse_day_target(svc.get_config(user_id, conn_id, "proposer_day_target_pct"))
    print_clock = print_clock_for(strategy)
    if feeds:
        feed = feeds.get(print_clock) or feed
    pc = ctx["conns"].get(conn_id)
    if (pc is None or pc.strategy != strategy or pc.day_target != day_target or pc.ratio != ratio
            or pc.print_clock != print_clock or (profile == NIFTY_I and pc.day != trade_date)):
        # first cycle, or the operator switched variant, day target or print clock
        pc = ctx["conns"][conn_id] = ProposerConnection(
            user_id, conn_id, strategy=strategy, day_target=day_target, ratio=ratio, print_clock=print_clock)
        if ratio is not None:
            svc.set_config(user_id, conn_id, "proposer_nifty_ratio_" + trade_date, str(ratio))
        elif scaled:
            log.warning("NIFTY entries held: 09:15 opening ratio is unavailable conn=%s day=%s", conn_id, trade_date)
        log.info("proposer conn=%s strategy=%s bar_exit=%s max_losses_per_day=%s with_day_pts=%s "
                 "loss_floor=%s spot_floor_pts=%s day_target=%s bank_regardless_of_book=%s early_adverse=%s/%ss "
                 "print_clock=%s", conn_id,
                 strategy, pc.engine.params.bar_exit or "off", pc.engine.params.max_losses_per_day or "off",
                 pc.engine.params.with_day_pts or "off", pc.engine.params.loss_floor_pct,
                 pc.engine.params.spot_floor_pts or "off", pc.engine.params.daily_target_pct,
                 pc.engine.params.bank_regardless_of_book, pc.engine.params.early_adverse_pts or "off",
                 pc.engine.params.early_adverse_secs, print_clock)
    pc.ensure_session(trade_date, dry_run, feed, now)
    reverse = strategy == pe.STRATEGY_VERSION_NIFTY_SCALPER_V3_REVERSE
    if not reverse:
        day_gross, book_gross, day_losses = pc.book(trade_date, dry_run)
        pc.engine.set_book(day_realized=day_gross, book_net=book_gross, day_losses=day_losses)
    snap = feed.snapshot()
    clock.mark("book")

    if profile == NIFTY_I:
        spots = market.spots()
        sensex_spot, spot = spots.get("SENSEX"), spots.get("NIFTY")
    else:
        sensex_spot = spot = market.spot()
    session_bars = ctx.setdefault("bars", SessionBars())
    session_bars.note(now, sensex_spot)
    def read_quote(symbol):
        if profile == NIFTY_I:
            # Angel's execution symbol differs from Kite's weekly/monthly symbol. Persist the
            # exact chain symbol at entry so exits remain priceable after a runner restart.
            kite_symbol = (svc.get_config(user_id, conn_id, "proposer_quote_symbol:" + symbol)
                           or lr.kite_symbol_for(symbol, trade_date))
            return market.quote(kite_symbol, profile)
        return market.quote(symbol)
    quote = read_quote(st["symbol"]) if is_open and st.get("symbol") else None
    ltp = (quote or {}).get("ltp")
    clock.mark("market")
    pos = pe.Position()
    if is_open:
        pos = pe.Position(side=("CE" if st.get("side") == "CALL" else "PE"),
                          entry_price=float(st.get("entry_price") or 0),
                          entry_spot=float(st.get("entry_spot") or 0), qty=int(st.get("qty") or 0))

    forced_exit = None
    if is_open and not dry_run:
        # An earlier exit order of this position may still be working or may have filled since:
        # resolve it with the broker before deciding anything else (2026-10-27 incident).
        w = ex.resolve_working_exit(adapter, user_id=user_id, conn_id=conn_id, symbol=st["symbol"],
                                    since=st.get("entry_time") or "")
        if w is not None:
            if w["state"] == "working":
                log.warning("exit pending (%s) - no new order this cycle | conn=%s", w.get("detail"), conn_id)
                return True
            if w["filled_qty"] and w["avg"]:
                held = int(st.get("qty") or 0)
                part = min(held, int(w["filled_qty"]))
                lr._record_exit_result(user_id, conn_id, st, exit_price=float(w["avg"]), qty=part,
                                       reason=w.get("reason") or "exit", dry_run=False)
                notify_telegram(f"EXIT {st.get('side')} {st.get('symbol')} {part} @ {w['avg']:.2f} "
                                f"({w.get('reason') or 'exit'}, resolved after the order rested)")
                if w["state"] == "filled" or part >= held:
                    svc.reset_trade_state(user_id, conn_id)
                    return False
                st["qty"] = held - part
                svc.save_trade_state(user_id, conn_id, st)
            # the exit decision stands: re-send it now at the current bid
            forced_exit = pe.Signal("EXIT", st.get("side"), w.get("reason") or "exit")
    if is_open and not dry_run and hand_close.watch(user_id, conn_id, adapter, st, now):
        return svc.get_trade_state(user_id, conn_id).get("position") == "OPEN"     # next cycle works on the new record
    if is_open and forced_exit is None and slots.manual_exit_requested(user_id, conn_id, st):
        # Exit pressed on the status page: close this strategy's own position now (live/strategy_slots.py).
        log.warning("manual exit requested | conn=%s %s", conn_id, st.get("symbol"))
        forced_exit = pe.Signal("EXIT", st.get("side"), "manual_exit")

    if reverse:
        move = (day_move(session_bars.completed(now), getattr(feed, "open_ref", None))
                if snap and not is_open and now.time() < ENTRY_CUTOFF else None)
        sig = reverse_v3.evaluate(
            pc.engine, user_id=user_id, conn_id=conn_id, dry_run=dry_run, now=now, snap=snap,
            spot=spot, day_move=move, exits_ready=ratio is not None, actual=pos,
            chain=lambda: option_chain(now.date(), NIFTY_I),
            quote=lambda symbol: market.quote(symbol, NIFTY_I),
            lot_size=NIFTY_I.lot_size, entry_cutoff=ENTRY_CUTOFF, eod=EOD_FLAT)
    elif is_open and now.time() >= EOD_FLAT:
        sig = pe.Signal("EXIT", st.get("side"), "eod")
    elif oi_book is not None:
        sig, oi_signal = _oi_unwind_signal(user_id, conn_id, ctx, oi_book, st, is_open, spot, now)
    elif snap and spot and (not scaled or ratio is not None):
        closes = entry_idx = move = None
        if is_open and pc.engine.params.bar_exit:
            bars = session_bars.completed(now)
            closes, entry_idx = [b[1] for b in bars], entry_bar_index(bars, st.get("entry_time"))
        if not is_open:
            judged, spot = entry_view(snap, print_clock, now, spot, market, profile) if profile == NIFTY_I else (now, spot)
        if not is_open and pc.engine.params.with_day_pts:
            move = day_move(session_bars.completed(judged), getattr(feed, "open_ref", None))
        # Nifty Scalper V4 at 2.5%: out early when NIFTY runs 25 points against within 180 s of the fill (on ticks).
        early = (pc.engine.early_adverse(now, entry_time_ist(st.get("entry_time")), pos, spot)
                 if is_open and pc.engine.params.early_adverse_pts > 0 else None)
        sig = early or pc.engine.evaluate(now, snap, pos, option_ltp=ltp, spot=spot,
                                          closes=closes, entry_idx=entry_idx, day_move=move)
        if sig.action == "ENTER" and not is_open and strategy in pe.ENTRY_BLOCK_VERSIONS:
            why = entry_block(judged, sig.side, spot, ctx.setdefault("entry_block_cpr", {}))
            if why:
                log.info("entry held (%s): print %s %s %s, NIFTY %.2f | conn=%s", why, snap.get("x5_asof"),
                         snap.get("x5"), sig.side, spot, conn_id)
                sig = pe.Signal("HOLD", reason=why)
        if sig.action == "ENTER" and not is_open and strategy in pe.GUARD_VERSIONS:
            why, vix = guard_block(user_id, conn_id, trade_date, dry_run, now, ctx)
            if why:
                log.info("entry held (%s): print %s %s %s, NIFTY %.2f, India VIX high %s | conn=%s", why,
                         snap.get("x5_asof"), snap.get("x5"), sig.side, spot,
                         "unknown" if vix is None else f"{vix:.2f}", conn_id)
                sig = pe.Signal("HOLD", reason=why)
        if (sig.action == "ENTER" and not is_open and strategy in pe.STAND_DOWN_VERSIONS
                and now.time() < ENTRY_CUTOFF):
            why = stand_down(user_id, conn_id, trade_date, dry_run, judged, sig.side, spot, market)
            if why:
                log.info("entry held (%s): print %s %s %s, NIFTY %.2f at %s | conn=%s", why, snap.get("x5_asof"),
                         snap.get("x5"), sig.side, spot, judged.strftime("%H:%M:%S"), conn_id)
                sig = pe.Signal("HOLD", reason=why)
        if sig.reason in ("against_the_day", "day_move_unknown"):
            log.info("entry held (%s): print %s %s, day move %s pts, needs %s with the trade", sig.reason,
                     snap.get("x5_asof"), snap.get("x5"), None if move is None else round(move, 1),
                     pc.engine.params.with_day_pts)
    else:
        sig = pe.Signal("HOLD")
    if forced_exit is not None and sig.action != "EXIT":
        sig = forced_exit
    if sig.action == "ENTER" and strategy not in pe.KNOWN_VERSIONS:
        # a version this release does not know would trade on the base preset's rules
        log.warning("entry held: strategy %s is unknown to this runner (%s)", strategy, ex.PROPOSER_DECISION_ABI)
        sig = pe.Signal("HOLD", reason="unknown_strategy")

    if sig.action == "EXIT" and is_open:
        if not ltp:
            log.warning("exit %s deferred: no quote for %s", sig.reason, st.get("symbol"))
            return True
        ref = (quote or {}).get("bid") or ltp
        # Live crosses the spread by the marketable buffer; DRY_RUN books at the bid, as the
        # NIFTY runner does, so a paper day-target bank is not shaved 0.6% short of its trigger.
        price = ref if dry_run else lr._marketable_limit("SELL", ref)
        if funds_cache is not None:
            funds_cache.invalidate(funds_key)
        result = _route(adapter, user_id, conn_id, action="EXIT", side=st.get("side"),
                        symbol=st["symbol"], qty=int(st.get("qty") or 0), price=price,
                        dry_run=dry_run, key_ts=now.strftime("%Y-%m-%dT%H:%M") + f"|{sig.reason}"
                        + ("" if dry_run else _attempt_suffix(user_id, conn_id, st["symbol"], st.get("entry_time"))))
        if funds_cache is not None:
            funds_cache.invalidate(funds_key)
        if lr._freshly_applied(result, dry_run=dry_run):
            lr._record_exit_result(user_id, conn_id, st,
                                   exit_price=result.avg_fill_price or (ltp if dry_run else price),
                                   qty=int(st.get("qty") or 0), reason=sig.reason, dry_run=dry_run)
            svc.reset_trade_state(user_id, conn_id)
            return False
        if result.status in ("NO_LONG_POSITION", "EXIT_QTY_EXCEEDS_POSITION"):
            hand_close.look_now(conn_id)
        return True

    if (sig.action == "ENTER" and not is_open and not blocked and spot
            and now.time() < ENTRY_CUTOFF and lr.check_daily_loss(user_id, conn_id)
            and (dry_run or not hand_close.paused(user_id, conn_id, today=trade_date))):
        if oi_signal is not None:
            chain = option_chain(now.date(), profile, next_expiry=True)
            symbol, strike, typ = oi.atm_symbol(chain, sig.side, oi_signal["entry_spot"], oi_book)
            if not symbol:
                log.warning("OI Unwind: no quoted %s %s in the next expiry; entry skipped", strike, typ)
                return False
        else:
            if profile == NIFTY_I:
                from labs.engine.expiry_strangle_tracker import expiry_date_of
                chain = option_chain(now.date(), profile)
                expiry = expiry_date_of(chain["expiry"].iloc[0], "NIFTY") if not chain.empty else None
                symbol, strike, typ, picked = ps.delta_itm_symbol_nifty(chain, sig.side, spot, now.date(), expiry)
            else:
                chain = option_chain(now.date())
                symbol, strike, typ, picked = ps.delta_itm_symbol(chain, sig.side, spot, now.date())
            if not symbol:
                log.warning("no %s strike by delta (%s, spot %.0f); entry skipped", typ, picked.get("reason"), spot)
                return False
            log.info("strike (|delta|>=%.2f): %s -> %s%s |delta|=%s ltp=%s depth=%s (spot %.0f, atm %s; seen %s)",
                     ps.MIN_ENTRY_DELTA, sig.side, strike, typ, picked.get("delta"), picked.get("ltp"),
                     picked.get("depth"), spot, picked.get("atm"), picked.get("candidates"))
        broker_sym = adapter.broker_symbol(symbol) if hasattr(adapter, "broker_symbol") else symbol
        clock.mark("contract")
        # Several strategies on the account: a higher-priority entry in flight goes first; after a wait, size on
        # the funds it left (a fresh read, not the 15 s snapshot).
        fresh_funds = None
        if slots.claim_entry_turn(user_id, conn_id, dry_run=dry_run) > 0 and sizing_mode == sizing.DYNAMIC:
            try:
                fresh_funds = adapter.available_funds()
            except Exception as e:
                log.warning("funds read after the priority wait failed conn=%s: %s", conn_id, type(e).__name__)
        configured = svc.get_lots(user_id, conn_id)
        lots = ex.freeze_capped_lots(configured, profile.lot_size, profile.underlying)
        q = read_quote(symbol) or {}
        price = q.get("ask") or q.get("ltp")
        clock.mark("quote")
        if not price:
            log.warning("entry skipped: no quote for %s", symbol)
            return False
        if lots < configured:
            notify_telegram(f"Proposer ENTER {sig.side}: {configured} lots is above the {profile.underlying} freeze "
                            f"quantity; sending {lots} lots")
        price_cap = price * (1 + lr.ENTRY_CHASE_CAP_PCT)
        if sizing_mode == sizing.DYNAMIC:
            funds = fresh_funds if fresh_funds is not None else funds_cache.get(funds_key)
            if funds is None:
                log.warning("dynamic sizing: no fresh funds snapshot; using fixed %s lots conn=%s",
                            lots, conn_id)
            else:
                lots = sizing.affordable_lots(lots, profile.lot_size, price_cap, funds)
                log.info("dynamic size conn=%s configured=%s chosen=%s funds=%.2f price_cap=%.2f",
                         conn_id, configured, lots, funds, price_cap)
                if lots < 1:
                    log.info("entry skipped: funds cannot cover one lot conn=%s", conn_id)
                    return False
        elif sizing_mode != sizing.FIXED:
            log.warning("entry skipped: unknown sizing mode conn=%s", conn_id)
            return False
        sent: dict = {}
        price_fn = None if dry_run else _entry_price_fn(
            market, symbol, price_cap, sent, profile)
        if oi_signal is not None:
            key_ts = f"{oi_signal['bar'].isoformat(timespec='minutes')}|{sig.side}"
            svc.set_config(user_id, conn_id, oi.LEVELS_KEY, oi.dump_levels(oi_signal, broker_sym))
        else:
            key_ts = snap.get("x5_asof") or "none"
        step_downs = 0
        if funds_cache is not None:
            funds_cache.invalidate(funds_key)
        while True:
            result = _route(adapter, user_id, conn_id, action="ENTER", side=sig.side, symbol=broker_sym,
                            qty=lots * profile.lot_size, price=price, dry_run=dry_run,
                            key_ts=key_ts + (f"|lots{lots}" if step_downs else ""),
                            entry_rule=sig.reason or "none", price_fn=price_fn)
            if funds_cache is not None:
                funds_cache.invalidate(funds_key)
            smaller = None if dry_run else ex.stepped_down_lots(lots, result)
            if not smaller or step_downs >= ex.LOT_STEP_DOWN_MAX:
                break
            step_downs += 1
            reason = str(ex.rejection_reason(result))[:150]
            log.warning("ENTER %s %s %d lots refused for size (%s) -- retrying with %d lots",
                        sig.side, broker_sym, lots, reason, smaller)
            notify_telegram(f"⚠️ Proposer ENTER {sig.side} {broker_sym} {lots} lots rejected ({reason}) "
                            f"— retrying with {smaller} lots")
            lots = smaller
        clock.mark("order")
        log.info("entry timing | print %s %s | broker answered %.1fs into the cycle (%s) | %s", key_ts,
                 broker_sym, clock.total(), clock.text(), result.status)
        qty = lots * profile.lot_size
        got = None if dry_run else ex.filled_qty(result)
        partial = bool(got and got > 0 and str(result.status or "").upper() in lr._IOC_NO_FILL
                       and not (result.raw or {}).get("idempotent_skip"))
        if got and got > 0 and (partial or lr._order_applied(result.status, dry_run=False)):
            qty = got                   # hold what actually filled
        if partial:
            notify_telegram(f"⚠️ Proposer ENTER {sig.side} {broker_sym} part-filled: holding "
                            f"{qty // profile.lot_size} lots ({qty} qty)")
        if partial or lr._order_accepted(result, dry_run=dry_run):
            fill = result.avg_fill_price or sent.get("limit") or price
            if profile == NIFTY_I:
                svc.set_config(user_id, conn_id, "proposer_quote_symbol:" + broker_sym, symbol)
            st.update({"position": "OPEN", "side": sig.side, "symbol": broker_sym, "entry_price": fill,
                       "entry_time": datetime.now(timezone.utc).isoformat(), "qty": qty,
                       "virtual": 1 if dry_run else 0, "entry_rule": sig.reason, "entry_spot": spot})
            svc.save_trade_state(user_id, conn_id, st)
            if oi_signal is None and not reverse:
                pc.engine.mark_entry(snap)
            if not reverse and pc.engine.entry_decisive:   # the once-per-day regime licence was just used
                svc.set_config(user_id, conn_id,
                               "proposer_regime_entry_date_" + ("dry" if dry_run else "live"), trade_date)
            notify_telegram(f"ENTER {sig.side} {broker_sym} @ {fill} | {sig.reason} | spot {spot:.0f}"
                            + (" [DRY-RUN]" if dry_run else ""))
            return True
        if str(result.status or "").upper() in ("FAILED", "PRICE_SKIP", "REJECTED"):
            notify_telegram(f"Proposer ENTER {sig.side} {broker_sym} {lots} lots {result.status}: "
                            f"{str(ex.rejection_reason(result) or (result.raw or {}).get('message') or sent)[:150]}")
    return is_open


# ═════════════════════════════════════════════════════════════════ main loop ══
def _heartbeat_loop(task_id: str, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            for user_id, conn_id in svc.readiness_connections():
                publish_heartbeat(user_id, conn_id, task_id)
        except Exception as e:
            log.error("proposer heartbeat error: %s", e)
        stop.wait(5)


def flat_rest(feeds, now: datetime) -> float:
    """Seconds to sleep with no position open: POLL_FLAT_S, or less to wake on a fixed print slot."""
    due = [(f.next_due - now).total_seconds() for f in feeds if f.clock in PRINT_SLOT_FIRST and f.next_due is not None]
    return min([POLL_FLAT_S, *(x for x in due if x > 0)])


def run(task_id: str | None = None, max_cycles: int | None = None, adapter_factory=None,
        market: KiteMarket | None = None, feed: PredictorFeed | None = None, clock=now_ist,
        feed_3min: PredictorFeed | None = None) -> None:
    task_id = task_id or f"proposer_runner:{uuid.uuid4().hex[:8]}"
    init_live_db()
    ensure_schema()
    ensure_regime_schema()
    log.info("proposer_runner boot | task=%s abi=%s regime_source=%s", task_id,
             ex.PROPOSER_DECISION_ABI, regime_source())
    regime_job = LlmRegimeJob()
    stop = threading.Event()
    hb = None
    if max_cycles is None:
        hb = threading.Thread(target=_heartbeat_loop, args=(task_id, stop), daemon=True,
                              name="proposer-heartbeat")
        hb.start()
    ctx = {"task_id": task_id, "adapters": {}, "reconciled": set(), "conns": {}}
    feed = feed or PredictorFeed()
    market = market or (TickMarket() if TICKS_ON else KiteMarket())
    feeds = {PRINT_CLOCK_5MIN: feed, PRINT_CLOCK_3MIN: feed_3min or PredictorFeed(clock=PRINT_CLOCK_3MIN)}
    cycles = 0
    try:
        while True:
            any_open = False
            cycle_started = time.monotonic()
            now = clock()
            try:
                regime_job.step(now)
            except Exception as e:
                log.error("regime job error: %s", e)
            try:
                if lr.market_session_available(now) and now.time() <= dtime(15, 21):
                    feed_started = time.monotonic()
                    for f in feeds.values():
                        try:
                            f.step(now)
                        except Exception as e:
                            log.error("predictor feed (%s clock) error: %s", f.clock, e)
                    if time.monotonic() - feed_started >= SLOW_CYCLE_S:
                        log.info("predictor feed step took %.1fs", time.monotonic() - feed_started)
            except Exception as e:
                log.error("predictor feed error: %s", e)
            try:
                proposer_connections = set()
                warm = lr.market_session_available(now) and now.time() <= dtime(15, 31)
                for user_id, conn_id in svc.runner_connections():
                    if not ex.is_proposer_strategy(svc.get_config(user_id, conn_id, "strategy_version")):
                        continue
                    proposer_connections.add((user_id, conn_id))
                    if warm and max_cycles is None:
                        ot.keep_warm(user_id, conn_id)     # the next order skips a new proxy tunnel
                    try:
                        any_open |= bool(process_connection(user_id, conn_id, ctx=ctx, feed=feed,
                                                            market=market, now=now,
                                                            adapter_factory=adapter_factory, feeds=feeds))
                    except Exception as e:
                        log.error("proposer conn %s cycle error: %s", conn_id, e)
                    finally:
                        slots.release_entry_turn(user_id, conn_id)
                    took = ctx.get("clocks", {}).get(conn_id)
                    if took is not None and took.total() >= SLOW_CYCLE_S:
                        log.info("cycle timing conn=%s took %.1fs (%s)", conn_id, took.total(), took.text())
                if ctx.get("funds_cache") is not None:
                    ctx["funds_cache"].retain(proposer_connections)
            except Exception as e:
                log.error("proposer loop error: %s", e)
            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                return
            if any_open and getattr(market, "ticking", lambda: False)():
                # exits are checked on the next tick, not on the next second's REST read
                market.wait_tick(POLL_OPEN_S)
                rest = FAST_CYCLE_S - (time.monotonic() - cycle_started)
                if rest > 0:
                    time.sleep(rest)
            else:
                time.sleep(POLL_OPEN_S if any_open else flat_rest(feeds.values(), clock()))
    finally:
        stop.set()
        close = getattr(getattr(market, "feed", None), "close", None)
        if close is not None:
            close()
        if ctx.get("funds_cache") is not None:
            ctx["funds_cache"].close()
        if hb is not None:
            hb.join(timeout=6)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run()
