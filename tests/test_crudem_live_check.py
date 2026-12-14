"""LiveCheck gives pending_fires' answer, minute by minute, without redoing the finished days."""
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd
import pytest

from live.engine import crudem_combo_engine as eng

START = "2026-11-02"


def _minutes(days, seed, level=6000.0, drop=0.02):
    rng = np.random.default_rng(seed)
    rows, px = [], level
    for d in days:
        for m in range(eng.SESSION_OPEN_MIN, eng.SESSION_CLOSE_MIN + 1):
            o = px
            px = max(1000.0, px + rng.normal(0, 4.5))
            if rng.random() < drop:                                  # a minute with no trades
                continue
            hi, lo = max(o, px) + rng.random() * 3, min(o, px) - rng.random() * 3
            rows.append((datetime.combine(d, time(m // 60, m % 60)), round(o), round(hi), round(lo), round(px), 1.0))
    return pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])


def _weekdays(first, n):
    out, d = [], first
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


@pytest.mark.parametrize("seed", [3, 11])
def test_same_answer_every_minute_across_a_contract_roll(seed):
    days = _weekdays(date(2026, 10, 26), 14)                         # 26 Oct .. 12 Nov
    near = ("NEAR", days[-2], _minutes(days[:-1], seed))             # expires on the second-last day
    far = ("FAR", days[-2] + timedelta(days=30), _minutes(days[-8:], seed + 1, 6100.0))
    check, found = eng.LiveCheck(START), 0
    for d in days[-4:]:
        for m in range(eng.SESSION_OPEN_MIN, eng.SESSION_CLOSE_MIN + 2, 5 if d != days[-2] else 1):
            cut = datetime.combine(d, time(m // 60, m % 60))
            parts = [(s, e, f[f["ts"] < cut].reset_index(drop=True)) for s, e, f in (near, far)]
            want = eng.pending_fires(eng.stitch(parts, d)[0], START, cut)
            assert check.fires(parts, d, cut) == want, cut
            found += len(want)
    assert found > 0


def test_a_corrected_history_is_not_answered_from_memory():
    days = _weekdays(date(2026, 10, 26), 9)
    f = _minutes(days, 5, drop=0.0)
    check = eng.LiveCheck(START)
    cut = datetime.combine(days[-1], time(11, 5))
    parts = [("X", date(2026, 12, 18), f[f["ts"] < cut].reset_index(drop=True))]
    assert check.fires(parts, days[-1], cut) == eng.pending_fires(parts[0][2], START, cut)
    fixed = parts[0][2].copy()
    today = fixed["ts"] >= pd.Timestamp(days[-1])
    fixed.loc[today, ["open", "high", "low", "close"]] -= 60         # Kite revised today's candles
    parts = [("X", date(2026, 12, 18), fixed)]
    assert check.fires(parts, days[-1], cut) == eng.pending_fires(fixed, START, cut)


def test_the_memory_is_not_used_outside_the_check():
    x = np.arange(50, dtype=float)
    a = eng.ema(x, 5)
    assert getattr(eng._resume, "memo", None) is None and np.array_equal(a, eng.ema(x, 5), equal_nan=True)
