"""Crypto taker flow + long-or-cash BTC/ETH trend, with a ceiling on total position size: the rule, pure.

numpy / pandas only, no I/O. A port of the research rule "P3, cap 1.5" (alphaIMB
research/experiments/2027-01-02_flow_btc_improve: core.py, pair.py, cap.py; shared code in
2026-12-23_crypto_prop/sleeves.py, final_lib.py). The rule is fixed: nothing here may be tuned.

Hourly panels as in crypto_xs_engine.py (row t = what is known at t). Each day, decision at 00:00 UTC:
  universe  the 50 most traded crypto contracts by the mean of the last 30 daily quote volumes, listed 35 days
            or more, with fewer than 3 hours without volume in the last 24 and volume in the hour to 01:00
  flow      score = percentile rank of 1-day taker imbalance + percentile rank of 7-day taker imbalance;
            centred rank of the score / the coin's 30-day volatility; long half and short half of 0.5 each, at
            most 6% in a coin; the average of the last 7 daily targets
  trend     BTC and ETH, half each: long above the 50-day average, half size below the 200-day, else cash;
            size = 30% / the coin's 30-day yearly volatility, at most 1
  size      each half scaled to 10% yearly volatility from its own last 60 days' results (known two days
            back, at most 4x), the two averaged, and the pair scaled the same way
  ceiling   if the positions add up to more than 1.5 x the account, all shrink by the same factor. The pair's own
            scale goes on reading the pair WITHOUT the ceiling
  trade     at the 01:00 price, held to the next 01:00
  result    sum(w x price return) - sum(w x funding settled in the hold) - 10 bps x traded notional
"""
from __future__ import annotations

import numpy as np
import pandas as pd

TOP, MIN_AGE_DAYS, VOLUME_DAYS = 50, 35, 30
MIN_NAMES, COIN_CAP, HOLD_DAYS = 10, 0.06, 7
MAX_SILENT_HOURS = 3
VOL_DAYS, VOL_MIN, VOL_FLOOR = 30, 20, 0.01
TREND_COINS = ("BTCUSDT", "ETHUSDT")
FAST, SLOW, TREND_VOL, LEG = 50, 200, 0.30, 0.5
TARGET_VOL, SCALE_DAYS, SCALE_MIN, SCALE_LAG, SCALE_CAP = 0.10, 60, 30, 2, 4.0
SIZE_CEILING = 1.5
COST_BPS = 10.0
YEAR = 365
# The research universe also left these out (tokenised gold, a mining token, pegged coins)
EXTRA_EXCLUDED = frozenset({"PAXGUSDT", "XAUTUSDT", "BTCSTUSDT", "RLUSDUSDT", "USTCUSDT"})
HANDOVER = pd.Timestamp("2026-04-30", tz="UTC")     # sleeve results to here come from the research seed, then our own


# ------------------------------------------------------------ hourly to daily ---
def _by_day(frame: pd.DataFrame, decisions: pd.DatetimeIndex) -> np.ndarray:
    """(days, 24, contracts): the 24 hourly rows ending at each decision. Rows before the panel are NaN."""
    hours = pd.DatetimeIndex((decisions.values[:, None] - np.arange(23, -1, -1) * np.timedelta64(1, "h")).ravel()).tz_localize("UTC")
    return frame.reindex(hours).to_numpy(dtype="float64").reshape(len(decisions), 24, frame.shape[1])


def _day_sum(block: np.ndarray, min_hours: int) -> np.ndarray:
    return np.where(np.isfinite(block).sum(1) >= min_hours, np.nansum(block, axis=1), np.nan)


def shortlist(quote_volume: pd.DataFrame, allowed: pd.DataFrame) -> list[str]:
    """Contracts that were ever among the TOP most traded (and the trend coins). Leaving the others out cannot change a
    pick: whatever ranks above a top-50 contract is on this list too."""
    decisions = allowed.index
    day = pd.DataFrame(_day_sum(_by_day(quote_volume, decisions), 20), decisions, quote_volume.columns)
    size = day.where(allowed).rolling(VOLUME_DAYS, min_periods=VOLUME_DAYS).mean().where(allowed)
    ever = (size.rank(axis=1, ascending=False) <= TOP).any()
    return [s for s in quote_volume.columns if ever[s] or s in TREND_COINS]


