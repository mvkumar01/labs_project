"""A position closed outside the bot, usually by hand in the broker's app (Vipin, 2026-12-25).

23 and 24 Dec 2026: Vipin sold the Nifty Omega lots and the crude lot in the Angel app. Nothing took those positions
off the bot's books, so Omega did nothing on every later day and crude stayed blocked.

check() decides from the broker's position book AND order book, read together, and only after several reads agree:
  closed   the missing quantity is explained. Either orders in today's order book that this account's strategies did
           not send account for exactly that quantity (their average price is the exit price), or the position is from
           an earlier day and the contract is flat with nothing working (the price is then unknown).
  busy     an order on the contract is still working: wait.
  differs  anything else, including a position entered today that is gone with no order to explain it. Never booked;
           a person is told once.
A failed read counts as nothing: it starts the count again and is never "flat".

settle() applies it to the option strategies (one live_trade_state row); the crude runner keeps its own book and calls
check() itself. After a close by hand the strategy takes no new entry that day unless "Trade again today" is pressed on
the status page (the executor's hand_close_clear gate). Nothing here sends, changes or cancels an order.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import time
import uuid

from live import live_service as svc
from live import strategy_slots as slots
from live.notify import notify_telegram

log = logging.getLogger("live.hand_close")
IST = timezone(timedelta(hours=5, minutes=30))
REASON = "closed_by_hand"
PAUSE_KEY = "hand_close_pause"          # the IST date on which this strategy takes no new entry
UNPRICED_KEY = "hand_close_unpriced"    # JSON list: closed positions whose exit price a person has to give
NOTE_KEY = "hand_close_note"            # what the status page says while a position is not explained
READS, READ_GAP_S = 3, 3.0              # reads that must agree, and the least time between two of them
BLIND_SPAN_S = 30.0                     # ... and the least time they span when no order explains the close
SLOW_GAP_S = 15.0                       # once a difference has stayed unexplained, look this often
STALE_READ_S = 150.0                    # reads further apart than this do not count together
WATCH_EVERY_S = 30.0
TERMINAL = {"complete", "completed", "filled", "cancelled", "canceled", "rejected"}
_watch: dict = {}
_due: dict = {}
_said: dict = {}


@dataclass(frozen=True)
class Finding:
    kind: str                           # match | closed | busy | differs
    qty: int = 0                        # closed: the quantity that is gone
    left: int = 0                       # closed: the quantity the broker still holds for this strategy
    price: float | None = None          # closed: the average exit price, None when no order shows it
    when: str | None = None             # closed: the last outside fill, ISO with offset
    orders: tuple = ()
    booked: int = 0                     # closed: outside quantity other records had already booked
    detail: str = ""


def reset_memory() -> None:
    for d in (_watch, _due, _said):
        d.clear()


def aware(value) -> datetime | None:
    """An ISO time as an aware datetime; one without an offset is IST."""
    try:
        d = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d.replace(tzinfo=IST) if d.tzinfo is None else d


def ist_day(value) -> str | None:
    d = aware(value)
    return d.astimezone(IST).date().isoformat() if d else None


def due(conn_id: str, every_s: float, name: str = "watch", clock=time.monotonic) -> bool:
    """True at most once per every_s for this strategy and purpose."""
    t, key = clock(), (conn_id, name)
    if key in _due and t - _due[key] < every_s:
        return False
    _due[key] = t
    return True


def say_once(conn_id: str, text: str) -> None:
    """Log and send a message once per strategy until it changes."""
    if _said.get(conn_id) != text:
        _said[conn_id] = text
        log.warning("%s | conn=%s", text, conn_id)
        notify_telegram(f"⚠️ {text}")


# ── what the broker shows ─────────────────────────────────────────────────────────────────────────────────────
def _order_time(row) -> datetime | None:
    for key in ("exchorderupdatetime", "updatetime", "filltime", "exchtime"):
        try:
            return datetime.strptime(str(row.get(key) or "").strip(), "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def _own_orders(user_id, conn_id, conn) -> set:
    return {str(r[0]) for r in conn.execute(
        "SELECT broker_order_id FROM live_orders WHERE user_id=? AND broker_order_id IS NOT NULL AND "
        + slots.family_sql(), (user_id, *slots.family_args(conn_id)))}


def _already_booked(user_id, conn_id, symbol, since: datetime, conn) -> int:
    """What this account's strategies have already booked as closed by hand on this contract after `since`."""
    return sum(int(r[0] or 0) for r in conn.execute(
        "SELECT qty, exit_time FROM live_trades WHERE user_id=? AND symbol=? AND dry_run=0 AND reason LIKE ? AND "
        + slots.family_sql(), (user_id, symbol, REASON + "%", *slots.family_args(conn_id)))
        if (aware(r[1]) or since) > since)


