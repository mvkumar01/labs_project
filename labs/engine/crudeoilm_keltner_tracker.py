"""Paper-only CRUDEOILM rank-180 Keltner/shooting-star strategy.

The frozen specification is shortlist rank 180 in
``crudeoilm/ui_20260922_104517_24bf``. This module never places orders.
"""
from __future__ import annotations

from datetime import datetime

import numpy as np
import pandas as pd

from labs.engine import crude_macd_st_tracker as mcx
from labs.engine import crudeoilm_ma20_tracker as base


PREFIX = "crudeoilm_keltner"
STRATEGY_VERSION = "crudeoilm_24bf_rank180_keltner20_1p5_shooting_st10_3_sl1_tp2_v1"
TARGET_R = 2.0


def _shooting_star(g: dict) -> np.ndarray:
    """Strategy Tester patterns defaults: body <=35% range, upper >=2x body."""
    o, h, l, c = (g[k] for k in ("open", "high", "low", "close"))
    rng = h - l
    body = np.abs(c - o)
    top = np.maximum(o, c)
    bot = np.minimum(o, c)
    with np.errstate(invalid="ignore"):
        return (g["valid"] & (rng > 0) & (body <= 0.35 * rng)
                & ((h - top) >= 2.0 * np.maximum(body, 1e-12))
                & ((bot - l) <= 0.25 * rng))


def replay(frame: pd.DataFrame, cutoff: datetime | None = None) -> tuple[dict, pd.DataFrame]:
    """Replay completed bars with Tester-style session-anchored HTF visibility."""
    g = mcx.build_grid(frame, cutoff)
    empty = pd.DataFrame(columns=[
        "signal_ts", "entry_ts", "exit_ts", "entry_price", "exit_price",
        "stop_price", "target_price", "stop_dist", "r_multiple", "points",
        "status", "exit_reason", "bars_held", "trade_date",
    ])
    n = g["n"]
    g["fires"] = np.zeros(n, dtype=bool)
    if n < 2:
        return g, empty

    fifteen = mcx._five_minute(g, 15)
    hour = mcx._five_minute(g, 60)
    c15, v15 = fifteen["close"], fifteen["valid"]
    mid = mcx._on_valid(v15, lambda x: mcx.ema(x, 20), c15)
    atr20 = mcx._on_valid(v15, lambda h, l, c: mcx.atr(h, l, c, 20),
                          fifteen["high"], fifteen["low"], c15)
    upper = mid + 1.5 * atr20
    previous_close = np.r_[np.nan, c15[:-1]]
    with np.errstate(invalid="ignore"):
        # Tester's break_above compares the prior close to the *current* level.
        break_upper = (c15 > upper) & (previous_close <= upper)

    direction = mcx._on_valid(
        hour["valid"],
        lambda h, l, c: mcx.supertrend_dir(h, l, c, 10, 3.0),
        hour["high"], hour["low"], hour["close"],
    )
    states = base._broadcast(g, fifteen, break_upper) & _shooting_star(g)
    gate = base._broadcast(g, hour, direction > 0)
    fires = mcx.rearm(mcx.rising_edge(states) & gate, base.COOLDOWN_BARS)
    g["fires"] = fires
    return g, base._trades_from_fires(g, fires, TARGET_R, empty)


def run_day(trade_date: str | None = None, *, kite=None, now: datetime | None = None,
            rebuild: bool = False, connection=None) -> dict:
    return base.run_day(trade_date, kite=kite, now=now, rebuild=rebuild,
                        connection=connection, prefix=PREFIX, replay_fn=replay,
                        strategy_version=STRATEGY_VERSION)


def run_live(now: datetime | None = None) -> dict:
    return base.run_live(now, prefix=PREFIX, replay_fn=replay,
                         strategy_version=STRATEGY_VERSION)
