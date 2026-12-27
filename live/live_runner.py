"""
live_runner.py — always-on poll loop; the ONLY order-placing owner.

MULTI-USER (spec §7): the loop iterates over ALL active broker connections
returned by ``live_service.active_connections()`` — every ``(user_id, conn_id)``
whose mode != DISARMED. Each connection is processed INDEPENDENTLY with its own
mode, gates, reconciliation, daily-loss, kill switch, EOD square-off,
idempotency ledger, and DB-backed trade state. An exception in one connection
is caught and logged and NEVER aborts the loop for the other connections, so
one user's failure can never affect another user.

The runner is broker-abstracted via live.brokers.* and routes every order
intent through the single chokepoint live.live_executor.place_idempotent.

Isolation (spec §1.4): imports ONLY live.* + neutral infra (storage.live_db,
config.labs_config). NEVER imports labs.engine.* / labs.services.*, and NEVER
imports a broker SDK directly — only the adapter classes from live.brokers
(whose SDK imports are deferred into connect()).

DRY-RUN ONLY (Phase 0): with mode=DRY_RUN (default after arm_dry_run) no broker
order is placed; even in LIVE_ARMED every adapter's place_order/exit_all raises
NotImplementedError until a deliberate Phase-1 enablement commit.
"""
import faulthandler
import logging
import os
import re
import sys
import threading
import time
import uuid
from csv import DictReader
from dataclasses import dataclass
from datetime import date as dt_date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.labs_config import EOD_CUTOFF, MARKET_OPEN, SHARED_LIVE_DIR, STATE_DIR, UNDERLYINGS
from storage.live_db import init_live_db
from live import live_service as svc
from live import live_executor as ex
from live import strategy_slots as slots
from live.brokers.base import Position
from live.brokers.angel import AngelAdapter
from live.notify import notify_telegram
from live.brokers.zerodha import ZerodhaAdapter
from live.engine.signal_engine import AlphaSignalEngine, v711_drift_update
from live.engine import champion_decider, champion_inputs, minute_ticks
from live.engine.champion_sim import (
    V212_B10_EXIT_BUFFER, V214_CHECK_ENTRY_BAR, V214C_RENKO_BRICK, V214C_RENKO_REVERSAL,
    V214E_NO_ENTRY_FROM_MINUTE,
)
from market_data.expiry import select_symbol_for_expiry
log = logging.getLogger("live.runner")

POLL_INTERVAL = 2          # seconds
LOT_SIZE = 65              # NIFTY lot size
ITM_DISTANCE = 200         # ITM option distance
EOD_EXIT_TIME = dtime(*[int(x) for x in EOD_CUTOFF.split(":")])  # 15:25 IST
MARKET_OPEN_TIME = dtime(*[int(x) for x in MARKET_OPEN.split(":")])
_OWNER_STALE_S = 30        # a runner_owner heartbeat older than this is stale
_HEARTBEAT_INTERVAL_S = 5  # independent of slow per-user strategy evaluation
_OWNER_REFRESH_S = 8       # our own heartbeat younger than this is not rewritten (each write locks live.db for all)
PC400_TRAIL_ARM_PNL = 40.0
PC400_TRAIL_DRAWDOWN = 20.0
PC400_TRAIL_VIX_CUTOFF = 17.0
_SPOT_TRAIL_CACHE = {}
# v2.13-only tick stop. v2.12 has no live-only stop path.
ENTRY_SPOT_TICK_BUFFER = 5.0
# Boundary-clock spot sampler: its own thread, so per-connection replay (40-60 s
# each on PA) can no longer starve it. Samples only while NSE is open; the minute
# ending at 15:30 is frozen by the first sample after 15:30:00.
SPOT_SAMPLE_INTERVAL_S = 2.0
SPOT_SAMPLE_END = dtime(15, 31)
# Cycle diagnostics (2026-09-29): the sampler thread stalls ~20 s once per ~50 s
# strategy cycle, i.e. something in the loop holds the interpreter. A connection
# cycle slower than CYCLE_SLOW_LOG_S is logged; one slower than CYCLE_STALL_DUMP_S
# dumps every thread's stack (faulthandler's C watchdog runs without the GIL),
# at most CYCLE_STALL_DUMPS times per process.
CYCLE_SLOW_LOG_S = 5.0
CYCLE_STALL_DUMP_S = 15.0
CYCLE_STALL_DUMPS = 5
IST = timezone(timedelta(hours=5, minutes=30))
UNDERLYING = "NIFTY"

_ADAPTERS = {"angel": AngelAdapter, "zerodha": ZerodhaAdapter}


@dataclass(frozen=True)
class ChampionLivePolicy:
    fast_stop_overlay: bool
    next_open_fallback: bool
    boundary_tick_close: bool = False
    suppress_pc50_call_entries: bool = False
    entry_spot_exit_buffer: float = 0.0
    entry_spot_check_entry_bar: bool = False
    entry_spot_renko_brick: float = 0.0
    entry_spot_renko_reversal: int = 2
    no_entry_from_minute: int | None = None


def champion_live_policy(strategy_version: str) -> ChampionLivePolicy:
    """Return version-specific authority layered on the canonical replay.

    v2.11b keeps canonical v2.11 timing and exits while suppressing only PC50
    CALL entries.

    v2.12 keeps the collector's completed one-minute candle as its clock, so it
    stays event-aligned with the paper book minute for minute.

    v2.12_closed_confirmed still takes NO intraminute authority — a tick that
    crosses the anchor mid-minute never exits — but it does not wait for the
    collector either. `boundary_tick_close` lets it build each 60-second close
    from the two-second samples the runner already fetches, so the decision for
    the minute that just ended executes at :00-:05 instead of at :49 (the
    2026-08-17 09:25 decision landed at 09:26:49).

    v2.12_b10 is close-confirmed on that same boundary clock, but its stop
    needs the minute to close V212_B10_EXIT_BUFFER points beyond the anchor;
    recovery is still at the anchor. The paper book imports the same constant,
    so paper and live cannot disagree on the barrier.

    v2.14 is v2.11 replay (B) + B10: v2.12_b10 exactly, with v2.11b's PC50 CALL
    entry suppression. Both (shown as Alpha v2.14 A / B) also watch the entry
    bar's own minutes, closing the overlay's post-entry blind spot.

    v2.14e (shown as Alpha v2.14 E) is v2.14 with the paper book v2.14 C's overlay
    -- a Renko chart of one-minute closes, V214C_RENKO_BRICK bricks, classic
    V214C_RENKO_REVERSAL-brick reversal, in place of the 10-point barrier -- and no
    new position from V214E_NO_ENTRY_FROM_MINUTE (14:00). It decides on the same
    boundary clock as v2.14. Same constants as its paper twin alpha_v214e.

    v2.13 is the explicit additive-risk variant and alone retains a buffered
    intraminute tick stop and the next-open fallback.
    """
    additive = strategy_version == "v2.13"
    v214e = strategy_version == "v2.14e"
    b10 = strategy_version in ("v2.12_b10", "v2.14") or v214e
    return ChampionLivePolicy(
        fast_stop_overlay=additive,
        next_open_fallback=additive,
        boundary_tick_close=(
            b10 or strategy_version == "v2.12_closed_confirmed"),
        suppress_pc50_call_entries=strategy_version in ("v2.11b", "v2.14", "v2.14e"),
        entry_spot_exit_buffer=V212_B10_EXIT_BUFFER if b10 else 0.0,
        entry_spot_check_entry_bar=V214_CHECK_ENTRY_BAR if b10 else False,
        entry_spot_renko_brick=V214C_RENKO_BRICK if v214e else 0.0,
        entry_spot_renko_reversal=V214C_RENKO_REVERSAL,
        no_entry_from_minute=V214E_NO_ENTRY_FROM_MINUTE if v214e else None,
    )


def entries_closed_now(policy: ChampionLivePolicy, now: datetime) -> bool:
    """Has the strategy's cut-off for opening a position passed (IST wall clock)?"""
    if policy.no_entry_from_minute is None:
        return False
    now = now.astimezone(IST) if now.tzinfo is not None else now
    return now.hour * 60 + now.minute >= policy.no_entry_from_minute


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today_ist_iso() -> str:
    return datetime.now(IST).date().isoformat()


def _now_ist() -> datetime:
    return datetime.now(IST)


# ══════════════════════════════════════════════════════════════════════════
# Rails — per-(user, conn): single-flight claim, daily-loss, kill, EOD, seq
# ══════════════════════════════════════════════════════════════════════════
def claim_runner_owner(user_id: str, conn_id: str, task_id: str, conn=None) -> bool:
    """Per-conn single-flight. Claim this connection for THIS runner process and
    refresh the heartbeat. Returns True if we own it (free, ours, or the prior
    owner's heartbeat went stale), else False so another live process keeps it.
    Heartbeat + owner are stored in this conn's live_config['runner_owner']."""
    owner = svc.get_config(user_id, conn_id, "runner_owner", conn) or ""
    if owner:
        prev_task, _, prev_hb = owner.partition("@")
        if prev_task:
            try:
                hb = datetime.fromisoformat(prev_hb)
                age = (datetime.now(timezone.utc) - hb).total_seconds()
                if prev_task == task_id:
                    if 0 <= age < _OWNER_REFRESH_S:
                        return True   # ours and fresh: nothing to write
                elif age < _OWNER_STALE_S:
                    return False  # someone else owns it and is alive
            except Exception:
                pass  # unparseable heartbeat -> treat as stale, reclaim
    svc.set_config(user_id, conn_id, "runner_owner", f"{task_id}@{_now_iso()}", conn)
    return True


def publish_runner_heartbeat(user_id: str, conn_id: str, task_id: str,
                             conn=None) -> bool:
    """Claim a connection and publish the decision ABI for the owning runner.

    SENSEX Proposer connections belong to live.proposer_runner (its own process):
    this runner never claims them, so it neither evaluates nor routes for them."""
    if ex.is_proposer_strategy(svc.get_config(user_id, conn_id, "strategy_version", conn)):
        return False
    if not claim_runner_owner(user_id, conn_id, task_id, conn):
        return False
    svc.set_config_if_changed(user_id, conn_id, "runner_decision_abi",
                              ex.expected_decision_abi(svc.get_config(user_id, conn_id, "strategy_version", conn)), conn)
    svc.set_config_if_changed(user_id, conn_id, "runner_decision_owner", task_id, conn)
    return True


def _heartbeat_loop(task_id: str, stop_event: threading.Event) -> None:
    """Keep all enrolled connections fresh while strategy evaluation is slow."""
    while not stop_event.is_set():
        try:
            for user_id, conn_id in svc.readiness_connections():
                publish_runner_heartbeat(user_id, conn_id, task_id)
        except Exception as exc:
            log.error("runner heartbeat error: %s", exc)
        stop_event.wait(_HEARTBEAT_INTERVAL_S)


def is_killed(user_id: str, conn_id: str, conn=None) -> bool:
    return svc.is_kill_switch_on(user_id, conn_id, conn)


def check_daily_loss(user_id: str, conn_id: str, conn=None,
                     dry_run: bool | None = None) -> bool:
    """True if THIS conn is still within its daily-loss cap and not halted
    (i.e. trading may continue). Mirrors the spec gate-5 semantics.

    `dry_run` selects which realized bucket is checked: dry losses must never
    halt live trading and live losses must never halt a dry test. When None,
    the conn's current mode decides."""
    day = svc.get_day_pnl(user_id, conn_id, conn=conn)
    cap = svc.get_daily_loss_cap(user_id, conn_id, conn)
    if dry_run is None:
        dry_run = svc.get_mode(user_id, conn_id, conn) == "DRY_RUN"
    bucket = "realized_pnl_dry" if dry_run else "realized_pnl"
    realized = float(day.get(bucket) or 0.0)
    halted = int(day.get("halted") or 0)
    return realized > -abs(cap) and halted == 0 and slots.account_loss_ok(user_id, conn_id, dry_run, conn)


