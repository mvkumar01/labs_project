"""Pure CRUDEOILM c8 trailing strategy frozen after research on 21 Dec 2026."""
from __future__ import annotations

import math
from datetime import date, datetime

import numpy as np
import pandas as pd

from live.engine import crudem_combo_engine as c8


MEMBER_IDS = frozenset((593002, 595026))
EMA_GATE_ATR = -0.5
INITIAL_ATR_MULTIPLE = 1.5
BE_R, TRAIL_AT_R, TRAIL_GAP_R = 1.5, 2.0, 0.75
_FIRED = {"taken", "position_held", "member_trade", "member_in_trade", "no_stop_distance"}


def levels(member, entry: float, atr_stop_dist=None, atr15=None) -> tuple[float, float, float]:
    """Initial risk and fixed target from the actual entry price."""
    base, stop, target = c8.levels(member, entry, atr_stop_dist)
    if member.cid not in MEMBER_IDS:
        return base, stop, target
    factor = float(np.clip(INITIAL_ATR_MULTIPLE * atr15 / base, 0.5, 1.5)) \
        if atr15 is not None and math.isfinite(atr15) and atr15 > 0 and base > 0 else 1.0
    dist = base * factor
    return dist, entry - member.side * dist, target


def ratchet_stop(side: int, peak: float, entry: float, dist: float, stop: float) -> float:
    """Monotonic stop after a completed candle, with a fixed initial R."""
    favorable_r = side * (peak - entry) / dist
    if favorable_r >= BE_R and side * (entry - stop) > 0:
        stop = entry
    if favorable_r >= TRAIL_AT_R:
        proposed = peak - side * TRAIL_GAP_R * dist
        if side * (proposed - stop) > 0:
            stop = proposed
    return stop


def simulate(g: dict, i: int, side: int, stop_dist: float, target_r: float) -> dict | None:
    """c8 fills with the ratchet effective on the minute after its activation."""
    if not (stop_dist > 0 and math.isfinite(stop_dist)):
        return None
    j0 = i + 1
    entry = float(g["open"][j0])
    day = g["day_id"][j0]
    stop, target = entry - side * stop_dist, entry + side * target_r * stop_dist
    peak, held, last = entry, 0, -1

    def state():
        return {"entry": entry, "stop": stop, "target": target, "stop_dist": stop_dist, "held": held}

    def close(j, price, reason):
        return {**state(), "status": "closed", "exit_idx": j, "exit": float(price), "reason": reason}

    for j in range(j0, g["n"]):
        if j >= g["n_known"] and day == g["live_day"]:
            return {**state(), "status": "open", "mark_idx": last}
        if g["day_id"][j] != day:
            break
        if not g["valid"][j]:
            continue
        held += 1
        last = j
        opening = g["open"][j]
        adverse, favorable = (g["low"][j], g["high"][j]) if side > 0 else (g["high"][j], g["low"][j])
        if side * (opening - stop) <= 0:
            return close(j, opening, "stop")
        if side * (opening - target) >= 0:
            return close(j, opening, "target")
        if side * (adverse - stop) <= 0:
            return close(j, stop, "stop")
        if side * (favorable - target) >= 0:
            return close(j, target, "target")
        if held >= c8.MAX_HOLD_BARS:
            return close(j, g["close"][j], "time")

        # Only completed bars update the stop, after testing the old levels.
        peak = favorable if side * (favorable - peak) > 0 else peak
        stop = ratchet_stop(side, peak, entry, stop_dist, stop)
    return close(last, g["close"][last], "eod") if last >= 0 else None


