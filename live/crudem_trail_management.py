"""Live trailing management: completed-candle peak and confirmed broker ratchets."""
from __future__ import annotations

import math
from datetime import datetime

import pandas as pd

from live import crudem_contract as contract, crudem_runner as cr
from live import live_executor as ex, live_service as svc
from live.brokers.crudem_angel import STOP_LIMIT_PTS, StopModificationMismatch
from live.engine import crudem_trailing_engine as strategy


CONFIRM_GRACE_S = 15


def active(position):
    return (position.get("strategy_version") == contract.TRAILING_VERSION
            and position.get("rule") in strategy.MEMBER_IDS)


def advance(p, series, now, settle_s):
    """Consume completed candles entirely after the actual broker fill."""
    if now.second < settle_s or now.date().isoformat() != p["trade_date"]:
        return
    cutoff = pd.Timestamp(now).floor("min")
    if p.get("trail_minute") == cutoff.isoformat():
        return
    series.refresh(now)
    frame = series.frames.get(p["symbol"])
    if frame is None or frame.empty or frame["ts"].iloc[-1] < cutoff - pd.Timedelta(minutes=1):
        return
    first = pd.Timestamp(p["entry_time"]).tz_localize(None).ceil("min")
    closed = frame[(frame["ts"] >= first) & (frame["ts"] < cutoff)]
    p["trail_minute"] = cutoff.isoformat()
    if closed.empty:
        return
    extreme = float(closed["high"].max() if p["side"] > 0 else closed["low"].min())
    if not math.isfinite(extreme):
        return
    prior = p.get("trail_peak", p["entry"])
    peak = max(prior, extreme) if p["side"] > 0 else min(prior, extreme)
    p["trail_peak"] = peak
    old = p.get("desired_stop", p["stop"])
    raw = strategy.ratchet_stop(p["side"], peak, p["entry"], p["stop_dist"], old)
    proposed, _ = cr.tick_levels(p["side"], raw, p["target"])
    p["desired_stop"] = proposed
    if p["dry"]:
        p["stop"] = proposed


def crossed(p, price):
    return (active(p) and not p["dry"] and price is not None
            and p["side"] * (p.get("desired_stop", p["stop"]) - p["stop"]) > 0
            and p["side"] * (price - p["desired_stop"]) <= 0)


def _price(value):
    try:
        value = float(value)
        return value if math.isfinite(value) and value > 0 else None
    except (ValueError, TypeError):
        return None


def _matches(p, trigger):
    stop = p["stop_order"]
    return (stop.get("observed_trigger") == trigger
            and stop.get("observed_limit") == trigger - p["side"] * STOP_LIMIT_PTS)


def observe_stop(conn, p, order, status):
    """Resolve an owned modification only against the actual broker order book."""
    if not active(p):
        return
    stop = p["stop_order"]
    stop["observed_trigger"] = _price(order.get("triggerprice", order.get("trigger_price")))
    stop["observed_limit"] = _price(order.get("price", order.get("limit_price")))
    intent = stop.get("modify")
    if not intent or intent.get("unknown_order_id"):
        return
    matched = _matches(p, intent["trigger"])
    terminal = status in ex._FILLED_STATUSES | ex._DEAD_STATUSES
    if matched or terminal:
        # Exact new terms, or terminal state of this same order ID, prove the
        # outstanding modification cannot create another order. Clear only its
        # own unresolved transport reservation; unrelated requests remain held.
        conn.execute("UPDATE live_order_requests SET outcome=? WHERE user_id=? AND conn_id=? AND operation='modify' "
                     "AND intent_key=? AND outcome IN ('reserved','uncertain')",
                     ("acknowledged" if matched else "reconciled", intent["user"], intent["cid"], intent["key"]))
        if matched:
            p["stop"] = intent["trigger"]
            svc.update_order_ledger(stop["key"], limit_price=p["stop"], conn=conn)
        stop.pop("modify", None)


def settle_modify(conn, user, cid, s, adapter, now, *, read_stop, save, block, request_outcome):
    """Refresh a committed modification; never resend an ambiguous submission."""
    p = s["position"]
    stop = p.get("stop_order") or {}
    intent = stop.get("modify")
    if not intent:
        return True
    if intent.get("unknown_order_id"):
        return False
    read_stop(conn, adapter, p)
    if not stop.get("modify"):
        save(conn, user, cid, s)
        conn.commit()
        return True
    outcome = request_outcome(conn, cid, intent["key"])
    if outcome in (None, "rejected") and _matches(p, p["stop"]):
        # No reserved submission, or explicit rejection, with the previous
        # protection verified. Keep the software threshold and old resting stop.
        stop["rejected_trigger"] = intent["trigger"]
        stop.pop("modify", None)
        save(conn, user, cid, s)
        conn.commit()
        return True
    elapsed = (now - datetime.fromisoformat(intent["created"])).total_seconds()
    if elapsed >= CONFIRM_GRACE_S:
        block(conn, user, cid, s, "CRUDEOILM trailing-stop modification is unconfirmed; check the owned stop at Angel.")
    else:
        save(conn, user, cid, s)
        conn.commit()
    return False


def maybe_modify(conn, user, cid, s, adapter, now, *, read_stop, save, block, request_outcome, alert):
    p = s["position"]
    stop = p.get("stop_order") or {}
    desired = p.get("desired_stop", p["stop"])
    if (p["side"] * (desired - p["stop"]) <= 0 or stop.get("modify")
            or stop.get("rejected_trigger") == desired):
        return
    status, _, _ = read_stop(conn, adapter, p)
    if status in ex._DEAD_STATUSES:
        p["stop_failed"] = "broker killed it"
        alert(f"CRUDEOILM resting stop on {p['symbol']} is dead; closing the position")
        return
    if status.strip() != "TRIGGER PENDING":
        return
    if not _matches(p, p["stop"]):
        if not stop.get("unverified_alerted"):
            stop["unverified_alerted"] = True
            alert("CRUDEOILM cannot verify resting stop terms before trailing; the existing stop remains in place.")
        return
    stop.pop("unverified_alerted", None)
    stop["modify_seq"] = int(stop.get("modify_seq", 0)) + 1
    key = f"{stop['key']}|trail{stop['modify_seq']}"
    stop["modify"] = dict(key=key, trigger=desired, created=now.isoformat(), user=user, cid=cid)
    save(conn, user, cid, s)
    conn.commit()  # the order transport reserves its intent on a separate connection
    try:
        adapter.modify_stop(order_id=stop["id"], side="LONG" if p["side"] > 0 else "SHORT",
                            symbol=p["symbol"], qty=p["qty"], trigger=desired, idempotency_key=key)
    except StopModificationMismatch:
        stop["modify"]["unknown_order_id"] = True
        block(conn, user, cid, s, "Angel returned a different order ID for a CRUDEOILM stop modification; reconcile at the broker.")
        return
    except Exception as exc:
        alert(f"CRUDEOILM stop modification needs verification ({type(exc).__name__}); keeping the existing protection until confirmed.")
    settle_modify(conn, user, cid, s, adapter, now, read_stop=read_stop, save=save, block=block,
                  request_outcome=request_outcome)