def eod_watchdog(now_t: dtime) -> bool:
    """Independent EOD square-off trigger — True once at/after the cutoff.
    Runs every poll, independent of the signal cycle."""
    return now_t >= EOD_EXIT_TIME


def market_session_available(now: datetime) -> bool:
    """Allow processing only from weekday market open onward.

    Post-cutoff processing remains available for the EOD watchdog, while
    weekends and pre-open hours cannot consume stale alpha.
    """
    return now.weekday() < 5 and now.time() >= MARKET_OPEN_TIME


def _bar_timestamp_now() -> str:
    """Signal/idempotency bucket. Use the current completed minute in IST so a
    restart or repeated poll in the same minute reuses the same intent key."""
    now = _now_ist().replace(second=0, microsecond=0)
    return now.isoformat()


def next_intent_seq(user_id: str, conn_id: str, trade_date: str, conn=None) -> int:
    """Monotonic per-(conn, date) intent counter. Resets when the IST date
    rolls over."""
    last_date = svc.get_config(user_id, conn_id, "intent_seq_date", conn)
    if last_date != trade_date:
        svc.set_config(user_id, conn_id, "intent_seq", 0, conn)
        svc.set_config(user_id, conn_id, "intent_seq_date", trade_date, conn)
    seq = svc.get_config_int(user_id, conn_id, "intent_seq", conn) + 1
    svc.set_config(user_id, conn_id, "intent_seq", seq, conn)
    return seq


# ══════════════════════════════════════════════════════════════════════════
# Contract selection
# ══════════════════════════════════════════════════════════════════════════
def resolve_itm_option(adapter, side: str, trade_date: str | None = None,
                       distance: int = ITM_DISTANCE,
                       reference_spot: float | None = None) -> str:
    """Resolve a real tradingsymbol from the shared live option-chain CSV.

    This keeps live trading aligned with the collector's own market-data source
    of truth instead of guessing broker symbol formats. `distance` is points
    in-the-money (negative = out-of-the-money) — the funds-aware fallback steps
    it down when the account cannot cover the ITM200 premium.
    """
    # Data policy: strike selection uses Kite -> 1-min CSV, never the execution
    # broker (Angel is orders/positions only). No spot -> skip this entry.
    spot = _as_float(reference_spot) if reference_spot is not None else _fast_spot()
    if spot is None:
        raise RuntimeError("no spot for strike selection (kite + shared store dark)")
    step = UNDERLYINGS[UNDERLYING]["strike_step"]
    atm = round(spot / step) * step
    strike = atm - distance if side == "CALL" else atm + distance
    opt_type = "CE" if side == "CALL" else "PE"
    trade_date = trade_date or _today_ist_iso()
    path = SHARED_LIVE_DIR / trade_date / f"{UNDERLYING}_options_1min.csv"
    if not path.exists():
        raise RuntimeError(f"options CSV missing for {trade_date}: {path}")

    exact: set[str] = set()
    nearest: tuple[int, set[str]] | None = None
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = DictReader(handle)
        for row in reader:
            if (row.get("option_type") or "").strip().upper() != opt_type:
                continue
            symbol = (row.get("tradingsymbol") or "").strip()
            if not symbol:
                continue
            try:
                row_strike = int(float(row.get("strike") or 0))
            except (TypeError, ValueError):
                continue
            if row_strike == strike:
                exact.add(symbol)
                continue
            gap = abs(row_strike - strike)
            if nearest is None or gap < nearest[0]:
                nearest = (gap, {symbol})
            elif gap == nearest[0]:
                nearest[1].add(symbol)

    candidates = exact or (nearest[1] if nearest else set())
    if not candidates:
        raise RuntimeError(f"no tradingsymbol found for {UNDERLYING} {strike}{opt_type}")
    symbol = select_symbol_for_expiry(
        candidates,
        UNDERLYING,
        trade_date,
        "nearest_weekly",
    )
    if symbol is None:
        raise RuntimeError(
            f"no unexpired nearest contract found for {UNDERLYING} {strike}{opt_type}"
        )
    return symbol


def _order_applied(status: str, *, dry_run: bool) -> bool:
    if dry_run:
        return status == "DRY_RUN"
    return status.upper() in {"COMPLETE", "COMPLETED", "FILLED", "EXECUTED"}


def _freshly_applied(result, *, dry_run: bool) -> bool:
    """True only for an order THIS call actually placed and filled.

    An idempotent SKIP echoes a PREVIOUS order's terminal status; treating it
    as applied books the same broker fill twice and resets state without any
    new order reaching the broker (2026-07-10: two tick stops in one minute
    collided on the minute-granular idem key -> phantom trade rows with
    entry_price=0 and an untracked live position for ~1 minute). A skipped
    EXIT simply retries next poll and executes when the minute rolls over to
    a fresh idempotency key."""
    if (result.raw or {}).get("idempotent_skip"):
        return False
    return _order_applied(result.status, dry_run=dry_run)


def _advance_champion_cursor(user_id: str, conn_id: str, st: dict, *,
                             count: int, event_id, trade_date: str | None = None,
                             strategy_version: str | None = None) -> None:
    """Single writer for the overlay replay cursor. Every consumed canonical
    closed event MUST advance through here; divergent hand-rolled writes are
    how a stop gets re-emitted or dropped after a restart."""
    update = {"champion_closed_count": count, "champion_last_event_id": event_id}
    if trade_date is not None:
        update["champion_trade_date"] = trade_date
    if strategy_version is not None:
        update["champion_strategy_version"] = strategy_version
    st.update(update)
    svc.save_trade_state(user_id, conn_id, st)


def _scope_champion_cursor(user_id: str, conn_id: str, st: dict, *,
                           trade_date: str, strategy_version: str,
                           target_count: int, target_event_id) -> None:
    """Scope a replay cursor without swallowing an event on schema upgrade."""
    cursor_date = st.get("champion_trade_date")
    cursor_version = st.get("champion_strategy_version")
    if cursor_date == trade_date and cursor_version == strategy_version:
        return
    db_open = (st.get("position") or "NONE").upper() == "OPEN"
    legacy_open = (
        cursor_date == trade_date and cursor_version is None and db_open
    )
    if legacy_open:
        # The version column was added after v2.12 went live. Stamping an open
        # legacy row must retain its existing event cursor; adopting the replay
        # target here could acknowledge a stop before its broker exit runs.
        target_count = int(st.get("champion_closed_count") or 0)
        target_event_id = st.get("champion_last_event_id")
    _advance_champion_cursor(
        user_id,
        conn_id,
        st,
        count=target_count,
        event_id=target_event_id,
        trade_date=trade_date,
        strategy_version=strategy_version,
    )


# Marketable-limit buffer (D1). Entries/exits are placed as LIMIT at the current
# LTP, which can sit UNFILLED when the premium ticks away in the seconds after
# placement (2026-07-07 incident: a BUY limit @204.20 lagged the rising premium,
# filled LATE and untracked, so entry_spot never armed and the exit booked from a
# 0 cost basis -> phantom +11.5k). Crossing the spread by a small buffer makes the
# order marketable so it fills inside the post-placement confirmation-poll window.
# Applied LIVE-only (see _route_order) so dry-run pricing — and therefore
# completed-day replays and tests — stay byte-identical.
MARKETABLE_BUFFER_PCT = 0.006   # 0.6% — enough to cross a NIFTY option spread
# IOC entries (2026-09-29: three expiry-day entries cancelled unfilled while the
# premium rose ~Rs1-2 every 10 s). The limit is re-quoted from the best ASK right
# before the broker call and set 2% above it -- an IOC buy fills at the best
# offer up to the limit, so the headroom only matters when price is moving. A
# no-fill is re-quoted and resent at once, a few times, but never above 5% over
# the premium seen when the signal first fired: past that, skip the entry.
ENTRY_LIMIT_BUFFER_PCT = 0.02
ENTRY_CHASE_CAP_PCT = 0.05
ENTRY_IOC_ATTEMPTS = 3
ENTRY_RETRY_WINDOW_S = 15.0
_IOC_NO_FILL = {"CANCELLED", "CANCELED"}
OPTION_TICK = 0.05


def _marketable_limit(txn: str, price):
    """Nudge a LIMIT price across the spread: BUY pays up, SELL gives up, both
    by MARKETABLE_BUFFER_PCT and rounded to the option tick. No-op on bad price."""
    if price is None or price <= 0:
        return price
    buf = price * MARKETABLE_BUFFER_PCT
    px = price + buf if txn == "BUY" else max(OPTION_TICK, price - buf)
    return round(round(px / OPTION_TICK) * OPTION_TICK, 2)


def _order_accepted(result, *, dry_run: bool) -> bool:
    """Entry-recording gate (D2) — broader than _order_applied.

    A live entry must be persisted as OPEN the moment the broker ACCEPTS it —
    filled OR still working (open / trigger pending) — so entry_spot arms the
    spot-SL and the position has a real cost basis even if the fill lags the
    confirmation poll. EXITS keep the strict _order_applied (state is released
    only on a confirmed fill). If a working entry ultimately never fills, the
    broker-vs-DB reconcile (broker flat while DB open) clears the state next
    cycle, so this can never leave a phantom OPEN."""
    if dry_run:
        return result.status == "DRY_RUN"
    if _order_applied(result.status, dry_run=False):
        return True
    return bool(getattr(result, "broker_order_id", None)) and str(
        result.status or "").upper() not in {
        "REJECTED", "CANCELLED", "CANCELED", "FAILED", "GATE_BLOCKED",
        "NO_LONG_POSITION", "EXIT_QTY_EXCEEDS_POSITION", "PENDING", "PRICE_SKIP",
    }


def _record_exit_result(user_id: str, conn_id: str, position: dict, *, exit_price: float,
                        qty: int, reason: str, dry_run: bool) -> None:
    entry_price = _as_float(position.get("entry_price"))
    if entry_price is None or entry_price <= 0.0:
        # Uncaptured entry (entry fill never recorded): pricing an exit off a
        # zero cost basis fabricates P&L — the 2026-07-10 +Rs34k phantom that
        # then blinded the daily-loss guard (realized_pnl read +29,923 vs a
        # real -1,669). Flatten WITHOUT writing a ledger row or moving
        # realized_pnl; the caller still resets the trade state.
        log.error(
            "phantom exit suppressed: no captured entry_price conn=%s sym=%s "
            "reason=%s exit=%s", conn_id, position.get("symbol"), reason,
            exit_price)
        notify_telegram(
            "phantom exit suppressed (entry_price missing) "
            f"{position.get('symbol')} reason={reason}")
        return
    entry_price = float(entry_price)
    qty = abs(int(qty or 0))
    pnl_info = svc.calc_net_option_pnl(entry_price, float(exit_price), qty)
    gross_pnl = float(pnl_info["gross_pnl"])
    net_pnl = float(pnl_info["net_pnl"])
    charges_total = float(pnl_info["charges"]["total_charges"])
    now_iso = _now_iso()
    svc.record_trade(
        user_id,
        conn_id,
        side=position.get("side"),
        symbol=position.get("symbol"),
        entry_price=entry_price,
        exit_price=float(exit_price),
        qty=qty,
        pnl=gross_pnl,
        entry_time=position.get("entry_time"),
        exit_time=now_iso,
        reason=reason,
        strategy=svc.get_config(user_id, conn_id, "strategy_version"),
        dry_run=1 if dry_run else 0,
    )
    # PnL buckets are segregated: a dry-run exit must never move the LIVE
    # realized number (and vice versa) — display AND daily-loss gating both
    # read the bucket matching the trade's own mode.
    svc.add_day_pnl(user_id, conn_id, net_pnl, dry_run=dry_run)
    if not check_daily_loss(user_id, conn_id, dry_run=dry_run):
        svc.set_day_halted(user_id, conn_id, 1)
    msg = (
        f"EXIT {position.get('symbol')} @ {float(exit_price)} | reason={reason} "
        f"| qty={qty} | gross={gross_pnl} | charges={charges_total} | net={net_pnl}"
    )
    if dry_run:
        msg += " [DRY-RUN]"
    notify_telegram(msg)


