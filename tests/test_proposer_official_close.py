"""Live Proposer runner, previous session's close (Vipin, 2026-12-07: "fix them both"). The collector's SENSEX and
NIFTY files end at the 15:28 bar; the gap rule's previous close and the V4 / V5 guard CPR come from the broker's
15:29 candle, the official close (labs/engine/kite_index.py), as the V5 paper books now do."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd

from labs.engine import kite_index
from live import proposer_runner as pr
from live.engine import entry_blocks as eb
from tests.test_proposer_live import db  # noqa: F401

PRIOR_DAY = "2026-10-07"


def _session(day: str, close: float, last=(15, 28)):
    start = datetime.fromisoformat(day).replace(hour=9, minute=15)
    end = datetime.fromisoformat(day).replace(hour=last[0], minute=last[1])
    out, t = [], start
    while t <= end:
        out.append((t, close))
        t += timedelta(minutes=1)
    return out


def _bars(today_close: float):
    base = datetime(2026, 10, 8, 9, 15)
    today = [(base + timedelta(minutes=i), today_close + i) for i in range(10)]
    prior = _session(PRIOR_DAY, 72648.4)
    return lambda day: today if day == base.date() else (prior if day.isoformat() == PRIOR_DAY else [])


def test_gap_rule_reads_the_brokers_1529_close(db, monkeypatch):
    monkeypatch.delenv("PROPOSER_REGIME_SOURCE", raising=False)
    official = lambda d, bars: bars + [(datetime.fromisoformat(d.isoformat()).replace(hour=15, minute=29), 72900.0)]
    candle = {"open": 72700.0, "high": 72720.0, "low": 72650.0, "close": 72660.0}
    feed = pr.PredictorFeed(bars_fn=_bars(72660.0), chain_fn=lambda d: pd.DataFrame(), open_fn=lambda d: candle,
                            close_fn=official)
    feed.step(datetime(2026, 10, 8, 9, 25, 3))
    row = pr.get_regime("2026-10-08", "gap_rule")
    # 72660 vs 72900 = -0.33%: bearish; against the collector's 15:28 (72648.4) it would be neutral
    assert row["regime"] == "bearish"
    assert row["trigger"].endswith("vs prev close 72900.0 (2026-10-07, 15:29 broker close)")


def test_broker_down_at_the_day_roll_is_retried_at_the_gap_decision(db, monkeypatch):
    monkeypatch.delenv("PROPOSER_REGIME_SOURCE", raising=False)
    up = []
    official = lambda d, bars: (bars + [(datetime(2026, 10, 7, 15, 29), 72900.0)]) if up else bars
    candle = {"open": 72700.0, "high": 72720.0, "low": 72650.0, "close": 72660.0}
    feed = pr.PredictorFeed(bars_fn=_bars(72660.0), chain_fn=lambda d: pd.DataFrame(), open_fn=lambda d: candle,
                            close_fn=official)
    feed._new_day(date(2026, 10, 8))
    assert feed.prior[-1][1] == 72648.4
    up.append(1)
    feed.step(datetime(2026, 10, 8, 9, 25, 3))
    assert pr.get_regime("2026-10-08", "gap_rule")["regime"] == "bearish"


def test_injected_bars_are_left_alone_and_default_feed_uses_the_broker():
    feed = pr.PredictorFeed(bars_fn=_bars(1.0), chain_fn=lambda d: pd.DataFrame(), open_fn=lambda d: None)
    assert feed.close_fn is None
    assert pr.PredictorFeed().close_fn is not None


def test_official_close_swaps_the_collectors_tail(monkeypatch):
    last = (datetime(2026, 10, 7, 15, 29), 1.0, 2.0, 0.5, 1.5)
    monkeypatch.setattr(kite_index, "last_bar", lambda s, d: last)
    bars = _session(PRIOR_DAY, 10.0)
    out = pr.official_close("SENSEX", PRIOR_DAY, bars)
    assert out[-1] == (last[0], 1.5) and out[:-1] == bars
    monkeypatch.setattr(kite_index, "last_bar", lambda s, d: None)
    assert pr.official_close("SENSEX", PRIOR_DAY, bars) is bars


def test_cpr_includes_the_1529_candle_only_for_the_collector_files(monkeypatch):
    def five(day, close):
        return [(t, close, close + 5, close - 5, close) for t, _ in _session(day, close)]
    collector = lambda d: five(d, 26000.0) if d == PRIOR_DAY else []
    last = (datetime(2026, 10, 7, 15, 29), 26000.0, 26300.0, 26000.0, 26290.0)
    monkeypatch.setattr(kite_index, "last_bar", lambda s, d: last if (s, d) == ("NIFTY", PRIOR_DAY) else None)
    monkeypatch.setattr(pr, "nifty_bars", collector)
    now = datetime(2026, 10, 8, 9, 30)
    seen = {}
    monkeypatch.setattr(eb, "previous_cpr", lambda day, fn: seen.setdefault("bars", fn(PRIOR_DAY)) and None)
    pr.entry_block(now, "CALL", 26100.0, {}, candle_fn=lambda m: (1.0, 1.0, 1.0, 1.0))
    assert seen["bars"][-1] == last and len(seen["bars"]) == len(collector(PRIOR_DAY)) + 1
    seen.clear()
    pr.entry_block(now, "CALL", 26100.0, {}, bars_fn=collector, candle_fn=lambda m: (1.0, 1.0, 1.0, 1.0))
    assert seen["bars"][-1][0].time().minute == 28                                # injected: as given