def explain(positions, orders, *, contract, side, held, entry_time, today, others=0, own=frozenset(), booked=0,
            own_stop=None) -> Finding:
    """One read of the two books against the bot's record. `side` is +1 long, -1 short; quantities are positive."""
    since = aware(entry_time)
    if since is None:
        return Finding("differs", detail="the record has no entry time")
    rows = [r for r in positions if str(r.get("tradingsymbol") or "").upper() == contract.upper()]
    net = side * sum(int(float(r.get("netqty") or 0)) for r in rows)
    mine = net - others if net else 0
    if mine == held:
        return Finding("match")
    shown = f"the broker shows {side * net} {contract}, the bot holds {side * held}"
    if others:
        shown += f" and other strategies {side * others}"
    if mine < 0 or mine > held:
        return Finding("differs", detail=shown)
    on_contract = [r for r in orders if str(r.get("tradingsymbol") or "").upper() == contract.upper()]
    outside, value, closing, last, ids = 0, 0.0, 0, None, []
    for r in on_contract:
        oid = str(r.get("orderid") or "")
        if str(r.get("orderstatus") or r.get("status") or "").strip().lower() not in TERMINAL:
            if own_stop is None or oid != str(own_stop):
                return Finding("busy", detail=f"order {oid} on {contract} is still working")
            continue
        qty, at = int(float(r.get("filledshares") or 0)), _order_time(r)
        if oid in own or qty <= 0 or at is None or at <= since:
            continue
        ids.append(oid)
        last = max(last or at, at)
        if (str(r.get("transactiontype") or "").upper() == "SELL") == (side > 0):
            outside += qty
            closing += qty
            value += qty * float(r.get("averageprice") or 0)
        else:
            outside -= qty
    missing = held - mine
    # With the whole contract flat, the outside orders also closed what other strategies still show on it.
    need = missing + (others if not net else 0)
    today_entry = ist_day(since) >= today
    if outside - booked == need and closing and value > 0 and (rows or not today_entry):
        return Finding("closed", missing, mine, round(value / closing, 2), last.isoformat(), tuple(sorted(ids)), booked)
    if not today_entry and not net and not ids:
        return Finding("closed", missing, 0)
    return Finding("differs", detail=shown + (f"; orders outside the bot add up to {outside - booked}" if ids else
                                              "; no order explains it"))