# ══════════════════════════════════════════════════════════════════════════
# Startup reconciliation (spec §8) — per-conn, block-on-mismatch
# ══════════════════════════════════════════════════════════════════════════
@dataclass
class ReconcileResult:
    ok: bool
    db_symbol: str
    db_qty: int
    broker_symbol: str
    broker_qty: int
    message: str


def reconcile_on_startup(adapter, user_id: str, conn_id: str, conn=None) -> ReconcileResult:
    """Compare THIS conn's DB trade-state vs adapter.get_position().
       both flat                       -> ok
       both OPEN, same symbol & |qty|  -> ok (adopt broker truth)
       any disagreement                -> ok=False (block new entries for conn)
    On ok=False sets this conn's live_config['reconcile_blocked']='1' + message;
    EXIT of a known position remains allowed."""
    st = svc.get_trade_state(user_id, conn_id, conn=conn)
    db_open = st.get("position") == "OPEN"
    db_symbol = st.get("symbol")
    # The position's own qty: an entry may hold fewer than the configured lots
    # (freeze sizing, a size step-down, or an IOC part-fill).
    db_qty = (int(st.get("qty") or 0) or svc.get_lots(user_id, conn_id, conn) * LOT_SIZE) if db_open else 0

    try:
        pos: Position = adapter.get_position()
    except Exception as e:
        msg = f"broker position read failed: {type(e).__name__}"
        log.warning("reconcile conn=%s %s", conn_id, msg)
        svc.set_config(user_id, conn_id, "reconcile_blocked", "0", conn)
        svc.set_config(user_id, conn_id, "reconcile_message", "", conn)
        return ReconcileResult(True, db_symbol, db_qty, None, 0, msg)

    # 2026-10-28: a DB/broker disagreement no longer blocks entries - the DB trade
    # state is not kept current, so the block fired on stale rows. The broker book
    # is the truth: an OPEN DB row with a flat broker is cleared; anything else is
    # only logged.
    broker_open = pos.qty > 0
    if not db_open and not broker_open:
        msg = "both flat"
    elif (db_open and broker_open and pos.symbol == db_symbol
          and pos.qty == abs(db_qty)):
        msg = "both open — agree (broker truth adopted)"
    else:
        msg = (f"db={db_symbol}/{db_qty} broker={pos.symbol}/{pos.qty} "
               "differ — broker book used")
        if db_open and not broker_open:
            svc.reset_trade_state(user_id, conn_id, conn)
        log.warning("reconcile conn=%s %s", conn_id, msg)

    svc.set_config(user_id, conn_id, "reconcile_blocked", "0", conn)
    svc.set_config(user_id, conn_id, "reconcile_message", "", conn)
    return ReconcileResult(True, db_symbol, db_qty, pos.symbol, pos.qty, msg)


# ══════════════════════════════════════════════════════════════════════════
# Signal contract (spec §5.2).
# ══════════════════════════════════════════════════════════════════════════
def get_latest_alpha():
    """Read-only latest locked hybrid alpha bar from shared market data."""
    try:
        from live.engine.alpha_hybrid import latest_hybrid_alpha

        return latest_hybrid_alpha()
    except Exception as e:
        log.warning("latest hybrid alpha unavailable: %s", type(e).__name__)
        return None


def get_latest_spot():
    """Read-only latest 1-minute NIFTY spot from the shared market-data CSV."""
    try:
        from live.engine.alpha_hybrid import latest_spot_1min

        return latest_spot_1min()
    except Exception as e:
        log.warning("latest spot unavailable: %s", type(e).__name__)
        return None


def get_kite_spot():
    """NIFTY index LTP from the labs Zerodha (Kite) data session — the same feed
    the collector uses. It is a DATA read: no static IP, and it does NOT touch
    the Angel execution broker's rate budget. Returns None on any failure so the
    caller can fall back to the 1-min snapshot."""
    try:
        from auth.session_manager import get_kite

        data = get_kite().ltp("NSE:NIFTY 50")
        return float(data["NSE:NIFTY 50"]["last_price"])
    except Exception as e:
        log.warning("kite spot read failed: %s", type(e).__name__)
        return None


def _fast_spot():
    """Fresh spot for non-replay consumers: Kite first, then shared 1-minute.

    Canonical v2.12 stop/recovery no longer uses this tick path; it consumes the
    paper replay's completed one-minute OHLC. This helper remains for legacy
    strike selection and never reads from the Angel execution broker.
    """
    s = get_kite_spot()
    if s is not None and s > 0:
        _log_spot_sample("kite", s)
        return s
    s = get_latest_spot()
    _log_spot_sample("csv1m", s)
    return s


def get_kite_ltp(symbol: str):
    """Option-premium LTP from the labs Kite data session. The collector's
    tradingsymbols ARE Zerodha NFO symbols, so Kite prices them directly.
    Returns None on any failure."""
    try:
        from auth.session_manager import get_kite

        key = f"NFO:{symbol}"
        return float(get_kite().ltp(key)[key]["last_price"])
    except Exception as e:
        log.warning("kite ltp read failed %s: %s", symbol, type(e).__name__)
        return None


_ANGEL_SYMBOL_RE = re.compile(
    r"^NIFTY(\d{2})([A-Z]{3})(\d{2})(\d{4,5})(CE|PE)$")
