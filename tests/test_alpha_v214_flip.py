from __future__ import annotations

import pandas as pd

from live.engine import champion_sim


def _day(tier: str, *, flip: bool):
    date = "2026-07-20"
    times = pd.date_range(f"{date} 09:15", periods=4, freq="5min")
    adf = pd.DataFrame({
        "timestamp": times,
        "alpha": [0.0, 40.0, -40.0, -40.0],
        "d_pe_sum": [1.0] * 4,
        "d_ce_sum": [1.0] * 4,
        "denom": [2.0] * 4,
        "spot": [100.0, 100.0, 90.0, 80.0],
    })
    bars = {mark: (spot, spot, spot, spot)
            for mark, spot in (("09:15", 100.0), ("09:20", 100.0),
                               ("09:25", 90.0), ("09:30", 80.0))}
    _, trades = champion_sim.simulate(
        adf, {}, {}, champion_sim.OHLC(bars), date,
        True, 0.0, tier, "Mon", "TRAIL", 0, 1000,
        flip_pc50_call_to_put=flip,
    )
    return trades


def test_pc50_call_decision_enters_put_and_uses_put_exit() -> None:
    source = _day("PC50", flip=False)
    flipped = _day("PC50", flip=True)
    assert source[0]["pos"] == "call"
    assert flipped[0]["pos"] == "put"
    assert pd.Timestamp(flipped[0]["entry_ts"]).strftime("%H:%M") == "09:20"
    assert flipped[0]["entry_rule"].endswith("PC50_CALL_TO_PUT")
    assert flipped[0]["pnl"] != source[0]["pnl"]


def test_pc250_is_unchanged() -> None:
    assert _day("PC250", flip=True) == _day("PC250", flip=False)
