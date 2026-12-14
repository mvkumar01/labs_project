"""Bank Nifty Selective execution through the live runner's order rails (decisions: live/engine/bn_selective.py).

One cycle (about every 2 s) per strategy:
  flat   at a new 5-minute mark, once its snapshot is in the store: the book's entry rule. A signal is bought as an
         IOC limit from the live ask, up to three tries, never past the 5% chase cap, only within FRESH_S of the mark.
         One trade a day; an entry that could not be bought is not chased later.
  open   15:25 close, a manual exit, the book's exits at each new mark, and between marks the index price against the
         stop / trail level the last mark set. An exit once decided is kept until the position is gone.

State: the position is the shared live_trade_state row. The day's record (signal, contract, exit decision) is the
JSON in live_config 'bn_selective_day'; it is written before the order so a restart neither re-enters nor loses the
stop. The Kite symbol in it prices the position: Angel's own symbol is what the broker book shows.
"""
from __future__ import annotations

from datetime import datetime
import json
import math
import time as clock

from labs.engine import bn_alpha_tracker as core
from labs.engine.bn_alpha_tracker import BnAlphaInputError
from live import live_executor as ex, live_service as svc
from live import strategy_slots as slots
from live.engine import bn_selective as bn
from live.notify import notify_telegram

DAY_KEY = "bn_selective_day"
NAME = "Bank Nifty Selective"
ENTRY_TRIES = 3
REFERENCE_RETRY_S = 20.0
ALERT_AFTER_S = 60               # a data fault is reported once it has lasted this long into a mark
_day_ref: dict = {}              # day -> reference inputs (previous close), locked once read
_ref_tried: dict = {}
_memo: dict = {}                 # (conn_id, dry_run) -> this process's view: last mark handled, current level


def reset_memory() -> None:
    for d in (_day_ref, _ref_tried, _memo):
        d.clear()


# ── the day's record ──────────────────────────────────────────────────────────────────────────────────────────
def load_day(user_id, conn_id, day, dry_run) -> dict:
    raw = svc.get_config(user_id, conn_id, DAY_KEY)
    try:
        rec = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        rec = {}
    return rec if rec.get("day") == day and bool(rec.get("dry_run")) == bool(dry_run) else {}


def save_day(user_id, conn_id, rec) -> None:
    svc.set_config(user_id, conn_id, DAY_KEY, json.dumps(rec))


# ── market reads ──────────────────────────────────────────────────────────────────────────────────────────────
def index_price():
    """Nifty Bank last price from the labs Kite data session, or None."""
    from live import live_runner as runner
    try:
        from auth.session_manager import get_kite
        v = float(get_kite().ltp("NSE:NIFTY BANK")["NSE:NIFTY BANK"]["last_price"])
        return v if v > 0 and math.isfinite(v) else None
    except Exception as e:
        runner.log.warning("Nifty Bank price read failed: %s", type(e).__name__)
        return None


def day_reference(day):
    if day in _day_ref:
        return _day_ref[day]
    tried = _ref_tried.get(day)
    if tried is not None and clock.monotonic() - tried < REFERENCE_RETRY_S:
        return None
    _ref_tried[day] = clock.monotonic()
    ref = bn.reference(day)                     # raises when Kite has no official close: logged by the caller
    _day_ref.clear()
    _day_ref[day] = ref
    return ref


def snapshot_may_be_in(day, mark) -> bool:
    """False while today's option file was last written before `mark`: reading the whole file cannot help yet."""
    path = core.SHARED_LIVE_DIR / day / f"{bn.UNDERLYING}_options_1min.csv"
    try:
        return path.stat().st_mtime >= mark.replace(tzinfo=core.IST).timestamp()
    except OSError:
        return True                             # let the reader say what is wrong


