"""Frozen MCX GOLD breakout rules and candle replay. No market or order I/O."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from itertools import product
from math import floor
from statistics import median

from labs.engine.charges import mcx_futures_round_trip_charges

BOOKS = ("champion", "refined", "refresh80")
LABELS = {"champion": "Gold breakout · Champion", "refined": "Gold breakout · Refined",
          "refresh80": "Gold breakout · Monthly refresh 80%"}
QTY = 100
OPEN, RANGE_END, LAST_ENTRY, FLAT = 540, 550, 780, 1395
VOLATILITY_THRESHOLD = 1600


@dataclass(frozen=True)
class Bar:
    minute: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 1


@dataclass(frozen=True)
class ExitPlan:
    target: int
    stop: int
    arm: int
    kind: str
    value: int


CHAMPION = {1: ExitPlan(500, 400, 150, "retain", 25), -1: ExitPlan(1500, 500, 150, "lock", 100)}
DECEMBER_REFRESH = {1: ExitPlan(2000, 400, 150, "retain", 25), -1: ExitPlan(2000, 500, 150, "lock", 100)}
DEFAULT_RATIO = {1: (.25, .20, .075, 25), -1: (.75, .25, .075, 2 / 3)}


def traded(bars):
    return [b for b in bars if OPEN <= b.minute < 1440 and b.volume > 0]


def eligible(bars):
    times = {b.minute for b in bars}
    opening = [b for b in bars if OPEN <= b.minute < 630]
    return (OPEN in times and 629 in times and len(opening) >= 88
            and sum(OPEN <= b.minute <= FLAT for b in bars) >= 830
            and any(FLAT <= b.minute <= 1405 and b.volume > 0 for b in bars)
            and any(b.minute < 545 and b.volume > 0 for b in opening))


def context(previous, history):
    prior = traded(previous)
    if not prior or prior[-1].minute < 1390:
        return None
    high, low, close = max(b.high for b in prior), min(b.low for b in prior), prior[-1].close
    pivot = (high + low + close) / 3
    bc = (high + low) / 2
    # Match the research CPR helper, which rounds the published levels to two decimals.
    levels = (round(bc, 2), round(2 * pivot - bc, 2))
    ranges = []
    for day in history[-12:]:
        real = traded(day)
        if len(real) >= 100:
            ranges.append(max(b.high for b in real) - min(b.low for b in real))
    if not ranges:
        return None
    return dict(previous_close=close, cpr_low=min(levels), cpr_high=max(levels),
                prior_range_pct=100 * (high - low) / close, med=median(ranges[-10:]))


def first_breakout(bars, ctx):
    """The first completed traded close outside the 10-minute opening range."""
    opening = [b for b in traded(bars) if b.minute < RANGE_END]
    if not opening:
        return None
    high, low = max(b.high for b in opening), min(b.low for b in opening)
    width = max(1, high - low)
    for bar in traded(bars):
        if not RANGE_END <= bar.minute < LAST_ENTRY:
            continue
        side = 1 if bar.close > high else -1 if bar.close < low else 0
        if not side:
            continue
        previous = [b for b in bars if OPEN <= b.minute < bar.minute][-20:]
        volume = [b.volume for b in previous if b.volume > 0]
        return dict(ctx, side=side, trigger_minute=bar.minute, close=bar.close, high=high, low=low,
                    gap=100 * side * (opening[0].open - ctx["previous_close"]) / ctx["previous_close"],
                    depth=side * (bar.close - (high if side == 1 else low)) / width,
                    vr=bar.volume / median(volume) if volume else 0,
                    pos=(bar.close - bar.low if side == 1 else bar.high - bar.close) / max(1, bar.high - bar.low))
    return None


def aligned(signal, price):
    return price > signal["cpr_high"] if signal["side"] == 1 else price < signal["cpr_low"]


def approved(signal):
    return signal["depth"] <= .5 and (signal["gap"] >= -.25 or (signal["pos"] >= .8 and signal["vr"] >= .5))


def official_signal(bars, ctx):
    """Return the frozen entry and its complete traded path, or a no-entry reason."""
    if ctx is None:
        return None, "prior_cpr_unavailable"
    signal = first_breakout(bars, ctx)
    if signal is None:
        return None, "no_breakout"
    path = [b for b in traded(bars) if b.minute > signal["trigger_minute"]]
    if not path or path[0].minute > LAST_ENTRY:
        return None, "entry_cutoff"
    if not aligned(signal, path[0].open):
        return None, "against_cpr"
    signal.update(entry_minute=path[0].minute, entry_open=path[0].open,
                  path=[[b.minute, b.open, b.high, b.low, b.close] for b in path])
    return signal, None


def net(side, entry, exit_price):
    buy, sell = (entry, exit_price) if side == 1 else (exit_price, entry)
    gross = (sell - buy) * QTY
    charge = mcx_futures_round_trip_charges(buy, sell, QTY)["raw_total"]
    return round(gross - charge, 2)


def protection(plan, peak, existing):
    if plan.kind == "none" or peak < plan.arm:
        return existing
    return max(existing, floor(peak * plan.value / 100) if plan.kind == "retain" else plan.value)


def replay(signal, plan, *, slip=1, refined=False):
    """Candle replay with the same ordering as the frozen stress engine."""
    side, path = signal["side"], signal["path"]
    entry = path[0][1] + side * slip
    entry_minute = path[0][0]
    target = entry + side * plan.target
    distance, peak, stall = -plan.stop, 0, False
    for minute, op, high, low, close in path:
        stop = entry + side * distance
        label = "stop" if distance == -plan.stop else "trail"
        if minute >= FLAT:
            raw, reason = op, "time"
        elif side * (op - stop) <= 0:
            raw, reason = op, "gap_" + label
        elif stall:
            raw, reason = op, "early_exit"
        elif side * (op - target) >= 0:
            raw, reason = target, "target"
        else:
            adverse, favourable = (low, high) if side == 1 else (high, low)
            if side * (adverse - stop) <= 0:
                raw, reason = stop, label
            elif side * (favourable - target) >= 0:
                raw, reason = target, "target"
            else:
                peak = max(peak, side * (favourable - entry))
                distance = protection(plan, peak, distance)
                stall = (refined and side == -1 and signal["prior_range_pct"] >= 2.25
                         and minute - entry_minute + 1 >= 20 and peak < 150 and side * (close - entry) <= -50)
                continue
        exit_price = raw - side * slip
        return dict(side=side, entry_minute=entry_minute, exit_minute=minute, entry=entry,
                    exit=exit_price, reason=reason, net=net(side, entry, exit_price))
    return None


def _points(value, minimum, maximum):
    return max(minimum, min(maximum, int(round(value / 25) * 25)))


def volatility_plan(ratio, side, med):
    t, s, a, v = ratio
    target, stop = _points(t * med, 100, 2500), _points(s * med, 100, 500)
    arm = _points(a * med, 25, target - 25)
    return ExitPlan(target, stop, arm, "retain" if side == 1 else "lock",
                    int(v) if side == 1 else min(arm - 1, round(arm * v)))


def apply_cap(plan, signal):
    return ExitPlan(plan.target, min(plan.stop, 250), plan.arm, plan.kind, plan.value) if signal["vr"] <= .5 else plan


def plan_for(book, signal, monthly):
    side = signal["side"]
    if book == "champion":
        return CHAMPION[side]
    if book == "refined":
        if not approved(signal):
            return None
        plan = (volatility_plan(monthly["ratios"][str(side)], side, signal["med"])
                if monthly.get("refined_active") else CHAMPION[side])
        return apply_cap(plan, signal)
    raw = monthly.get("refresh", {}).get(str(side))
    return ExitPlan(**raw) if raw else None


def refresh_grid():
    targets, stops, arms = (250, 500, 1000, 1500, 2000), (150, 250, 400, 500), (100, 150, 250, 400)
    plans = [ExitPlan(t, s, 0, "none", 0) for t, s in product(targets, stops)]
    for t, s, a, (kind, value) in product(targets, stops, arms, (("retain", 25), ("retain", 50), ("retain", 75), ("lock", 2 / 3))):
        if a < t:
            plans.append(ExitPlan(t, s, a, kind, int(value) if kind == "retain" else round(a * value)))
    return plans


def ratio_grid(side):
    targets = (.15, .25, .4, .6) if side == 1 else (.25, .5, .75, 1.)
    values = (25, 50, 75) if side == 1 else (.25, .5, 2 / 3)
    return [r for r in product(targets, (.08, .12, .16, .20, .25), (.04, .06, .075, .10, .15), values) if r[2] < r[0]]


def score(values):
    equity = peak = drawdown = 0
    for v in values:
        equity += v
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    half = len(values) // 2
    return equity - drawdown + min(0, sum(values[:half])) + min(0, sum(values[half:])), equity, sum(v > 0 for v in values)


def month_before(month, n):
    y, m = map(int, month.split("-"))
    y, m = divmod(y * 12 + m - 1 - n, 12)
    return f"{y:04d}-{m + 1:02d}"


def values_for(signals, plan_fn, slip, refined):
    results = [replay(s, plan_fn(s), slip=slip, refined=refined) for s in signals]
    if any(r is None for r in results):
        raise ValueError("Incomplete calibration trade path")
    return [r["net"] for r in results]


def calibrate(month, records, previous=None):
    """Only dates before the month may be used. Persist the returned plan before opening."""
    history = [r for r in records if r["date"][:7] < month and r.get("signal")]
    last_month = month_before(month, 1)
    last_vols = [r["signal"]["med"] for r in history if r["date"].startswith(last_month)]
    monthly = dict(month=month, previous_month_vol=median(last_vols) if last_vols else None,
                   refined_active=bool(last_vols and median(last_vols) <= VOLATILITY_THRESHOLD), ratios={}, refresh={}, training={})
    horizon = 3 if month < "2025-07" else 6
    for side in (1, -1):
        group = [r["signal"] for r in history if r["signal"]["side"] == side and r["date"][:7] >= month_before(month, 6)]
        if len(group) < 6:
            group = [r["signal"] for r in history if r["signal"]["side"] == side]
        if len(group) >= 6:
            rows = [(p, values_for(group, lambda s, p=p: p, 1, False)) for p in refresh_grid()]
            max_wins = max(sum(v > 0 for v in vs) for _, vs in rows)
            qualifying = [(p, vs) for p, vs in rows if sum(v > 0 for v in vs) >= .8 * len(vs)]
            if not qualifying:
                qualifying = [(p, vs) for p, vs in rows if sum(v > 0 for v in vs) == max_wins]
            p, _ = max(qualifying, key=lambda item: score(item[1])[0])
            monthly["refresh"][str(side)] = asdict(p)
        refined_group = [r["signal"] for r in history if r["signal"]["side"] == side and approved(r["signal"])
                         and r["date"][:7] >= month_before(month, horizon)]
        candidate = (previous or {}).get("ratios", {}).get(str(side), DEFAULT_RATIO[side])
        if len(refined_group) >= 6:
            def rank(ratio):
                scores = [score(values_for(refined_group, lambda s: apply_cap(volatility_plan(ratio, side, s["med"]), s), slip, True))
                          for slip in (1, 6)]
                return min(s[2] for s in scores) >= .6 * len(refined_group), min(s[0] for s in scores), min(s[1] for s in scores), min(s[2] for s in scores)
            candidate = max(ratio_grid(side), key=rank)
        monthly["ratios"][str(side)] = list(candidate)
        monthly["training"][str(side)] = dict(refresh=len(group), refined=len(refined_group), horizon=horizon)
    return monthly


def december_plan():
    return dict(month="2026-12", refined_active=False, ratios={str(s): list(r) for s, r in DEFAULT_RATIO.items()},
                refresh={str(s): asdict(p) for s, p in DECEMBER_REFRESH.items()}, training={}, previous_month_vol=None)