_MONTH_NUM = {"JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
              "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12}
_kite_symbol_cache: dict = {}


def kite_symbol_for(broker_symbol: str, trade_date: str | None = None) -> str:
    """Map an execution-broker (Angel ddMMMyy) NIFTY option symbol to the Kite
    tradingsymbol with the same strike/type/expiry DATE, via today's collector
    chain. Pure string/CSV work — no broker API (2026-07-08: every live exit's
    Kite pricing KeyError'd because current_symbol comes from the Angel book,
    e.g. NIFTY14JUL2624400PE vs Kite's NIFTY2671424400PE). Returns the input
    unchanged when it already looks like a Kite symbol or no mapping exists."""
    m = _ANGEL_SYMBOL_RE.match(str(broker_symbol).strip().upper())
    if not m:
        return broker_symbol            # already Kite-format (or unknown)
    dd, mon, yy, strike, otype = m.groups()
    month = _MONTH_NUM.get(mon)
    if month is None:
        return broker_symbol
    target = dt_date(2000 + int(yy), month, int(dd))
    trade_date = trade_date or _today_ist_iso()
    key = (trade_date, broker_symbol)
    hit = _kite_symbol_cache.get(key)
    if hit is not None:
        return hit
    from market_data.expiry import expiry_code_from_symbol, expiry_sort_date

    path = SHARED_LIVE_DIR / trade_date / f"{UNDERLYING}_options_1min.csv"
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            for row in DictReader(handle):
                sym = (row.get("tradingsymbol") or "").strip()
                if not sym or not sym.endswith(otype):
                    continue
                try:
                    if int(float(row.get("strike") or 0)) != int(strike):
                        continue
                except (TypeError, ValueError):
                    continue
                code = expiry_code_from_symbol(sym, UNDERLYING)
                if code and expiry_sort_date(code) == target:
                    _kite_symbol_cache[key] = sym
                    return sym
    except OSError:
        pass
    return broker_symbol


def get_kite_ask(symbol: str):
    """Best offer for an NFO option from the labs Kite data session, or None."""
    try:
        from auth.session_manager import get_kite

        key = f"NFO:{symbol}"
        depth = (get_kite().quote(key)[key].get("depth") or {}).get("sell") or []
        asks = [float(level.get("price") or 0) for level in depth]
        asks = [a for a in asks if a > 0]
        return min(asks) if asks else None
    except Exception as e:
        log.warning("kite ask read failed %s: %s", symbol, type(e).__name__)
        return None


def _entry_reference_price(symbol: str):
    """Price an entry must pay now: the best ask, never below the last trade."""
    quotes = []
    for sym in dict.fromkeys((symbol, kite_symbol_for(symbol))):
        quotes = [q for q in (get_kite_ask(sym), get_kite_ltp(sym)) if q and q > 0]
        if quotes:
            break
    return max(quotes) if quotes else None


def _round_tick(price: float) -> float:
    return round(round(price / OPTION_TICK) * OPTION_TICK, 2)


def entry_price_fn(symbol: str, cap: float, sent: dict | None = None):
    """Build the executor's post-gate price callback for one entry attempt.

    Returns ask + ENTRY_LIMIT_BUFFER_PCT, never above `cap`; None (skip the
    entry) when there is no quote or the ask itself is already past the cap.
    The limit actually sent is recorded in `sent['limit']` / `sent['ask']`.
    """
    def fn():
        ref = _entry_reference_price(symbol)
        if ref is None:
            return None
        if ref > cap:
            log.warning("entry ask %.2f beyond chase cap %.2f for %s -- skipped",
                        ref, cap, symbol)
            if sent is not None:
                sent.update(ask=ref, limit=None)
            return None
        limit = min(_round_tick(ref * (1 + ENTRY_LIMIT_BUFFER_PCT)), _round_tick(cap))
        if sent is not None:
            sent.update(ask=ref, limit=limit)
        return limit
    return fn


def entry_chase_anchor(user_id: str, conn_id: str, signal_key: str, price: float) -> float:
    """Premium seen when this entry signal FIRST fired, kept across poll cycles.

    Stored per connection as 'signal_key|price'; a new signal key replaces it,
    so the 5% chase cap cannot drift upward with each retry cycle.
    """
    stored = svc.get_config(user_id, conn_id, "entry_chase_anchor") or ""
    key, _, value = stored.rpartition("|")
    if key == signal_key:
        anchored = _as_float(value)
        if anchored and anchored > 0:
            return anchored
    svc.set_config(user_id, conn_id, "entry_chase_anchor", f"{signal_key}|{price}")
    return float(price)


def _fast_ltp(_adapter, symbol: str):
    """Order-pricing premium from Kite only, outside the static-IP proxy.

    Angel is execution/position state only. If Kite pricing is unavailable the
    intent fails closed and retries; it never fetches market data from Angel.
    Position symbols read back from the Angel book are transparently remapped
    to their Kite tradingsymbol (kite_symbol_for) before pricing.
    """
    v = get_kite_ltp(symbol)
    if v is None or v <= 0:
        alt = kite_symbol_for(symbol)
        if alt != symbol:
            v = get_kite_ltp(alt)
    if v is not None and v > 0:
        return v
    raise RuntimeError(f"no Kite LTP for {symbol} — order intent deferred")


# ── Funds-aware strike fallback ────────────────────────────────────────────
# A long option entry needs the full premium (~price x qty). With no funds
# check the ITM200 order would just be RMS-rejected and the signal sat out.
# Instead, step the strike 50 pts cheaper at a time (CALL: higher strike,
# PUT: lower) until the premium fits available funds — down to OTM100 at most
# (beyond that the delta no longer resembles the strategy the edge was
# measured on). Funds are read once per entry attempt (order-lifecycle, not
# polling); if the read fails the ITM200 attempt proceeds — the broker RMS
# stays the final authority.
AFFORDABILITY_BUFFER = 1.03      # headroom for the marketable limit + charges
MIN_STRIKE_DISTANCE = -100       # never cheaper than OTM100


def resolve_affordable_option(adapter, side: str, qty: int,
                              trade_date: str | None = None,
                              reference_spot: float | None = None):
    """Return (symbol, kite_ltp) for the deepest affordable strike, starting at
    ITM200. Raises (entry skipped) when even OTM100 does not fit."""
    try:
        funds = adapter.available_funds()
    except Exception as e:
        log.warning("funds read failed (%s) — proceeding at ITM200, broker "
                    "RMS is the final gate", type(e).__name__)
        funds = None
    distance = ITM_DISTANCE
    while distance >= MIN_STRIKE_DISTANCE:
        resolver_kwargs = {"distance": distance}
        if reference_spot is not None:
            resolver_kwargs["reference_spot"] = reference_spot
        symbol = resolve_itm_option(
            adapter, side, trade_date, **resolver_kwargs
        )
        price = _fast_ltp(adapter, symbol)          # strict Kite (entry pricing)
        if funds is None or funds >= price * qty * AFFORDABILITY_BUFFER:
            if distance != ITM_DISTANCE:
                msg = (f"⚠️ funds ₹{funds:,.0f} < ITM200 need — strike downgraded "
                       f"to {'ITM' if distance > 0 else 'OTM'}{abs(distance)} "
                       f"{symbol} @ {price}")
                log.warning(msg)
                notify_telegram(msg)
            return symbol, price
        distance -= 50
    raise RuntimeError(
        f"funds {funds} cannot cover even OTM100 x{qty} — entry skipped")


_SPOT_LOG_LOCK = threading.Lock()


def _log_spot_sample(source: str, value) -> None:
    """Forward-capture every per-poll spot sample to logs/spot2s_DATE.csv so
    tick-vs-1min stop decisions can be replayed on real data later. Zero extra
    API cost (only samples already fetched are logged); must never raise.
    Locked: the sampler thread and the strategy loop both append."""
    try:
        now = _now_ist()
        path = Path(__file__).resolve().parent.parent / "logs" / (
            f"spot2s_{now.strftime('%Y-%m-%d')}.csv")
        path.parent.mkdir(parents=True, exist_ok=True)
        with _SPOT_LOG_LOCK:
            header = not path.exists()
            with path.open("a", encoding="utf-8") as fh:
                if header:
                    fh.write("ts,source,spot\n")
                fh.write(f"{now.isoformat()},{source},"
                         f"{'' if value is None else value}\n")
    except Exception:
        pass


# ══════════════════════════════════════════════════════════════════════════
# Minute-boundary clock — 2s samples folded into 60-second closes
# ══════════════════════════════════════════════════════════════════════════
# ONE aggregator per runner process. The spot is fetched once for the whole
# runner rather than once per connection, so every connection decides on a
# byte-identical boundary close and two users cannot diverge merely by sampling
# the feed a second apart (and the Kite read cost stays flat as users are added).
_MINUTE_TICKS = minute_ticks.MinuteTickAggregator()


def spot_sampling_window(now: datetime) -> bool:
    """True on weekdays from market open until the 15:30 minute is frozen.

    Outside it no Kite call is made: after-hours prints are stale closes, and a
    weekend/overnight token failure would otherwise log every two seconds.
    """
    return now.weekday() < 5 and MARKET_OPEN_TIME <= now.time() < SPOT_SAMPLE_END


_sampler_client = {"mtime": None, "kite": None}


def _sampler_kite_spot():
    """NIFTY LTP on the sampler thread's OWN Kite client.

    Same labs data token as get_kite(), but a separate HTTP session, so the
    2-second sampler never shares a connection pool with order pricing on the
    strategy thread. Rebuilt when the daily token file changes or a read fails.
    """
    try:
        from auth import session_manager

        if (_sampler_client["kite"] is None
                or _sampler_client["mtime"] != session_manager.token_mtime_ns()):
            client, mtime = session_manager.new_kite_client()
            _sampler_client.update(kite=client, mtime=mtime)
        data = _sampler_client["kite"].ltp("NSE:NIFTY 50")
        return float(data["NSE:NIFTY 50"]["last_price"])
    except Exception as e:
        _sampler_client.update(kite=None, mtime=None)
        log.warning("kite spot read failed: %s", type(e).__name__)
        return None


def poll_global_spot_tick(now: datetime | None = None, fetch=None):
    """Fetch the index spot once and fold it into the minute.

    Returns the FrozenMinute when this sample rolled the clock over, else None.
    Never raises: the boundary clock must not be able to abort the runner loop,
    and a missed sample simply leaves the minute short (the staleness guard in
    the aggregator then drops it and the strategy holds). Outside market hours
    it does nothing.
    """
    try:
        now = now or _now_ist()
        if not spot_sampling_window(now):
            return None
        spot = (fetch or get_kite_spot)()
        _log_spot_sample("kite", spot)
        frozen = _MINUTE_TICKS.add(now, spot)
        if frozen is not None:
            log.info(
                "minute boundary %s close=%.2f o=%.2f h=%.2f l=%.2f "
                "samples=%d last_tick=%s decided_at=%s",
                frozen.key, frozen.close, frozen.open, frozen.high, frozen.low,
                frozen.samples, frozen.last_ts.strftime("%H:%M:%S"),
                now.strftime("%H:%M:%S"))
        return frozen
    except Exception as exc:
        log.error("minute boundary poll error: %s", exc)
        return None


def _spot_sampler_loop(stop_event: threading.Event,
                       interval_s: float = SPOT_SAMPLE_INTERVAL_S) -> None:
    """Sample the spot every `interval_s` on a fixed clock, whatever the strategy
    loop is doing. On 2026-09-25 the in-loop poll ran once per ~60 s cycle and
    boundary minutes were rejected as stale; this keeps ~30 samples a minute."""
    while not stop_event.is_set():
        started = time.monotonic()
        poll_global_spot_tick(fetch=_sampler_kite_spot)
        stop_event.wait(max(0.1, interval_s - (time.monotonic() - started)))


def _boundary_minutes(trade_date: str) -> dict:
    """Tick-frozen minutes offered to the replay as gap-fill.

    The session-open minute is withheld deliberately: the opening gap decides
    tier/direction for the whole day and must keep coming from the collector's
    candle, never from a sampled tick.
    """
    minutes = _MINUTE_TICKS.minutes_for(trade_date)
    minutes.pop(MARKET_OPEN, None)
    return minutes


def _boundary_key(trade_date: str) -> str | None:
    return _MINUTE_TICKS.boundary_key(trade_date)


def _as_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ist_date_of(value) -> str | None:
    """IST calendar date (YYYY-MM-DD) of an ISO timestamp, or None."""
    if not value:
        return None
    try:
        text = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST).date().isoformat()
    except Exception:
        return None


def _to_ist_minute_naive(value):
    if not value:
        return None
    try:
        text = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return dt.astimezone(IST).replace(second=0, microsecond=0, tzinfo=None)
    except Exception:
        return None


def _entry_spot_stop_hit(*, side, anchor, tick) -> bool:
    """Whether v2.13's buffered live tick stop should fire on this poll."""
    if anchor is None or tick is None:
        return False
    side_u = (side or "").upper()
    return (
        (side_u == "CALL" and tick <= anchor - ENTRY_SPOT_TICK_BUFFER)
        or (side_u == "PUT" and tick >= anchor + ENTRY_SPOT_TICK_BUFFER)
    )


def _csv_ts_to_ist_naive(value):
    if not value:
        return None
    try:
        text = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            return dt.replace(second=0, microsecond=0)
        return dt.astimezone(IST).replace(second=0, microsecond=0, tzinfo=None)
    except Exception:
        return None


def get_spot_trail_snapshot(state: dict) -> dict:
    """Latest spot plus restart-safe favorable peak since entry.

    The PC400 trail must survive restarts and mid-day deploys. Rebuild the
    favorable spot excursion from the shared CSV keyed by file mtime, then
    combine it with the persisted peak_pnl in evaluate_pc400_spot_trail().
    """
    latest = get_latest_spot()
    entry_dt = _to_ist_minute_naive(state.get("entry_time"))
    entry_spot = _as_float(state.get("entry_spot"))
    side = (state.get("side") or "").upper()
    if entry_dt is None or entry_spot is None or side not in {"CALL", "PUT"}:
        return {"spot": latest, "peak_pnl": None}

    path = SHARED_LIVE_DIR / entry_dt.date().isoformat() / f"{UNDERLYING}_options_1min.csv"
    try:
        st = path.stat()
    except OSError:
        return {"spot": latest, "peak_pnl": None}

    key = (str(path), st.st_mtime_ns, st.st_size, entry_dt.isoformat(), side, entry_spot)
    cached = _SPOT_TRAIL_CACHE.get("entry")
    if cached and cached[0] == key:
        return cached[1]

    latest_csv_spot = None
    best_spot = None
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            reader = DictReader(handle)
            last_ts = None
            last_spot = None
            for row in reader:
                ts = _csv_ts_to_ist_naive(row.get("timestamp"))
                spot = _as_float(row.get("spot"))
                if ts is None or spot is None or ts < entry_dt:
                    continue
                # The CSV has one row per option contract per minute. Spot is
                # duplicated, so process each timestamp once using its last row.
                if last_ts is not None and ts != last_ts:
                    latest_csv_spot = last_spot
                    if side == "CALL":
                        best_spot = last_spot if best_spot is None else max(best_spot, last_spot)
                    else:
                        best_spot = last_spot if best_spot is None else min(best_spot, last_spot)
                last_ts = ts
                last_spot = spot
            if last_ts is not None:
                latest_csv_spot = last_spot
                if side == "CALL":
                    best_spot = last_spot if best_spot is None else max(best_spot, last_spot)
                else:
                    best_spot = last_spot if best_spot is None else min(best_spot, last_spot)
    except Exception as e:
        log.warning("spot trail snapshot unavailable: %s", type(e).__name__)
        return {"spot": latest, "peak_pnl": None}

    if best_spot is None:
        result = {"spot": latest, "peak_pnl": None}
    else:
        peak = best_spot - entry_spot if side == "CALL" else entry_spot - best_spot
        result = {"spot": latest_csv_spot if latest_csv_spot is not None else latest,
                  "peak_pnl": peak}
    _SPOT_TRAIL_CACHE["entry"] = (key, result)
    return result


def _pc400_trail_uses_spot(tier: str | None, side: str | None,
                           gap_direction: str | None, vix_at_open) -> bool:
    """Bot A/v22 PC400 trail-cell selector, broker-neutral."""
    if (tier or "").upper() not in {"PC400", "PC800"}:
        return False
    side = (side or "").upper()
    gap_direction = (gap_direction or "").upper()
    vix = _as_float(vix_at_open)
    vix_low = vix is None or vix < PC400_TRAIL_VIX_CUTOFF
    return (
        vix_low
        or (side == "PUT" and gap_direction == "UP")
        or (side == "CALL" and gap_direction == "DOWN")
    )