def check(user_id, conn_id, adapter, *, symbol, side, held, entry_time, now, contract=None, own_stop=None,
          conn=None, clock=time.monotonic) -> Finding | None:
    """The finding once enough reads agree on it; None while there is nothing to say yet."""
    key, w, t = (symbol, side, held, str(entry_time)), _watch.setdefault(conn_id, {}), clock()
    if w.get("key") != key:
        w.clear()
        w["key"] = key
    settled = w.get("finding") is not None and w["reads"] >= READS and w["finding"].kind != "closed"
    if "at" in w and t - w["at"] < (SLOW_GAP_S if settled else READ_GAP_S):
        return None
    if "at" in w and t - w["at"] > STALE_READ_S:
        w.pop("finding", None)
    w["at"] = t
    try:
        positions, orders = adapter.account_snapshot()
    except Exception as e:
        w.pop("finding", None)
        log.warning("broker books unreadable (%s): not a flat position | conn=%s", type(e).__name__, conn_id)
        return None
    with contextlib.closing(svc.get_live_conn()) if conn is None else contextlib.nullcontext(conn) as c:
        since = aware(entry_time) or aware(now)
        found = explain(positions, orders, contract=contract or symbol, side=side, held=held, entry_time=entry_time,
                        today=ist_day(now), others=slots.open_holdings(user_id, conn_id, exclude=conn_id, conn=c).get(symbol, 0),
                        own=_own_orders(user_id, conn_id, c), own_stop=own_stop,
                        booked=_already_booked(user_id, conn_id, symbol, since, c))
    if found != w.get("finding"):
        w.update(finding=found, reads=0, since=t)
    w["reads"] += 1
    if w["reads"] < READS or (found.kind == "closed" and found.price is None and t - w["since"] < BLIND_SPAN_S):
        return None
    return found


# ── the bot's books ───────────────────────────────────────────────────────────────────────────────────────────
def unpriced(user_id, conn_id, conn=None) -> list:
    try:
        rows = json.loads(svc.get_config(user_id, conn_id, UNPRICED_KEY, conn) or "[]")
    except (TypeError, ValueError):
        rows = []
    return rows if isinstance(rows, list) else []


def note_closed(c, user_id, conn_id, found: Finding, record: dict, now) -> None:
    """Everything a close by hand leaves behind besides the trade row, in the caller's transaction: the pause, the
    request for a missing price, the cleared note and an audit copy of the record as it was."""
    from live.control_plane import audit
    if found.price is None:
        item = dict(id=uuid.uuid4().hex[:12], qty=found.qty, **{k: record.get(k) for k in (
            "symbol", "side", "entry_price", "entry_time", "strategy", "rule", "seen_at")})
        svc.set_config(user_id, conn_id, UNPRICED_KEY, json.dumps(unpriced(user_id, conn_id, c) + [item]), c)
    else:                                   # it was closed today
        svc.set_config(user_id, conn_id, PAUSE_KEY, ist_day(now), c)
    svc.set_config(user_id, conn_id, NOTE_KEY, "", c)
    audit(c, "live_runner", "closed_by_hand", conn_id,
          dict(record=record, qty=found.qty, left=found.left, price=found.price, when=found.when, orders=found.orders))


def told(found: Finding, name: str, symbol: str) -> str:
    if found.price is None:
        return (f"{name}: {symbol} x {found.qty} was closed outside the bot on an earlier day. The bot's record is cleared; "
                "enter the exit price on the live page to add the result.")
    rest = f" The bot still manages the other {found.left}." if found.left else ""
    return (f"{name}: {symbol} x {found.qty} was closed by hand at {found.price:.2f}.{rest} No new entry today unless you "
            "press Trade again today on the live page.")