def to_daily(close: pd.DataFrame, quote_volume: pd.DataFrame, taker_buy: pd.DataFrame, allowed: pd.DataFrame) -> dict:
    """The daily numbers the rule reads, one row a decision whose 01:00 price row exists."""
    decisions = close.index[close.index.hour == 0]
    decisions = decisions[decisions + pd.Timedelta(hours=1) <= close.index[-1]]
    entries = decisions + pd.Timedelta(hours=1)
    frame = lambda values: pd.DataFrame(values, decisions, close.columns)          # noqa: E731
    volume = _by_day(quote_volume, decisions)
    half_day = np.where(np.isfinite(volume).sum(1) >= 12, np.nansum(volume, axis=1), np.nan)
    with np.errstate(invalid="ignore"):
        traded = half_day > 0
    return {
        "c": close.ffill(limit=3).reindex(decisions).where(traded),
        "px": frame(close.ffill(limit=24 * 8).reindex(entries).to_numpy()),
        "age": close.notna().cumsum().reindex(decisions) / 24.0,
        "qv": frame(_day_sum(volume, 20)),
        "tb": frame(_day_sum(_by_day(taker_buy, decisions), 20)),
        "silent": frame((np.nan_to_num(volume) <= 0).sum(1).astype("float64")),
        "fill": frame(np.nan_to_num(quote_volume.reindex(entries).to_numpy(dtype="float64")) > 0),
        "allowed": allowed.reindex(index=decisions, columns=close.columns).fillna(False).astype(bool),
    }


def funding_marks(funding: pd.DataFrame, decisions: pd.DatetimeIndex, columns) -> pd.DataFrame:
    """Funding settled up to each 01:00, added up (the difference of two rows is one hold's funding)."""
    paid = funding.reindex(columns=columns).fillna(0.0).cumsum().reindex(decisions + pd.Timedelta(hours=1), method="ffill").fillna(0.0)
    paid.index = decisions
    return paid