def mark_inputs(now, mark, memo, log):
    """The session up to `mark`, or None when it is not ready (asked again next cycle)."""
    day = now.date().isoformat()
    if not snapshot_may_be_in(day, mark):
        return None
    try:
        ref = day_reference(day)
        strict = (now - mark).total_seconds() < bn.COMPLETE_WAIT_S
        return None if ref is None else bn.inputs(day, mark, ref, strict=strict)
    except bn.NotReady:
        return None
    except BnAlphaInputError as e:
        # In the first minute the day's files may simply not be there yet: ask again, alert only when it persists.
        if (now - mark).total_seconds() >= ALERT_AFTER_S and memo.get("input_error") != str(e):
            memo["input_error"] = str(e)
            log.warning("%s inputs: %s", NAME, e)
            notify_telegram(f"⚠️ {NAME}: no trading on this data - {e}")
        return None
    except Exception as e:                       # a half-written file must not stop the price stop from being watched
        log.warning("%s inputs at %s unreadable: %s", NAME, f"{mark:%H:%M}", type(e).__name__)
        return None


# ── one cycle ─────────────────────────────────────────────────────────────────────────────────────────────────
def execute(user_id, conn_id, adapter, now, dry_run):
    from live import live_runner as runner
    now = now.replace(tzinfo=None)
    day = now.date().isoformat()
    memo = _memo.setdefault((conn_id, bool(dry_run)), {})
    if memo.get("day") != day:
        memo.clear()
        memo["day"] = day
    state = svc.get_trade_state(user_id, conn_id)
    opened = state.get("position") == "OPEN"
    if opened and bool(int(state.get("virtual") or 0)) != dry_run:
        if not dry_run:                         # a dry-run position left when the strategy went live
            svc.reset_trade_state(user_id, conn_id)
        return
    if opened and runner._ist_date_of(state.get("entry_time")) != day:
        _stale(user_id, conn_id, adapter, state, dry_run, memo)
        return
    rec = load_day(user_id, conn_id, day, dry_run)
    if not dry_run and not opened and rec.get("sent") and not rec.get("filled") and not rec.get("missed"):
        if not _settle_entry(user_id, conn_id, adapter, rec, state):
            return
        state = svc.get_trade_state(user_id, conn_id)
        opened = state.get("position") == "OPEN"
    if opened:
        _manage(user_id, conn_id, adapter, now, dry_run, state, rec, memo)
    else:
        _enter(user_id, conn_id, adapter, now, dry_run, state, rec, memo)


def _stale(user_id, conn_id, adapter, state, dry_run, memo) -> None:
    """An OPEN row from an earlier day: intraday positions are squared off by the broker."""
    if not dry_run and int(adapter.get_position().qty or 0) != 0:
        if not memo.get("stale_alert"):
            memo["stale_alert"] = True
            notify_telegram(f"⚠️ {NAME}: a position from an earlier day ({state.get('symbol')}) is still open at the "
                            "broker. Close it by hand; the strategy will not trade until it is gone.")
        return
    svc.reset_trade_state(user_id, conn_id)