def settle(user_id, conn_id, adapter, state, now) -> str | None:
    """Option strategies: bring this strategy's OPEN record in line with a close by hand. Returns the finding's kind
    once it is certain ("closed" = the record was changed), else None."""
    from live import control_plane as cp
    from live.configuration_reconcile import TransactionConnection
    symbol, held = str(state.get("symbol") or ""), abs(int(state.get("qty") or 0))
    if not hasattr(adapter, "account_snapshot"):            # no order book to explain it with: a person has to look
        name = svc.get_config(user_id, conn_id, "strategy_version")
        say_once(conn_id, f"{name}: the broker's position differs from the bot's {symbol} x {held}. No order will be sent "
                          "until they agree.")
        return None
    if not symbol or not held:
        return None
    found = check(user_id, conn_id, adapter, symbol=symbol, side=1, held=held, entry_time=state.get("entry_time"), now=now)
    if found is None:
        return None
    if found.kind != "closed":
        report(user_id, conn_id, found, state, now)
        return found.kind
    strategy = svc.get_config(user_id, conn_id, "strategy_version")
    with cp.transaction() as raw:
        c = TransactionConnection(raw)
        current = svc.get_trade_state(user_id, conn_id, c)
        if any(current.get(k) != state.get(k) for k in ("position", "symbol", "entry_time", "qty")):
            return None                                     # another process changed it: look again
        if found.price is not None and _already_booked(user_id, conn_id, symbol, aware(state["entry_time"]), c) != found.booked:
            return None                                     # another strategy on this contract booked it first
        entry = float(current.get("entry_price") or 0)
        if found.price is not None and entry > 0:
            book_option(user_id, conn_id, current, found.qty, found.price, found.when, strategy, c)
        note_closed(c, user_id, conn_id, found, dict(current, strategy=strategy), now)
        if found.left:
            svc.save_trade_state(user_id, conn_id, dict(current, qty=found.left), c)
        else:
            svc.reset_trade_state(user_id, conn_id, c)
    _watch.pop(conn_id, None)
    say_once(conn_id, told(found, strategy, symbol))
    return "closed"


def book_option(user_id, conn_id, record, qty, price, when, strategy, conn) -> None:
    net = float(svc.calc_net_option_pnl(float(record["entry_price"]), price, qty)["net_pnl"])
    svc.record_trade(user_id, conn_id, side=record["side"], symbol=record["symbol"], entry_price=float(record["entry_price"]),
                     exit_price=price, qty=qty, pnl=net, entry_time=record["entry_time"], exit_time=when, reason=REASON,
                     dry_run=0, strategy=strategy, conn=conn)
    svc.add_day_pnl(user_id, conn_id, net, trade_date=ist_day(when), conn=conn)


def report(user_id, conn_id, found: Finding, state, now) -> None:
    """Put an unexplained difference, or a position left from an earlier day, in front of a person."""
    old = is_stale(state, now)
    if found.kind == "match" and not old:
        svc.set_config_if_changed(user_id, conn_id, NOTE_KEY, "")
        return
    name = svc.get_config(user_id, conn_id, "strategy_version")
    text = (f"{state.get('symbol')} from {ist_day(state.get('entry_time'))} is still open at the broker. Close it by "
            "hand; the strategy waits until it is gone." if found.kind == "match" else
            f"{found.detail}. No order is sent until this is clear.")
    svc.set_config_if_changed(user_id, conn_id, NOTE_KEY, text)
    say_once(conn_id, f"{name}: {text}")


def is_stale(state, now) -> bool:
    """A record left OPEN from before today (or with no entry time to tell)."""
    return (state.get("position") or "").upper() == "OPEN" and (ist_day(state.get("entry_time")) or "") < ist_day(now)


def settle_stale(user_id, conn_id, adapter, state, now, dry_run) -> None:
    """An OPEN record from an earlier day. A dry one is only dropped; a real one goes through settle()."""
    if dry_run:
        log.warning("dry-run record from %s dropped | conn=%s %s", ist_day(state.get("entry_time")), conn_id, state.get("symbol"))
        svc.reset_trade_state(user_id, conn_id)
        return
    if due(conn_id, 300, "stale_log"):
        log.warning("OPEN record from %s (%s x %s): checking it against the broker, no trading until it is settled | conn=%s",
                    ist_day(state.get("entry_time")), state.get("symbol"), state.get("qty"), conn_id)
    if hasattr(adapter, "account_snapshot"):
        settle(user_id, conn_id, adapter, state, now)
    elif not int(adapter.get_position().qty or 0):          # a broker without the two-book read: flat is all it can say
        svc.reset_trade_state(user_id, conn_id)


def differs(conn_id, adapter, state) -> bool:
    """One cheap position read against the record; an unreadable position is not a difference."""
    try:
        pos = adapter.get_position()
    except Exception as e:
        log.warning("position read failed: %s | conn=%s", type(e).__name__, conn_id)
        return False
    return pos.symbol != state.get("symbol") or int(pos.qty or 0) != int(state.get("qty") or 0)