def replay(frame: pd.DataFrame, start: date | str, cutoff: datetime | None = None,
           end: date | str | None = None) -> dict:
    """Run the variant using the original member events, unmodified tapes and priority merge."""
    out = c8.replay(frame, start, cutoff, end=end)
    g = out["grid"]
    if g["n"] < 2:
        return out
    bars15, bars30 = c8.resample(g, 15), c8.resample(g, 30)
    atr15 = c8.broadcast(c8.indicator("atr", bars15, n=14)["atr"], bars15["map"])
    atr30 = c8.indicator("atr", bars30, n=14)["atr"]
    fast = c8.indicator("ema", bars30, n=20)["ma"]
    slow = c8.indicator("ema", bars30, n=50)["ma"]
    spread = c8.broadcast(c8._safe_div(fast - slow, atr30), bars30["map"])
    members, signals = out["members"], out["signals"]
    for cid in MEMBER_IDS:
        member = c8.MEMBER_BY_CID[cid]
        trades, busy_until = [], -1
        # The original tape includes every raw trigger, including those blocked
        # by its own position or the old merge. Reconsider each fire for the new
        # member's gate and independent position; cooldown stays on the raw tape.
        for row in (s for s in signals if s["cid"] == cid and s["outcome"] in _FIRED):
            x = row["signal_idx"]
            row.pop("blocked_by", None)
            if not (np.isfinite(spread[x]) and spread[x] >= EMA_GATE_ATR):
                row["outcome"] = "ema_gate"
                continue
            if busy_until is None or x < busy_until:
                row["outcome"] = "member_in_trade"
                continue
            entry = float(g["open"][x + 1])
            base_dist = entry * member.stop_value / 100.0
            stop_dist, _, _ = levels(member, entry, atr15=float(atr15[x]))
            # Preserve the original absolute target distance when initial risk changes.
            res = simulate(g, x, member.side, stop_dist, member.target_r * base_dist / stop_dist)
            if res is None:
                row["outcome"] = "no_stop_distance"
                continue
            closed = res["status"] == "closed"
            mark = res["exit"] if closed else float(g["close"][res["mark_idx"]])
            exit_idx = res["exit_idx"] if closed else None
            trades.append({"cid": cid, "side": member.side, "signal_idx": x, "entry_idx": x + 1,
                           "exit_idx": exit_idx, "signal_ts": pd.Timestamp(g["ts"][x]),
                           "entry_ts": pd.Timestamp(g["ts"][x + 1]),
                           "exit_ts": pd.Timestamp(g["ts"][exit_idx]) if closed else None,
                           "trade_date": g["days"][g["day_id"][x + 1]].isoformat(),
                           "entry_price": res["entry"], "exit_price": mark, "stop_price": res["stop"],
                           "target_price": res["target"], "stop_dist": stop_dist,
                           "status": res["status"], "reason": res.get("reason"), "bars_held": res["held"],
                           "points": member.side * (mark - res["entry"])})
            busy_until = exit_idx
            row["outcome"] = "member_trade"
        members[cid] = trades

    # Recompute the original member-priority merge against the two changed tapes.
    combo = list(members[c8.MEMBERS[0].cid])
    blocked = {}
    for member in c8.MEMBERS[1:]:
        combo, skipped = c8.first_in(combo, members[member.cid])
        blocked.update({(t["cid"], t["signal_idx"]): t["blocked_by"] for t in skipped})
    taken = {(t["cid"], t["signal_idx"]) for t in combo}
    for row in signals:
        if row["outcome"] in {"taken", "position_held", "member_trade"}:
            key = row["cid"], row["signal_idx"]
            row.pop("blocked_by", None)
            row["outcome"] = "taken" if key in taken else "position_held"
            if key not in taken:
                row["blocked_by"] = blocked.get(key)
    return {**out, "trades": combo, "atr15": atr15}


def pending_fires(frame: pd.DataFrame, cutoff: datetime) -> list[dict]:
    """Find variant member fires at a minute boundary, using only closed candles."""
    cutoff = pd.Timestamp(cutoff).floor("min")
    f = frame[frame["ts"] < cutoff].sort_values("ts", kind="stable")
    minute = cutoff.hour * 60 + cutoff.minute
    if (f.empty or f["ts"].iloc[-1] != cutoff - pd.Timedelta(minutes=1) or cutoff.weekday() >= 5
            or not (c8.SESSION_OPEN_MIN < minute <= c8.SESSION_CLOSE_MIN)):
        return []
    price = float(f["close"].iloc[-1])
    probe = pd.concat([f, pd.DataFrame([{"ts": cutoff, "open": price, "high": price,
                                        "low": price, "close": price, "volume": 0.0}])], ignore_index=True)
    # Earlier sessions warm indicators and cooldowns; all positions are flat at
    # their session close, so only today's member occupancy needs simulation.
    out = replay(probe, cutoff.date(), (cutoff + pd.Timedelta(minutes=1)).to_pydatetime())
    signal_ts = cutoff - pd.Timedelta(minutes=1)
    fires = []
    for member in c8.MEMBERS:
        for trade in out["members"][member.cid]:
            if trade["signal_ts"] == signal_ts:
                atr15 = out["atr15"][trade["signal_idx"]] if member.cid in MEMBER_IDS else None
                fires.append({"cid": member.cid, "side": member.side, "signal_ts": signal_ts,
                              "atr_stop_dist": trade["stop_dist"] if member.stop_kind == "atr" else None,
                              "atr15": float(atr15) if atr15 is not None and math.isfinite(atr15) else None})
    return fires