def evaluate_pc400_spot_trail(state: dict, alpha_bar: dict | None,
                              spot) -> dict | None:
    """Evaluate the Bot A/v22 PC400 spot trail for an open live position.

    Returns a small decision dict and the updated per-trade peak_pnl. The
    caller persists peak_pnl even when the trail is not armed/fired so a
    restart keeps the same trailing state.
    """
    if not alpha_bar or state.get("position") != "OPEN":
        return None
    side = (state.get("side") or "").upper()
    if side not in {"CALL", "PUT"}:
        return None
    entry_spot = _as_float(state.get("entry_spot"))
    observed_peak = None
    if isinstance(spot, dict):
        observed_peak = _as_float(spot.get("peak_pnl"))
        current_spot = _as_float(spot.get("spot"))
    else:
        current_spot = _as_float(spot)
    if entry_spot is None or current_spot is None:
        return None

    pnl = current_spot - entry_spot if side == "CALL" else entry_spot - current_spot
    prior_peak = _as_float(state.get("peak_pnl")) or 0.0
    peak_pnl = max(prior_peak, pnl, observed_peak or 0.0)

    tier = alpha_bar.get("tier") or alpha_bar.get("bucket")
    use_trail = _pc400_trail_uses_spot(
        tier, side, alpha_bar.get("gap_direction"), alpha_bar.get("vix_at_open")
    )

    stop = None
    should_exit = False
    if use_trail and peak_pnl >= PC400_TRAIL_ARM_PNL:
        if side == "CALL":
            stop = entry_spot + (peak_pnl - PC400_TRAIL_DRAWDOWN)
            should_exit = current_spot <= stop
        else:
            stop = entry_spot - (peak_pnl - PC400_TRAIL_DRAWDOWN)
            should_exit = current_spot >= stop

    return {
        "exit": should_exit,
        "reason": "v22_trail" if should_exit else None,
        "peak_pnl": peak_pnl,
        "pnl": pnl,
        "stop": stop,
        "use_trail": use_trail,
    }


def _engine_for(conn_id: str, signal_engines: dict) -> AlphaSignalEngine:
    engine = signal_engines.get(conn_id)
    if engine is not None:
        return engine
    safe = "".join(ch if ch.isalnum() else "_" for ch in conn_id)
    path = STATE_DIR / f"rule3_state_{safe}.json"
    engine = AlphaSignalEngine(rule3_state_path=path)
    engine.restore_rule3_state(_today_ist_iso())
    signal_engines[conn_id] = engine
    return engine


def evaluate_signal(engine: AlphaSignalEngine, alpha_bar: dict | None,
                    position: str, side: str | None, entry_rule=None,
                    entry_spot=None) -> dict:
    """Live signal contract:
       {"action": "ENTER"|"EXIT"|"HOLD", "side": "CALL"|"PUT"|None,
        "reason": str, "rule": str|None}

    `entry_spot` (the alpha-signal trigger spot captured at entry, spec §15)
    is threaded through together with the bar spot + locked VIX so the
    engine's v2.9.1 PC50 gap-UP spot exit overlay can evaluate. All three
    are optional; when absent the overlay is inert (Run F behaviour)."""
    if not alpha_bar or alpha_bar.get("alpha") is None:
        return {"action": "HOLD", "side": None, "reason": "no_alpha", "rule": None}

    ts = alpha_bar.get("timestamp")
    bar_time_ist = None
    if ts:
        try:
            bar_time_ist = datetime.fromisoformat(ts).astimezone(IST).time()
        except Exception:
            bar_time_ist = None

    return engine.evaluate(
        current_alpha=float(alpha_bar["alpha"]),
        position=position,
        side=side,
        tier=alpha_bar.get("tier") or alpha_bar.get("bucket") or "PC50",
        entry_rule=entry_rule,
        denom_alg=alpha_bar.get("denom_alg"),
        bar_time_ist=bar_time_ist,
        gap_direction=alpha_bar.get("gap_direction"),
        today_iso=alpha_bar.get("trade_date") or _today_ist_iso(),
        spot=alpha_bar.get("spot"),
        entry_spot=entry_spot,
        vix_at_open=alpha_bar.get("vix_at_open"),
    )


# ══════════════════════════════════════════════════════════════════════════
# Order routing — every order goes through the live_executor chokepoint
# ══════════════════════════════════════════════════════════════════════════
def _route_order(adapter, user_id, conn_id, *, action, side, symbol, qty, price,
                 dry_run, entry_rule="none", conn=None, attempt: int = 0,
                 price_fn=None):
    # D1: make the LIMIT marketable so it fills inside the confirmation-poll
    # window instead of lagging the premium. LIVE only — dry-run price is left
    # untouched to keep replay/tests byte-identical. A live entry with price_fn
    # is priced by the executor after its gates instead (see entry_price_fn).
    if dry_run:
        price_fn = None
    elif price_fn is None:
        price = _marketable_limit("BUY" if action == "ENTER" else "SELL", price)
    trade_date = _today_ist_iso()
    seq = next_intent_seq(user_id, conn_id, trade_date, conn)
    strategy_version = svc.get_config(user_id, conn_id, "strategy_version", conn)
    bar_ts = _bar_timestamp_now()
    idem_key = ex.build_idem_key(
        conn_id=conn_id, trade_date=trade_date, strategy_version=strategy_version,
        bar_timestamp=bar_ts, action=action, side=side or "none",
        entry_rule=entry_rule, symbol=symbol,
    )
    if attempt:
        # An IOC re-try inside the same minute is a NEW order, not a repeat of
        # the cancelled one; the first attempt keeps the canonical key.
        idem_key += f":ioc{attempt + 1}"
    return ex.place_idempotent(
        adapter, user_id=user_id, conn_id=conn_id, idem_key=idem_key,
        side=side or "", symbol=symbol, qty=qty, price=price, action=action,
        dry_run=dry_run, trade_date=trade_date, strategy_version=strategy_version,
        bar_timestamp=bar_ts, entry_rule=entry_rule, intent_seq=seq, conn=conn,
        price_fn=price_fn,
    )


# ══════════════════════════════════════════════════════════════════════════
# Adapter factory — build a per-conn adapter from the stored connection + creds
# ══════════════════════════════════════════════════════════════════════════
def _build_adapter(user_id: str, conn_id: str, adapter_factory=None):
    """Construct (not connect) a broker adapter for this connection. Creds are
    decrypted in-memory only. `adapter_factory` is injectable for tests."""
    row = svc.get_connection(user_id, conn_id)
    broker = (row.get("broker") or "").lower()
    cls = (adapter_factory or _ADAPTERS.get(broker))
    if cls is None:
        log.warning("no adapter for broker=%s conn=%s", broker, conn_id)
        return None
    try:
        creds = svc.load_credentials(user_id, conn_id)  # in-memory; never logged
    except Exception as e:
        log.warning("cred load failed conn=%s: %s", conn_id, type(e).__name__)
        creds = {}
    return cls(user_id=user_id, conn_id=conn_id, creds=creds)


def _connect_adapter(user_id: str, conn_id: str, adapter, row: dict) -> bool:
    """Connect/reconnect one adapter and persist the real broker status."""
    broker = (row.get("broker") or "").lower()
    try:
        adapter.connect()
        if not adapter.is_connected():
            raise RuntimeError("broker auth ping failed")
        svc.upsert_connection(
            user_id,
            conn_id,
            broker=broker,
            account_label=row.get("account_label"),
            account_ref=adapter.account_ref(),
            status="connected",
        )
        try:
            funds = adapter.available_funds()
            svc.update_connection_funds(
                user_id, conn_id, funds,
                "" if funds is not None else "funds_unavailable",
            )
        except Exception as funds_exc:
            svc.update_connection_funds(
                user_id, conn_id, None, type(funds_exc).__name__)
        return True
    except Exception as e:
        svc.upsert_connection(
            user_id,
            conn_id,
            broker=broker,
            account_label=row.get("account_label"),
            account_ref=row.get("account_ref"),
            status="disconnected",
        )
        svc.update_connection_funds(user_id, conn_id, None, type(e).__name__)
        log.warning("adapter.connect failed conn=%s: %s", conn_id, type(e).__name__)
        return False


def _ensure_connected_adapter(user_id: str, conn_id: str, *, adapters: dict,
                              adapter_factory=None):
    """Return a connected adapter, reconnecting stale cached sessions. A strategy slot gets its account's adapter
    (one broker session per account in this process) as the slot's own view (live/strategy_slots.py)."""
    account = _ensure_account_adapter(user_id, slots.base_conn(conn_id), adapters=adapters,
                                      adapter_factory=adapter_factory)
    return None if account is None else slots.view(account, user_id, conn_id, adapters)


def _strategy_adapter(user_id: str, conn_id: str, *, adapters: dict, adapter_factory=None):
    """The connected adapter, reading the index this strategy trades: Bank Nifty for bn_selective, NIFTY for every
    other strategy of this runner. Positions and contracts are filtered by it, so a Bank Nifty position read as
    NIFTY would look flat. Set every cycle: one adapter serves an account whose strategy may have changed."""
    adapter = _ensure_connected_adapter(user_id, conn_id, adapters=adapters, adapter_factory=adapter_factory)
    if adapter is not None and hasattr(adapter, "use_segment"):
        want = "BANKNIFTY" if svc.get_config(user_id, conn_id, "strategy_version") == "bn_selective" else "NIFTY"
        if getattr(adapter, "_underlying", "NIFTY") != want:
            adapter.use_segment("NFO", want)
            if hasattr(adapter, "warm_symbols"):
                adapter.warm_symbols()          # the contract list is in memory before any order needs it
    return adapter


def _ensure_account_adapter(user_id: str, conn_id: str, *, adapters: dict, adapter_factory=None):
    row = svc.get_connection(user_id, conn_id)
    adapter = adapters.get(conn_id)
    if adapter is not None and hasattr(adapter, '_creds'):
        try:
            changed = adapter._creds != svc.load_credentials(user_id, conn_id)
        except Exception:
            changed = True
        if changed:
            adapters.pop(conn_id, None)
            adapter = None
    if adapter is not None:
        try:
            if adapter.is_connected():
                return adapter
            log.warning("adapter auth ping failed conn=%s; reconnecting", conn_id)
        except Exception as e:
            log.warning("adapter auth ping errored conn=%s: %s",
                        conn_id, type(e).__name__)
        adapters.pop(conn_id, None)

    adapter = _build_adapter(user_id, conn_id, adapter_factory)
    if adapter is None:
        return None
    if not _connect_adapter(user_id, conn_id, adapter, row):
        adapters.pop(conn_id, None)
        return None
    adapters[conn_id] = adapter
    return adapter


OWN_BOOK_STRATEGIES = ("nifty_omega", "bn_selective")


def _settle_out_of_hours(user_id, conn_id, *, adapters, adapter_factory=None) -> None:
    """A record left OPEN outside the session, or while the strategy is killed: settle a close by hand now, at the
    latest before the next open. Read only at the broker, once a minute, and only while a record is open."""
    from live import hand_close
    st = svc.get_trade_state(user_id, conn_id)
    if st.get("position") != "OPEN" or int(st.get("virtual") or 0) or not hand_close.due(conn_id, 60, "out_of_hours"):
        return
    adapter = _strategy_adapter(user_id, conn_id, adapters=adapters, adapter_factory=adapter_factory)
    if adapter is not None:
        hand_close.settle_if_differs(user_id, conn_id, adapter, st, _now_ist())