def settle_if_differs(user_id, conn_id, adapter, state, now) -> None:
    if is_stale(state, now) or differs(conn_id, adapter, state):
        settle(user_id, conn_id, adapter, state, now)


def watch(user_id, conn_id, adapter, state, now) -> bool:
    """For a runner that does not read the position every cycle: compare every WATCH_EVERY_S, and follow a difference
    closely. True when the record was changed; the caller starts again from the new one."""
    if not hasattr(adapter, "account_snapshot"):
        return False
    w = _due.get((conn_id, "differs"))
    if not w:
        if not due(conn_id, WATCH_EVERY_S) or not differs(conn_id, adapter, state):
            return False
        _due[(conn_id, "differs")] = True
    kind = settle(user_id, conn_id, adapter, state, now)
    if kind is not None:
        _due.pop((conn_id, "differs"), None)
    return kind == "closed"


def look_now(conn_id) -> None:
    """The broker refused an exit because it does not hold that quantity: do not wait for the next watch()."""
    _due[(conn_id, "differs")] = True


# ── the pause and the status page ─────────────────────────────────────────────────────────────────────────────
def paused(user_id, conn_id, conn=None, today=None) -> bool:
    return svc.get_config(user_id, conn_id, PAUSE_KEY, conn) == (today or svc.today_ist_iso())


def resume(user_id, conn_id) -> None:
    svc.set_config(user_id, conn_id, PAUSE_KEY, "")


def status(user_id, conn_id, state, now=None) -> dict:
    """What the live page shows for one strategy. Reads the bot's own books only, so it works with the runner down."""
    now = now or datetime.now(IST)
    real = not int(state.get("virtual") or 0)
    note = svc.get_config(user_id, conn_id, NOTE_KEY) or ""
    if real and is_stale(state, now) and not note:
        note = (f"The bot's record still shows {state.get('symbol')} x {state.get('qty')} from "
                f"{ist_day(state.get('entry_time'))}. No new trades until it is checked against the broker.")
    return dict(note=note, paused=paused(user_id, conn_id, today=ist_day(now)), unpriced=unpriced(user_id, conn_id))


def give_price(user_id, conn_id, item_id, price, when) -> dict:
    """Book a position that was closed on an earlier day at the price a person read from the broker's records."""
    from live import control_plane as cp
    from live.configuration_reconcile import TransactionConnection
    try:
        price, at = float(price), aware(when)
    except (TypeError, ValueError):
        raise slots.SlotError("Enter the exit price as a number")
    if not math.isfinite(price) or price <= 0:
        raise slots.SlotError("Enter the exit price as a number above 0")
    with cp.transaction() as raw:
        c = TransactionConnection(raw)
        rows = unpriced(user_id, conn_id, c)
        item = next((r for r in rows if r.get("id") == item_id), None)
        if item is None:
            raise slots.SlotError("This position already has its exit price")
        entry_at = aware(item["entry_time"])
        if at is None or not entry_at < at <= datetime.now(IST):
            raise slots.SlotError("The exit time must be after the entry and not in the future")
        if not float(item.get("entry_price") or 0) > 0:
            raise slots.SlotError("The entry price of this position is not known")
        if item["side"] in ("LONG", "SHORT"):
            from live import crudem_live_runner as crude
            crude.record_hand_exit(c, user_id, conn_id, item, price, at)
        else:
            book_option(user_id, conn_id, item, int(item["qty"]), price, at.isoformat(), item["strategy"], c)
        svc.set_config(user_id, conn_id, UNPRICED_KEY, json.dumps([r for r in rows if r is not item]), c)
        cp.audit(c, user_id, "closed_by_hand_price", conn_id, dict(item, exit_price=price, exit_time=at.isoformat()))
    return item