# ------------------------------------------------------------------- halves ---
def flow_weights(d: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(the average of the last 7 daily targets, which contracts could be picked)."""
    c, qv, tb = d["c"], d["qv"], d["tb"]
    vol = c.pct_change(fill_method=None).rolling(VOL_DAYS, min_periods=VOL_MIN).std().clip(lower=VOL_FLOOR)
    size = qv.where(d["allowed"]).rolling(VOLUME_DAYS, min_periods=VOLUME_DAYS).mean().where(d["allowed"])
    eligible = ((size.rank(axis=1, ascending=False) <= TOP) & (d["age"] >= MIN_AGE_DAYS) & c.notna() & vol.notna() & d["px"].notna()
                & (d["silent"] < MAX_SILENT_HOURS) & d["fill"])
    week = qv.rolling(7).sum()
    pct = lambda x: x.where(eligible).rank(axis=1, pct=True)                         # noqa: E731
    score = pct((2 * tb - qv) / qv) + pct((2 * tb.rolling(7).sum() - week) / week)
    value = score.where(eligible & np.isfinite(score))
    n = value.notna().sum(axis=1)
    z = value.rank(axis=1).sub((n + 1) / 2, axis=0) / vol.where(eligible)
    z = z.where(n >= MIN_NAMES)

    def side(x):
        x = x.div(x.sum(axis=1), axis=0) * 0.5
        for _ in range(3):
            x = x.clip(upper=COIN_CAP)
            x = x.div(x.sum(axis=1), axis=0) * 0.5
        return x.clip(upper=COIN_CAP).fillna(0.0)

    target = side(z.clip(lower=0)) - side((-z).clip(lower=0))
    return target.rolling(HOLD_DAYS, min_periods=1).mean(), eligible


def trend_weights(c: pd.DataFrame, earlier: dict | None = None) -> pd.DataFrame:
    """BTC and ETH, long or cash. ``earlier``: {coin: {day: midnight close}} from before the panels begin."""
    out = pd.DataFrame(0.0, c.index, c.columns)
    for coin in TREND_COINS:
        x = c[coin]
        if earlier and earlier.get(coin):
            old = pd.Series(earlier[coin], dtype="float64")
            old.index = pd.to_datetime(old.index, utc=True)
            x = pd.concat([old[old.index < c.index[0]], x]).asfreq("D")
        vol = x.pct_change(fill_method=None).rolling(VOL_DAYS, min_periods=VOL_MIN).std() * YEAR ** 0.5
        above, slow = x > x.rolling(FAST).mean(), x.rolling(SLOW).mean()
        w = above * (TREND_VOL / vol).clip(upper=1) * np.where(x > slow, 1.0, 0.5) * LEG
        out[coin] = w.reindex(c.index).fillna(0.0)
    return out


# ------------------------------------------------------------------- ledger ---
def ledger(weights: pd.DataFrame, px: pd.DataFrame, paid: pd.DataFrame) -> dict:
    """Day by day results of holding ``weights`` from each 01:00 to the next. Starts from cash; the change traded is
    measured against yesterday's positions after their price moves. The last row's hold is still open."""
    W = weights.to_numpy()
    move = (px.shift(-1) / px - 1).fillna(0.0).to_numpy()
    fund = (paid.shift(-1) - paid).fillna(0.0).to_numpy()
    drifted = np.vstack([np.zeros((1, W.shape[1])), W[:-1] * (1 + move[:-1])])
    traded = np.abs(W - drifted)
    price_pnl, funding_pnl = W * move, -W * fund
    frame = pd.DataFrame({"gross": price_pnl.sum(1), "funding": funding_pnl.sum(1), "cost": traded.sum(1) * COST_BPS / 1e4,
                          "turnover": traded.sum(1), "exposure": np.abs(W).sum(1)}, weights.index)
    frame["net"] = frame["gross"] + frame["funding"] - frame["cost"]
    frame["complete"] = np.arange(len(frame)) < len(frame) - 1
    return {"frame": frame, "price_pnl": price_pnl, "funding_pnl": funding_pnl, "traded": traded, "move": move, "fund": fund}


def scale_for(results: pd.Series, decisions: pd.DatetimeIndex, seed: dict | None = None) -> pd.Series:
    """The factor that brings a book to TARGET_VOL a year, from its last SCALE_DAYS completed days."""
    x = results
    if seed:
        old = pd.Series(seed, dtype="float64")
        old.index = pd.to_datetime(old.index, utc=True)
        x = pd.concat([old[old.index <= HANDOVER], x[x.index > HANDOVER]])
    x = x.reindex(x.index.union(decisions))
    k = TARGET_VOL / YEAR ** 0.5 / x.rolling(SCALE_DAYS, min_periods=SCALE_MIN).std().shift(SCALE_LAG)
    return k.clip(upper=SCALE_CAP).fillna(0.0).reindex(decisions)


def pair(flow: pd.DataFrame, trend: pd.DataFrame, px: pd.DataFrame, paid: pd.DataFrame, seed: dict | None = None) -> dict:
    """Both halves to the same risk, averaged, the pair scaled the same way, then the ceiling."""
    seed = (seed or {}).get("sleeve_returns", {})
    done = lambda w: ledger(w, px, paid)["frame"]["net"].iloc[:-1]                    # noqa: E731
    k_flow = scale_for(done(flow), flow.index, seed.get("flow"))
    k_trend = scale_for(done(trend), flow.index, seed.get("trend"))
    half_flow, half_trend = flow.mul(k_flow, axis=0) / 2, trend.mul(k_trend, axis=0) / 2
    k_pair = scale_for(done(half_flow + half_trend), flow.index, seed.get("pair"))
    full = (half_flow + half_trend).mul(k_pair, axis=0)
    size = full.abs().sum(axis=1)
    shrink = (SIZE_CEILING / size.where(size > SIZE_CEILING)).fillna(1.0)
    factor = k_pair * shrink
    return {"weights": full.mul(shrink, axis=0), "flow_part": half_flow.mul(factor, axis=0), "trend_part": half_trend.mul(factor, axis=0),
            "size_before": size, "shrink": shrink, "k_flow": k_flow, "k_trend": k_trend, "k_pair": k_pair}