# ══════════════════════════════════════════════════════════════════════════
def process_connection(user_id: str, conn_id: str, *, adapters: dict,
                       reconciled: set, task_id: str, signal_engines: dict,
                       alpha_seen: dict, adapter_factory=None) -> None:
    """One poll-cycle for a single live connection.
    All reads/writes are scoped to (user_id, conn_id) — never another user's."""
    # Single-flight: only the owning runner process drives this connection.
    if not publish_runner_heartbeat(user_id, conn_id, task_id):
        return

    from live import gold_v2_contract as gold_v2
    if gold_v2.selected(svc.get_config(user_id, conn_id, "strategy_version")):
        from live.gold_v2_runner import process
        process(user_id, conn_id, adapters=adapters)
        return
    from live import crudem_contract as crudem
    if crudem.selected(svc.get_config(user_id, conn_id, "strategy_version")):
        from live.crudem_live_runner import process
        process(user_id, conn_id, adapters=adapters)
        return

    mode = ex.get_mode(user_id, conn_id)
    if mode == ex.Mode.DISARMED:
        # A kill/disarm followed by a manual broker exit must not leave a
        # phantom OPEN row that blocks the next session. Reconcile read-only;
        # this branch can never route an order.
        st = svc.get_trade_state(user_id, conn_id)
        if (st.get("position") or "NONE").upper() == "OPEN" and not int(
            st.get("virtual") or 0
        ):
            adapter = _strategy_adapter(
                user_id, conn_id, adapters=adapters,
                adapter_factory=adapter_factory,
            )
            if adapter is not None and hasattr(adapter, "account_snapshot"):
                from live import hand_close
                hand_close.settle_if_differs(user_id, conn_id, adapter, st, _now_ist())     # books a close by hand
            elif adapter is not None:
                try:
                    pos = adapter.get_position()
                except Exception as exc:
                    log.warning(
                        "disarmed position reconcile failed conn=%s: %s",
                        conn_id, type(exc).__name__,
                    )
                else:
                    if int(pos.qty or 0) == 0:
                        svc.reset_trade_state(user_id, conn_id)
                        svc.set_config(user_id, conn_id, "reconcile_blocked", "0")
                        svc.set_config(
                            user_id, conn_id, "reconcile_message",
                            "DB open state cleared while disarmed because broker is flat",
                        )
                        log.warning(
                            "disarmed manual-exit reconcile cleared DB state conn=%s sym=%s",
                            conn_id, st.get("symbol"),
                        )
        return  # idle for this conn — evaluate nothing, place nothing

    if not market_session_available(_now_ist()):
        if mode == ex.Mode.LIVE_ARMED and svc.get_config(user_id, conn_id, "strategy_version") in OWN_BOOK_STRATEGIES:
            _settle_out_of_hours(user_id, conn_id, adapters=adapters, adapter_factory=adapter_factory)
        return

    dry_run = mode == ex.Mode.DRY_RUN

    # Build + connect at boot, then verify cached sessions each cycle.
    adapter = _strategy_adapter(
        user_id, conn_id, adapters=adapters, adapter_factory=adapter_factory)
    if adapter is None:
        return

    if svc.get_config(user_id, conn_id, "strategy_version") == "nifty_omega":
        from live.nifty_omega_runner import execute
        if not is_killed(user_id, conn_id):
            execute(user_id, conn_id, adapter, _now_ist(), dry_run)
        elif not dry_run:
            _settle_out_of_hours(user_id, conn_id, adapters=adapters, adapter_factory=adapter_factory)
        return
    if svc.get_config(user_id, conn_id, "strategy_version") == "bn_selective":
        from live.bn_selective_runner import execute
        if not is_killed(user_id, conn_id):
            execute(user_id, conn_id, adapter, _now_ist(), dry_run)
        elif not dry_run:
            _settle_out_of_hours(user_id, conn_id, adapters=adapters, adapter_factory=adapter_factory)
        return

    # A DRY_RUN position is local simulation state only. Clear it before LIVE
    # reconciliation so it is never compared with the broker book and cannot
    # leave a false mismatch block when the operator switches modes mid-trade.
    if not dry_run:
        st = svc.get_trade_state(user_id, conn_id)
        if st.get("position") == "OPEN" and int(st.get("virtual") or 0):
            log.warning(
                "LIVE mode clearing leftover DRY position state before reconcile | "
                "conn=%s sym=%s",
                conn_id, st.get("symbol"),
            )
            svc.reset_trade_state(user_id, conn_id)

    # Reconcile once per boot per conn/mode, before any signal.
    reconcile_key = (conn_id, mode.value)
    if reconcile_key not in reconciled:
        if dry_run:
            svc.set_config(user_id, conn_id, "reconcile_blocked", "0")
            svc.set_config(user_id, conn_id, "reconcile_message", "")
            reconciled.add(reconcile_key)
            log.info("reconcile conn=%s skipped in DRY_RUN", conn_id)
        else:
            rec = reconcile_on_startup(adapter, user_id, conn_id)
            reconciled.add(reconcile_key)
            log.info("reconcile conn=%s ok=%s msg=%s", conn_id, rec.ok, rec.message)

    if is_killed(user_id, conn_id):
        return  # hard halt of new activity for this conn

    now_t = _now_ist().time()

    st = svc.get_trade_state(user_id, conn_id)

    # ── Stale-position guard (2026-06-12 incident) ────────────────────────
    # An OPEN trade state from a PREVIOUS IST date must never be acted on:
    # positions are intraday (MIS/INTRADAY) — by the next morning the broker
    # auto-squared it or the user exited manually. Acting on it would either
    # attempt a naked SELL or fabricate PnL from a day-old entry price.
    # Reset WITHOUT recording any trade.
    if st.get("position") == "OPEN":
        entry_date = _ist_date_of(st.get("entry_time"))
        if entry_date is not None and entry_date != _today_ist_iso():
            log.warning(
                "stale OPEN state from %s cleared (no trade recorded) | conn=%s sym=%s",
                entry_date, conn_id, st.get("symbol"),
            )
            svc.reset_trade_state(user_id, conn_id)
            svc.set_config(user_id, conn_id, "reconcile_blocked", "0")
            svc.set_config(
                user_id, conn_id, "reconcile_message",
                f"stale {entry_date} position state cleared at startup — no PnL recorded",
            )
            notify_telegram(
                f"⚠️ Cleared stale {entry_date} position state for {st.get('symbol')} "
                f"(no trade recorded — verify at broker)"
            )
            st = svc.get_trade_state(user_id, conn_id)

    # ── Mode-isolation guard ──────────────────────────────────────────────
    # A position entered in LIVE mode (virtual=0) must never be exited by the
    # DRY path (it would fabricate dry PnL while real money still sits at the
    # broker), and a dry position (virtual=1) means nothing to the LIVE path.
    if dry_run and st.get("position") == "OPEN" and not int(st.get("virtual") or 0):
        msg = ("DRY mode found a LIVE-entered position state "
               f"({st.get('symbol')}) — automation paused; re-arm LIVE to manage "
               "it or resolve at the broker")
        if svc.get_config(user_id, conn_id, "reconcile_message") != msg:
            log.warning("mode mismatch | conn=%s %s", conn_id, msg)
            svc.set_config(user_id, conn_id, "reconcile_message", msg)
            notify_telegram(f"⚠️ {msg}")
        return
    try:
        pos = adapter.get_position()
    except Exception as e:
        log.warning("get_position failed conn=%s: %s", conn_id, type(e).__name__)
        return
    broker_open = pos.qty > 0
    db_open = st.get("position") == "OPEN"

    if not dry_run and db_open:
        db_symbol = str(st.get("symbol") or "").strip().upper()
        broker_symbol = str(pos.symbol or "").strip().upper()
        db_qty = int(st.get("qty") or 0) or svc.get_lots(user_id, conn_id) * LOT_SIZE
        if int(pos.qty or 0) < 0:
            msg = (
                f"MISMATCH db={db_symbol}/{db_qty} "
                f"broker={broker_symbol}/{pos.qty}; short position detected, cycle skipped"
            )
            log.warning("live state mismatch | conn=%s %s", conn_id, msg)
            return
        if not broker_open:
            log.warning(
                "live state stale: DB open but broker has no matching long; "
                "resetting DB state | conn=%s db=%s/%s broker=%s/%s",
                conn_id, db_symbol, db_qty, broker_symbol, pos.qty,
            )
            svc.reset_trade_state(user_id, conn_id)
            svc.set_config(user_id, conn_id, "reconcile_blocked", "0")
            svc.set_config(
                user_id,
                conn_id,
                "reconcile_message",
                "DB open state cleared because broker is flat/not long",
            )
            st = svc.get_trade_state(user_id, conn_id)
            db_open = False
        elif broker_symbol != db_symbol or int(pos.qty or 0) != abs(db_qty):
            # The DB row is stale; the broker book drives current_* below.
            log.warning(
                "live state differs (broker book used) | conn=%s db=%s/%s broker=%s/%s",
                conn_id, db_symbol, db_qty, broker_symbol, pos.qty,
            )

    current_open = db_open if dry_run else broker_open
    current_symbol = st.get("symbol") if dry_run and db_open else pos.symbol
    current_side = st.get("side") if dry_run and db_open else pos.side
    current_qty = (
        int(st.get("qty") or 0) or svc.get_lots(user_id, conn_id) * LOT_SIZE
        if dry_run and db_open
        else abs(pos.qty)
    )

    # ── EOD watchdog (independent of signal cycle) ────────────────────────
    # At/after the cutoff: square off any open position, then AUTO-DISARM a
    # LIVE_ARMED connection (a live bot must never stay armed overnight).
    # DRY_RUN stays armed — only real-money arming is turned off. No new
    # entries are ever evaluated past the cutoff.
    if eod_watchdog(now_t):
        squared_off = not current_open
        if current_open:
            exit_price = _fast_ltp(adapter, current_symbol)
            result = _route_order(adapter, user_id, conn_id, action="EXIT", side=current_side,
                                  symbol=current_symbol, qty=current_qty, price=exit_price,
                                  dry_run=dry_run)
            if _order_applied(result.status, dry_run=dry_run):
                _record_exit_result(
                    user_id,
                    conn_id,
                    st,
                    exit_price=result.avg_fill_price or exit_price,
                    qty=current_qty,
                    reason="eod",
                    dry_run=dry_run,
                )
                svc.reset_trade_state(user_id, conn_id)
                squared_off = True
        if squared_off and mode == ex.Mode.LIVE_ARMED:
            try:
                ex.disarm(user_id, conn_id)
                log.info("EOD auto-disarm | conn=%s", conn_id)
                notify_telegram("🔒 EOD: LIVE disarmed (flat) — re-arm tomorrow to trade")
            except Exception as e:
                log.warning("EOD disarm failed conn=%s: %s", conn_id, type(e).__name__)
        return

    blocked = svc.get_config_int(user_id, conn_id, "reconcile_blocked") == 1
    alpha_bar = get_latest_alpha()
    if alpha_bar is None:
        return

    # decision_engine: "champion_replay" routes the single book through the
    # replay-to-now champion engine (live.engine.champion_decider) — the SAME
    # source of truth the paper tracker and research use (Rule 1/2/3 + v7.6/v7.7/
    # v7.8/v7.9-D2/v7.11 + trail + wall). Default "signal_engine" = legacy path.
    # In champion mode the trail + v7.11 exits live INSIDE the replay, so the
    # standalone trail/drift blocks below are skipped to avoid double exits.
    use_champion = svc.get_config(user_id, conn_id, "decision_engine") == "champion_replay"
    strategy_version = svc.get_config(user_id, conn_id, "strategy_version")
    v212_recovery = strategy_version == "v2.12"
    v212_close_confirmed = strategy_version == "v2.12_closed_confirmed"
    # v2.14 is B10 plus the PC50 CALL suppression carried by live_policy.
    v212_b10 = strategy_version in ("v2.12_b10", "v2.14")
    # v2.14e runs on the same close-confirmed replay; its Renko overlay and 14:00
    # entry cut-off are carried by live_policy.
    v212_b10 = v212_b10 or strategy_version == "v2.14e"
    v213_additive = strategy_version == "v2.13"
    live_policy = champion_live_policy(strategy_version)
    recovery_replay = (v212_recovery or v212_close_confirmed or v212_b10
                       or v213_additive)

    # v2.12 decisions are canonical and have no live-only timing overlay.
    # Bot A/v22 PC400 trail is a per-cycle spot exit, not an alpha-bar exit.
    # Run it before alpha_seen de-duplication so repeated polls can arm/fire it.
    if current_open and not use_champion:
        trail = evaluate_pc400_spot_trail(st, alpha_bar, get_spot_trail_snapshot(st))
        if trail is not None:
            prior_peak = _as_float(st.get("peak_pnl")) or 0.0
            if trail["peak_pnl"] > prior_peak:
                st["peak_pnl"] = trail["peak_pnl"]
                svc.save_trade_state(user_id, conn_id, st)
            if trail["exit"]:
                log.info(
                    "spot trail exit conn=%s side=%s spot_pnl=%.2f peak_pnl=%.2f stop=%s",
                    conn_id, current_side, trail["pnl"], trail["peak_pnl"], trail["stop"],
                )
                exit_price = _fast_ltp(adapter, current_symbol)
                result = _route_order(
                    adapter, user_id, conn_id, action="EXIT", side=current_side,
                    symbol=current_symbol, qty=current_qty, price=exit_price,
                    dry_run=dry_run,
                )
                if _order_applied(result.status, dry_run=dry_run):
                    _record_exit_result(
                        user_id,
                        conn_id,
                        st,
                        exit_price=result.avg_fill_price or exit_price,
                        qty=current_qty,
                        reason=trail["reason"],
                        dry_run=dry_run,
                    )
                    svc.reset_trade_state(user_id, conn_id)
                return

    # v7.11 PC400 gap-DN PUT drift-protective stop. Ported 2026-06-19 — it was
    # defined (v711_drift_update) but never wired into the live path, so the bot
    # diverged from the validated research sim (which exits the drifted PUT at
    # break-even instead of riding it to the alpha SL). Per-trade state lives in
    # the trade-state dict; compares the completed bar spot to the protective stop.
    if current_open and (current_side or "").upper() == "PUT" and not use_champion:
        _tier = (alpha_bar.get("tier") or alpha_bar.get("bucket") or "").upper()
        _gap = (alpha_bar.get("gap_direction") or "").upper()
        _es = _as_float(st.get("entry_spot"))
        _ca = _as_float(alpha_bar.get("alpha"))
        _cs = _as_float(alpha_bar.get("spot"))
        if _tier in ("PC400", "PC800") and _gap == "DOWN" and _es is not None and _ca is not None:
            dd = v711_drift_update(
                st.get("drift_min_alpha"), bool(st.get("drift_confirmation_reached")),
                bool(st.get("drift_protective_armed")), st.get("drift_protective_stop"),
                _ca, _es)
            if any(st.get(k) != v for k, v in dd.items()):
                st.update(dd)
                svc.save_trade_state(user_id, conn_id, st)
            if (dd["drift_protective_armed"] and dd["drift_protective_stop"] is not None
                    and _cs is not None and _cs >= dd["drift_protective_stop"]):
                exit_price = _fast_ltp(adapter, current_symbol)
                result = _route_order(adapter, user_id, conn_id, action="EXIT",
                                      side=current_side, symbol=current_symbol,
                                      qty=current_qty, price=exit_price, dry_run=dry_run)
                if _order_applied(result.status, dry_run=dry_run):
                    _record_exit_result(
                        user_id, conn_id, st,
                        exit_price=result.avg_fill_price or exit_price,
                        qty=current_qty, reason="v711_drift_stop", dry_run=dry_run)
                    svc.reset_trade_state(user_id, conn_id)
                return

    # ── entry-spot stop overlay (per-strategy trigger) ───────────────────
    # The decision stream stays canonical (the recovery-enabled replay below);
    # this overlay only controls WHEN the entry-spot stop executes.
    #   v2.13 -> fast tick stop past a noise buffer (ENTRY_SPOT_TICK_BUFFER):
    #            exit the instant the live spot breaches the anchor by >=5 pts.
    #   v2.12 -> never enters this block; completed replay owns the stop.
    # Re-entry is never taken here — it stays canonical. The champion cursor is
    # deliberately NOT advanced: the replay books the same stop at the candle
    # close and the already-flat acknowledgement consumes that event, so live
    # and paper record the SAME canonical segment. A missing spot/anchor skips
    # silently (never a spurious stop).
    # Gate on the DB state being OPEN too (not broker truth alone): after a
    # recorded exit the broker book can lag a few seconds, and a broker-open/
    # DB-flat window must never re-fire the overlay (2026-07-10 incident).
    _db_open = (st.get("position") or "NONE").upper() == "OPEN"
    if current_open and _db_open and use_champion and live_policy.fast_stop_overlay:
        _anchor = _as_float(st.get("entry_spot"))
        _tick = _as_float(_fast_spot())
        _side_u = (current_side or "").upper()
        _hit = _entry_spot_stop_hit(
            side=current_side, anchor=_anchor, tick=_tick)
        if _hit:
            exit_price = _fast_ltp(adapter, current_symbol)
            result = _route_order(
                adapter, user_id, conn_id, action="EXIT", side=current_side,
                symbol=current_symbol, qty=current_qty, price=exit_price,
                dry_run=dry_run)
            if _freshly_applied(result, dry_run=dry_run):
                _record_exit_result(
                    user_id, conn_id, st,
                    exit_price=result.avg_fill_price or exit_price,
                    qty=current_qty, reason="ENTRY_SPOT_SL_TICK",
                    dry_run=dry_run)
                # reset preserves the champion cursor, so the replay's own
                # stop event acks while flat instead of re-exiting.
                svc.reset_trade_state(user_id, conn_id)
                log.info(
                    "%s tick stop conn=%s side=%s anchor=%.2f spot=%.2f",
                    strategy_version, conn_id, _side_u, _anchor, _tick)
            return

    trade_date = _today_ist_iso()
    alpha_key = (alpha_bar.get("timestamp"), alpha_bar.get("alpha"))
    if use_champion and recovery_replay:
        # Re-evaluate when either an exact-mark alpha arrives or a new completed
        # one-minute OHLC candle arrives. This is the paper replay's event clock.
        alpha_key += (champion_inputs.latest_completed_ohlc_minute(trade_date),)
        if live_policy.boundary_tick_close:
            # Close-confirmed additionally wakes on its own minute rollover, so
            # the minute that just ended is decided on the first poll after :00
            # rather than whenever the collector finishes writing it. The
            # collector key stays in the tuple on purpose: when the real candle
            # lands the replay re-runs and converges on collector truth, while
            # the champion cursor below suppresses any duplicate exit/re-entry.
            alpha_key += (_boundary_key(trade_date),)
    if alpha_seen.get(conn_id) == alpha_key:
        return
    alpha_seen[conn_id] = alpha_key

    if use_champion:
        # v2.12 uses the exact same replay flags as paper. The persisted closed
        # count below prevents a same-side stop/re-entry from collapsing to HOLD.
        # At the boundary immediately after a completed trigger candle, Kite
        # historical OHLC does not yet contain the new candle. The current Kite
        # index spot is the live executable proxy for that next-candle open.
        # v2.12 must remain byte-for-byte event aligned with paper: both wait
        # for the same completed one-minute OHLC and never substitute a current
        # Kite tick for a future candle open. v2.13 retains its explicit fast
        # risk-authority path.
        live_execution_spot = (
            _fast_spot() if live_policy.next_open_fallback else None
        )
        # Only close-confirmed supplies tick-built minutes; v2.12 and v2.13 pass
        # None and so keep consuming exactly the candles they consume today.
        boundary_minutes = (
            _boundary_minutes(trade_date)
            if live_policy.boundary_tick_close else None
        )
        target = champion_decider.champion_target(
            trade_date, now_ist=_now_ist(),
            enable_entry_spot_recovery=(
                v212_recovery or v212_close_confirmed or v212_b10),
            entry_spot_close_confirmed=(v212_close_confirmed or v212_b10),
            entry_spot_exit_buffer=live_policy.entry_spot_exit_buffer,
            entry_spot_check_entry_bar=live_policy.entry_spot_check_entry_bar,
            suppress_pc50_call_entries=live_policy.suppress_pc50_call_entries,
            entry_spot_renko_brick=live_policy.entry_spot_renko_brick,
            entry_spot_renko_reversal=live_policy.entry_spot_renko_reversal,
            no_entry_from_minute=live_policy.no_entry_from_minute,
            enable_v211_risk_authority=v213_additive,
            live_execution_spot=live_execution_spot,
            extra_minutes=boundary_minutes)
        target_closed_count = int((target or {}).get("n_closed") or 0)
        target_event_id = (target or {}).get("last_closed_event_id")
        if recovery_replay and (
                st.get("champion_trade_date") != trade_date
                or st.get("champion_strategy_version") != strategy_version):
            # First observation of a date adopts the canonical replay cursor;
            # historical events cannot safely be sent to a broker after startup.
            # An open legacy v2.12 row is only version-stamped, preserving its
            # cursor so a pending event is still reconciled after this deploy.
            _scope_champion_cursor(
                user_id, conn_id, st, trade_date=trade_date,
                strategy_version=strategy_version,
                target_count=target_closed_count,
                target_event_id=target_event_id)
        closed_count_seen = int(st.get("champion_closed_count") or 0)
        if recovery_replay:
            sig = champion_decider.reconcile_replay_event(
                target, current_side if current_open else None,
                closed_count_seen=closed_count_seen,
            )
        else:
            sig = champion_decider.reconcile(
                target, current_side if current_open else None
            )
        replay_event_pending = (
            recovery_replay and target_closed_count > closed_count_seen
        )
        # If already flat, acknowledge the closed segment now; the final replay
        # target below may immediately request its canonical recovery re-entry.
        if replay_event_pending and not current_open:
            _advance_champion_cursor(
                user_id, conn_id, st, count=target_closed_count,
                event_id=target_event_id)
        champ_entry_spot = (target or {}).get("entry_spot")
        # Anchor self-heal: the replay is canonical for the stop barrier. If a
        # late-arriving candle revises the replay's anchored entry_spot, the
        # persisted anchor (which drives the tick overlay above) follows it —
        # 2026-07-08: a 3-pt live-vs-paper anchor gap held a stop 8 minutes
        # past paper's exit and cost -29 premium points.
        if (recovery_replay and current_open
                and (st.get("position") or "NONE").upper() == "OPEN"
                and champ_entry_spot is not None
                and (target or {}).get("position") == (current_side or "").upper()):
            # DB-open required: healing entry_spot onto a flat state row would
            # re-arm the tick overlay during a broker-lag window (2026-07-10).
            _canon_anchor = _as_float(champ_entry_spot)
            if (_canon_anchor is not None
                    and _as_float(st.get("entry_spot")) != _canon_anchor):
                st["entry_spot"] = _canon_anchor
                svc.save_trade_state(user_id, conn_id, st)
                log.info("%s anchor synced to replay conn=%s entry_spot=%.2f",
                         strategy_version, conn_id, _canon_anchor)
        log.info("champion conn=%s ts=%s pos=%s target=%s sig=%s",
                 conn_id, alpha_bar.get("timestamp"),
                 "OPEN" if current_open else "NONE", target, sig)
    else:
        replay_event_pending = False
        target_closed_count = 0
        target_event_id = None
        engine = _engine_for(conn_id, signal_engines)
        sig = evaluate_signal(
            engine,
            alpha_bar,
            "OPEN" if current_open else "NONE",
            current_side,
            entry_rule=st.get("entry_rule"),
            entry_spot=st.get("entry_spot"),
        )
        champ_entry_spot = None
        log.info("signal conn=%s ts=%s tier=%s alpha=%s pos=%s sig=%s",
                 conn_id, alpha_bar.get("timestamp"), alpha_bar.get("tier"),
                 alpha_bar.get("alpha"), "OPEN" if current_open else "NONE", sig)

    # The replay already opens nothing from the cut-off. This covers what the replay
    # cannot see: a position it opened earlier that this account does not hold (armed
    # late, an entry that never filled, a restart) must not be bought after the cut-off.
    if (sig["action"] == "ENTER" and not current_open
            and entries_closed_now(live_policy, _now_ist())):
        log.info("%s conn=%s: no new position from %02d:%02d -- staying flat (replay holds %s)",
                 strategy_version, conn_id, live_policy.no_entry_from_minute // 60,
                 live_policy.no_entry_from_minute % 60, sig.get("side"))
        return

    if (sig["action"] == "ENTER" and not current_open and not blocked
            and check_daily_loss(user_id, conn_id)):
        side = sig["side"]
        slots.claim_entry_turn(user_id, conn_id, dry_run=dry_run)    # several strategies: priority before sizing
        configured_lots = svc.get_lots(user_id, conn_id)
        qty = ex.freeze_capped_lots(configured_lots, LOT_SIZE, "NIFTY") * LOT_SIZE
        contract_spot = (
            (target or {}).get("execution_entry_spot", champ_entry_spot)
            if use_champion else None
        )
        symbol, price = resolve_affordable_option(
            adapter, side, qty, trade_date=trade_date,
            reference_spot=contract_spot)
        if use_champion and recovery_replay:
            # Unknown/rejected outcomes must be retried idempotently next poll.
            alpha_seen.pop(conn_id, None)
        # IOC entry burst: price after the gates from the live ask, re-quote and
        # resend at once on a no-fill, and never chase past the anchored cap.
        signal_key = (f"{trade_date}|{side}|{sig.get('rule')}|"
                      f"{target_closed_count}|{champ_entry_spot}")
        sent: dict = {}
        price_fn = None
        if not dry_run:
            anchor = entry_chase_anchor(user_id, conn_id, signal_key, price)
            price_fn = entry_price_fn(symbol, anchor * (1 + ENTRY_CHASE_CAP_PCT), sent)
        if qty < configured_lots * LOT_SIZE:
            notify_telegram(f"ENTER {side}: {configured_lots} lots is above the NIFTY freeze "
                            f"quantity; sending {qty // LOT_SIZE} lots")
        burst_started = time.monotonic()
        attempts = step_downs = 0
        partial = False
        while True:
            attempts += 1
            # The runner is plainly alive: refresh its ownership heartbeat so a
            # stalled heartbeat thread cannot fail the decision-ABI gate.
            publish_runner_heartbeat(user_id, conn_id, task_id)
            result = _route_order(adapter, user_id, conn_id, action="ENTER", side=side,
                                  symbol=symbol, qty=qty, price=price, dry_run=dry_run,
                                  entry_rule=sig.get("rule") or "none",
                                  attempt=attempts - 1, price_fn=price_fn)
            smaller = None if dry_run else ex.stepped_down_lots(qty // LOT_SIZE, result)
            if smaller and step_downs < ex.LOT_STEP_DOWN_MAX:
                step_downs += 1
                reason = str(ex.rejection_reason(result))[:150]
                log.warning("ENTER %s %s %d lots refused for size (%s) -- retrying with %d lots",
                            side, symbol, qty // LOT_SIZE, reason, smaller)
                notify_telegram(f"⚠️ ENTER {side} {symbol} {qty // LOT_SIZE} lots rejected "
                                f"({reason}) — retrying with {smaller} lots")
                qty = smaller * LOT_SIZE
                continue
            no_fill = (str(result.status or "").upper() in _IOC_NO_FILL
                       and not (result.raw or {}).get("idempotent_skip"))
            got = None if dry_run else ex.filled_qty(result)
            if no_fill and got and got > 0:
                # IOC part-filled: hold what filled; re-sending would add to it.
                qty, no_fill, partial = got, False, True
            if (dry_run or not no_fill or attempts - step_downs >= ENTRY_IOC_ATTEMPTS
                    or time.monotonic() - burst_started > ENTRY_RETRY_WINDOW_S):
                break
            log.info("IOC entry not filled (%d/%d) conn=%s %s limit=%s ask=%s -- re-quoting",
                     attempts - step_downs, ENTRY_IOC_ATTEMPTS, conn_id, symbol,
                     sent.get("limit"), sent.get("ask"))
        if sent.get("limit"):
            price = sent["limit"]
        if not dry_run and no_fill:
            notify_telegram(
                f"⚠️ ENTER {side} {symbol} not filled after {attempts - step_downs} IOC tries "
                f"(last limit {sent.get('limit')}, ask {sent.get('ask')}) -- will retry "
                "next cycle while the signal holds")
        got = None if dry_run else ex.filled_qty(result)
        if got and got > 0 and _order_applied(result.status, dry_run=False):
            qty = got
        if partial:
            notify_telegram(f"⚠️ ENTER {side} {symbol} part-filled: holding {qty // LOT_SIZE} "
                            f"lots ({qty} qty)")
        if partial or _order_accepted(result, dry_run=dry_run):  # D2: record working fills too
            state_symbol = (result.raw or {}).get("broker_symbol") or symbol
            st.update({"position": "OPEN", "side": side, "symbol": state_symbol,
                       "entry_price": result.avg_fill_price or price, "entry_time": _now_iso(),
                       "qty": qty,
                       "virtual": 1 if dry_run else 0,
                       "entry_rule": sig.get("rule"),
                       "entry_spot": champ_entry_spot if use_champion else alpha_bar.get("spot"),
                       "drift_min_alpha": None, "drift_confirmation_reached": False,
                       "drift_protective_armed": False, "drift_protective_stop": None})
            svc.save_trade_state(user_id, conn_id, st)
            entry_price = result.avg_fill_price or price
            msg = (
                f"🟢 ENTER {side} {state_symbol} @ {entry_price} | rule={sig.get('rule')} "
                f"| spot={alpha_bar.get('spot')} | alpha={alpha_bar.get('alpha')}"
            )
            if dry_run:
                msg += " [DRY-RUN]"
            notify_telegram(msg)
        elif str(result.status or "").upper() in ("FAILED", "REJECTED"):
            # 2026-09-25: two broker rejections went unnoticed. Surface the
            # broker's own reason (order_transport keeps it) the moment it happens.
            reason = str(ex.rejection_reason(result) or (result.raw or {}).get("message")
                         or "no reason given")[:200]
            notify_telegram(f"⚠️ ENTER {side} {symbol} {qty // LOT_SIZE} lots "
                            f"{str(result.status).upper()} at broker — {reason}")
        elif result.status == "PRICE_SKIP":
            notify_telegram(
                f"⚠️ ENTER {side} {symbol} skipped — ask {sent.get('ask')} is past the "
                f"{ENTRY_CHASE_CAP_PCT:.0%} chase cap (or no quote)")

    elif sig["action"] == "EXIT" and current_open:
        exit_price = _fast_ltp(adapter, current_symbol)
        if use_champion and recovery_replay:
            # On success this also permits the canonical recovery ENTER on the
            # next poll, without waiting for another minute or alpha mark.
            alpha_seen.pop(conn_id, None)
        result = _route_order(adapter, user_id, conn_id, action="EXIT", side=current_side,
                              symbol=current_symbol, qty=current_qty,
                              price=exit_price, dry_run=dry_run)
        if _freshly_applied(result, dry_run=dry_run):
            if replay_event_pending:
                _advance_champion_cursor(
                    user_id, conn_id, st, count=target_closed_count,
                    event_id=target_event_id)
            if _as_float(st.get("entry_price")) is not None:
                _record_exit_result(
                    user_id,
                    conn_id,
                    st,
                    exit_price=result.avg_fill_price or exit_price,
                    qty=current_qty,
                    reason=sig.get("reason") or "signal_exit",
                    dry_run=dry_run,
                )
            else:
                # Flattening a broker position the DB never tracked (orphan
                # after a state desync) is the right ORDER, but booking P&L
                # from an empty state fabricates profit (2026-07-10: two
                # phantom rows, +34k fake). Log loudly instead.
                log.warning(
                    "orphan broker position flattened without ledger entry | "
                    "conn=%s %s %s x%s @ %s — no trade recorded, verify at broker",
                    conn_id, current_side, current_symbol, current_qty,
                    result.avg_fill_price or exit_price)
                notify_telegram(
                    f"⚠️ Orphan {current_side} {current_symbol} flattened @ "
                    f"{result.avg_fill_price or exit_price} — no ledger entry; "
                    "verify at broker")
            svc.reset_trade_state(user_id, conn_id)


# ══════════════════════════════════════════════════════════════════════════
# Main loop — iterate ALL active connections
# ══════════════════════════════════════════════════════════════════════════
def run(task_id: str = None, max_cycles: int = None,
        adapter_factory=None) -> None:
    """PA always-on entry. Boots the live schema, then loops forever (or
    `max_cycles` for tests), each pass iterating EVERY active connection and
    processing it independently. `adapter_factory` is injectable for tests."""
    task_id = task_id or f"live_runner:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    init_live_db()
    log.info("live_runner boot | task=%s | gold_abi=%s | crudem_abi=%s | crudem_trailing_abi=%s",
             task_id, ex.gold_v2.ABI, ex.crudem.ABI, ex.crudem.TRAILING_ABI)

    heartbeat_stop = threading.Event()
    heartbeat_thread = None
    sampler_thread = None
    if max_cycles is None:
        heartbeat_thread = threading.Thread(
            target=_heartbeat_loop,
            args=(task_id, heartbeat_stop),
            name="live-runner-heartbeat",
            daemon=True,
        )
        heartbeat_thread.start()
        sampler_thread = threading.Thread(
            target=_spot_sampler_loop,
            args=(heartbeat_stop,),
            name="live-runner-spot-sampler",
            daemon=True,
        )
        sampler_thread.start()

    adapters: dict = {}     # conn_id -> live adapter (built once, reused)
    reconciled: set = set()  # conn_ids reconciled this boot
    signal_engines: dict = {}
    alpha_seen: dict = {}
    cycles = 0
    stall_dumps = 0
    try:
        while True:
            try:
                # The spot sampler thread owns the boundary clock in production.
                # Bounded test runs have no thread, so they keep one inline
                # sample per cycle before any connection is processed.
                if sampler_thread is None:
                    poll_global_spot_tick()
                for (user_id, conn_id) in svc.runner_connections():
                    watch = sampler_thread is not None and stall_dumps < CYCLE_STALL_DUMPS
                    if watch:
                        faulthandler.dump_traceback_later(CYCLE_STALL_DUMP_S, exit=False)
                    started = time.monotonic()
                    try:
                        process_connection(
                            user_id, conn_id, adapters=adapters,
                            reconciled=reconciled, task_id=task_id,
                            signal_engines=signal_engines, alpha_seen=alpha_seen,
                            adapter_factory=adapter_factory,
                        )
                    except Exception as e:
                        # One connection's failure NEVER aborts the others.
                        log.error("conn %s cycle error: %s", conn_id, e)
                    finally:
                        slots.release_entry_turn(user_id, conn_id)
                        took = time.monotonic() - started
                        if watch:
                            faulthandler.cancel_dump_traceback_later()
                            if took >= CYCLE_STALL_DUMP_S:
                                stall_dumps += 1
                        if took >= CYCLE_SLOW_LOG_S:
                            log.info("cycle timing conn=%s took %.1fs", conn_id, took)
            except Exception as e:
                log.error("runner loop error: %s", e)

            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                log.info("live_runner stopping after %d cycles", cycles)
                return
            time.sleep(POLL_INTERVAL)
    finally:
        heartbeat_stop.set()
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=_HEARTBEAT_INTERVAL_S + 1)
        if sampler_thread is not None:
            sampler_thread.join(timeout=SPOT_SAMPLE_INTERVAL_S + 5)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run()