# ── entry ─────────────────────────────────────────────────────────────────────────────────────────────────────
def _enter(user_id, conn_id, adapter, now, dry_run, state, rec, memo) -> None:
    from live import live_runner as runner
    log = runner.log
    mark = bn.mark_at(now)
    if rec.get("mark") or mark is None or mark.time() > bn.LAST_ENTRY or memo.get("mark") == mark:
        return
    age = (now - mark).total_seconds()
    if age > bn.FRESH_S:
        log.info("%s mark %s: no complete snapshot within %d s, skipped | conn=%s", NAME, f"{mark:%H:%M}",
                 bn.FRESH_S, conn_id)
        memo["mark"] = mark
        return
    inp = mark_inputs(now, mark, memo, log)
    if inp is None:
        return
    memo["mark"] = mark
    signal = bn.entry_signal(inp)
    log.info("%s mark %s alpha %.1f spot %.2f range %s-%s -> %s | conn=%s", NAME, f"{mark:%H:%M}", inp["alpha"][-1],
             inp["spot"][-1], inp["range_lo"], inp["range_hi"], signal["side"] if signal else "no entry", conn_id)
    if signal is None:
        return
    rec = dict(day=now.date().isoformat(), dry_run=bool(dry_run), mark=mark.isoformat(timespec="minutes"),
               side=signal["side"], spot=signal["spot"], alpha=round(signal["alpha"], 2), strike=signal["strike"],
               symbol=signal["symbol"], ask=signal["ask"])

    def miss(why):
        save_day(user_id, conn_id, dict(rec, missed=why))
        log.warning("%s %s signal at %s not traded: %s | conn=%s", NAME, signal["side"], f"{mark:%H:%M}", why, conn_id)
        notify_telegram(f"⚠️ {NAME}: {signal['side']} signal at {mark:%H:%M} not traded - {why}")

    if not signal["symbol"] or not signal["ask"]:
        return miss(f"no quote for the {signal['strike']} strike")
    if svc.get_config_int(user_id, conn_id, "reconcile_blocked"):
        return miss("entries are blocked for reconciliation")
    if not runner.check_daily_loss(user_id, conn_id, dry_run=dry_run):
        return miss("daily loss cap reached")
    if not dry_run and int(adapter.get_position().qty or 0) != 0:
        return miss("the account already holds a Bank Nifty position this strategy did not open")

    slots.claim_entry_turn(user_id, conn_id, dry_run=dry_run)     # several strategies: priority before sizing
    configured = svc.get_lots(user_id, conn_id)
    lots = ex.freeze_capped_lots(configured, bn.LOT, bn.UNDERLYING)
    if not dry_run:
        try:
            funds = adapter.available_funds()
        except Exception as e:
            funds = None
            log.warning("%s funds read failed (%s); the broker decides | conn=%s", NAME, type(e).__name__, conn_id)
        if funds is not None:
            lots = min(lots, int(float(funds) // (signal["ask"] * bn.LOT * runner.AFFORDABILITY_BUFFER)))
            if lots < 1:
                return miss(f"free funds ₹{float(funds):,.0f} do not cover one lot "
                            f"(about ₹{signal['ask'] * bn.LOT:,.0f})")
    _buy(user_id, conn_id, adapter, dry_run, state, rec, signal, lots, miss)


def _buy(user_id, conn_id, adapter, dry_run, state, rec, signal, lots, miss) -> None:
    from live import live_runner as runner
    broker_symbol = adapter.broker_symbol(rec["symbol"]) if hasattr(adapter, "broker_symbol") else rec["symbol"]
    cap, sent, refused, tries, downs, attempt = signal["ask"] * (1 + runner.ENTRY_CHASE_CAP_PCT), {}, None, 0, 0, 0
    while tries < ENTRY_TRIES:
        rec.update(sent=True, qty=lots * bn.LOT, broker_symbol=broker_symbol, order_id=None)
        save_day(user_id, conn_id, rec)                          # before the order: see _settle_entry
        result = runner._route_order(adapter, user_id, conn_id, action="ENTER", side=rec["side"],
                                     symbol=rec["symbol"], qty=lots * bn.LOT, price=signal["ask"], dry_run=dry_run,
                                     entry_rule="bn_selective_cross", attempt=attempt,
                                     price_fn=None if dry_run else runner.entry_price_fn(rec["symbol"], cap, sent))
        attempt += 1
        rec["order_id"] = result.broker_order_id
        status = str(result.status or "").upper()
        if dry_run:
            filled = lots * bn.LOT if runner._freshly_applied(result, dry_run=True) else 0
        else:
            filled = ex.filled_qty(result) or 0
            if not filled and runner._freshly_applied(result, dry_run=False):
                filled = lots * bn.LOT
        if not dry_run and result.broker_order_id and not ex._is_final_status(status):
            save_day(user_id, conn_id, rec)                      # still working at the broker: settled next cycle
            return
        if filled and (dry_run or result.avg_fill_price):
            _book_entry(user_id, conn_id, state, rec, filled,
                        result.avg_fill_price or signal["ask"], dry_run)
            return
        if filled:                                               # filled, price not reported yet
            save_day(user_id, conn_id, rec)
            return
        smaller = None if dry_run else ex.stepped_down_lots(lots, result)
        if smaller and downs < ex.LOT_STEP_DOWN_MAX:
            lots, downs = smaller, downs + 1
            continue
        refused = ex.rejection_reason(result) or (result.raw or {}).get("message") or status
        if status not in ("CANCELLED", "CANCELED"):              # only an unfilled IOC is worth another try
            break
        tries += 1
    miss(f"the order did not fill after {attempt} tries ({str(refused)[:150]}; last ask {sent.get('ask')})"
         if attempt > 1 else f"the order was not filled ({str(refused)[:150]})")


def _book_entry(user_id, conn_id, state, rec, filled, price, dry_run) -> None:
    from live import live_runner as runner
    rec.update(filled=True, qty=int(filled))
    state.update(position="OPEN", side=rec["side"], symbol=rec.get("broker_symbol") or rec["symbol"],
                 entry_spot=rec["spot"], entry_price=float(price), entry_time=runner._now_iso(), qty=int(filled),
                 virtual=int(dry_run), entry_rule="bn_selective_cross")
    svc.save_trade_state(user_id, conn_id, state)
    save_day(user_id, conn_id, rec)
    level, _ = bn.level_for(rec["spot"], rec["spot"], 1 if rec["side"] == "CALL" else -1)
    notify_telegram(f"🟢 {NAME}: ENTER {rec['side']} {rec['symbol']} {int(filled)} @ {float(price):.2f} | Bank Nifty "
                    f"{rec['spot']:.0f}, alpha {rec['alpha']}, stop {level:.0f}" + (" [DRY-RUN]" if dry_run else ""))


def _settle_entry(user_id, conn_id, adapter, rec, state) -> bool:
    """An entry order was sent but its fill was not booked (still working, or the runner stopped in between).
    True when it is settled; until then nothing else is sent."""
    from live import live_runner as runner
    status, filled, avg = "", 0, None
    order_id = rec.get("order_id") or _ledger_order_id(user_id, conn_id, rec)
    if order_id:
        status, filled, avg = ex._order_fields(adapter.get_order_status(order_id) or {})
        if not ex._is_final_status(status):
            return False
    pos = adapter.get_position()
    held = int(pos.qty or 0) if str(pos.symbol or "").upper() == str(rec.get("broker_symbol") or "").upper() else 0
    if not filled and held:
        filled = min(held, int(rec["qty"]))                      # bought, but the runner died before the reply
        notify_telegram(f"⚠️ {NAME}: adopted {held} {pos.symbol} found at the broker after a restart; entry price "
                        f"taken from the quote ({rec['ask']}).")
    if filled:
        _book_entry(user_id, conn_id, state, rec, filled, avg or rec["ask"], False)
        return True
    runner.log.warning("%s entry order %s ended %s unfilled | conn=%s", NAME, order_id, status or "unsent", conn_id)
    save_day(user_id, conn_id, dict(rec, missed=f"order ended {status or 'unsent'} unfilled"))
    return True


def _ledger_order_id(user_id, conn_id, rec):
    conn = svc.get_live_conn()
    try:
        row = conn.execute(
            "SELECT broker_order_id FROM live_orders WHERE user_id=? AND conn_id=? AND trade_date=? AND action='ENTER' "
            "AND strategy_version=? AND dry_run=0 AND broker_order_id IS NOT NULL AND broker_order_id<>'' "
            "ORDER BY created_at DESC LIMIT 1", (user_id, conn_id, rec["day"], bn.KEY)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


# ── open position ─────────────────────────────────────────────────────────────────────────────────────────────
def _manage(user_id, conn_id, adapter, now, dry_run, state, rec, memo) -> None:
    from live import live_runner as runner
    log = runner.log
    held, symbol = int(state.get("qty") or 0), state["symbol"]

    def book(quantity, price, reason):
        runner._record_exit_result(user_id, conn_id, state, exit_price=price, qty=quantity, reason=reason,
                                   dry_run=dry_run)
        left = held - quantity
        if left > 0:
            state["qty"] = left
            svc.save_trade_state(user_id, conn_id, state)
        else:
            svc.reset_trade_state(user_id, conn_id)
        return left

    if not dry_run:
        working = ex.resolve_working_exit(adapter, user_id=user_id, conn_id=conn_id, symbol=symbol,
                                          since=state["entry_time"])
        if working:
            if working["state"] == "working":
                return
            if working["filled_qty"]:
                if working["avg"]:
                    book(min(held, int(working["filled_qty"])), float(working["avg"]), rec.get("exit") or "exit")
                return                                           # the rest, if any, goes next cycle
        pos = adapter.get_position()
        if str(pos.symbol or "").upper() != str(symbol).upper() or int(pos.qty or 0) < held:
            if not memo.get("position_alert"):
                memo["position_alert"] = True
                log.warning("%s position differs: holding %s/%s, broker %s/%s | conn=%s", NAME, symbol, held,
                            pos.symbol, pos.qty, conn_id)
                notify_telegram(f"⚠️ {NAME}: the broker shows {pos.symbol} {pos.qty}, the bot holds {symbol} {held}. "
                                "No order will be sent until they agree.")
            return
        memo.pop("position_alert", None)

    reason = _exit_reason(user_id, conn_id, now, dry_run, state, rec, memo)
    if not reason:
        return
    if rec and rec.get("exit") != reason:
        rec["exit"] = reason                                     # kept: a bounce must not cancel a decided exit
        save_day(user_id, conn_id, rec)
    price = runner._fast_ltp(adapter, rec.get("symbol") or bn.kite_from_broker(symbol))
    result = runner._route_order(adapter, user_id, conn_id, action="EXIT", side=state["side"], symbol=symbol,
                                 qty=held, price=price, dry_run=dry_run, entry_rule=reason,
                                 attempt=ex.exit_attempts(user_id, conn_id, symbol, state["entry_time"]))
    if dry_run:
        if runner._freshly_applied(result, dry_run=True):
            book(held, result.avg_fill_price or price, reason)
        return
    filled = ex.filled_qty(result) or 0
    if not filled and runner._freshly_applied(result, dry_run=False):
        filled = held
    if filled and result.avg_fill_price and ex._is_final_status(result.status):
        book(min(held, filled), float(result.avg_fill_price), reason)
    # otherwise the order is still working: resolve_working_exit takes it up next cycle


def _exit_reason(user_id, conn_id, now, dry_run, state, rec, memo):
    from live import live_runner as runner
    log = runner.log
    if now.time() >= bn.EXIT_AT:
        return "EOD"
    if slots.manual_exit_requested(user_id, conn_id, state):
        return "manual_exit"
    if rec.get("exit"):
        return rec["exit"]
    side = state["side"]
    entry_spot = float(rec.get("spot") or state.get("entry_spot") or 0)
    if entry_spot <= 0:
        log.error("%s entry spot unknown: only the 15:25 close and a manual exit work | conn=%s", NAME, conn_id)
        return None
    entry_mark = datetime.fromisoformat(rec["mark"]) if rec.get("mark") else \
        bn.mark_at(runner._to_ist_minute_naive(state["entry_time"]))
    mark = bn.mark_at(now)
    if memo.get("reviewed") != mark:
        # A restart (no level yet) must not wait for the current mark's snapshot: review the last one that is in.
        for m in ([mark] if memo.get("level") else [mark, mark - 5 * bn.MINUTE]):
            inp = mark_inputs(now, m, memo, log) if m > entry_mark else None
            if inp is None:
                continue
            seen = bn.review(inp, entry_mark, side, entry_spot)
            log.info("%s holding %s at %s: alpha %.1f spot %.2f -> %s | conn=%s", NAME, side, f"{m:%H:%M}",
                     inp["alpha"][-1], inp["spot"][-1],
                     seen["exit"] or f"{seen['level_reason']} {seen['level']:.0f}", conn_id)
            memo.update(reviewed=m, level=None if seen["exit"] else (seen["level"], seen["level_reason"]))
            if seen["exit"]:
                return seen["exit"]
            break
    level, why = memo.get("level") or bn.level_for(entry_spot, entry_spot, 1 if side == "CALL" else -1)
    return why if bn.touched(index_price(), level, side) else None
