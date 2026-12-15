"""Live Nifty Scalper V5 guard stand-down (Vipin, 2026-12-15: "deploy this in live"). The live V5 guard preset takes the
paper twin proposer_nifty_scalper_v5_guard_sd's extra rule: at the first fresh entry whose forming 1-min NIFTY candle is
against it the day stops taking entries (live/engine/entry_blocks.py, shared with the paper book)."""
from __future__ import annotations

from datetime import datetime, timedelta

from labs.engine import proposer_nifty_tracker as nt
from live import live_service as svc, proposer_runner as pr
from live.engine import entry_blocks as eb, proposer_engine as pe
from market_data import tick_feed
from tests.test_nifty_scalper_v1 import NOW, cycle
from tests.test_nifty_scalper_v5_guard_live import G, _guard_setup
from tests.test_proposer_live import USER, CONN, db  # noqa: F401

DAY = NOW.date().isoformat()
SLOT = datetime(2026, 12, 15, 9, 22, 25)


def test_the_rule_is_shared_with_the_paper_book():
    assert pe.STAND_DOWN_VERSIONS == {G}
    assert eb.forming_against("CALL", 26044.6, 26049.0) and not eb.forming_against("CALL", 26049.0, 26049.0)
    assert eb.forming_against("PUT", 26050.0, 26049.0) and not eb.forming_against("PUT", 26040.0, 26049.0)
    bar = (SLOT.replace(second=0), 26049.0, 26060.0, 26040.0, 26045.0)
    assert nt.forming_against("CALL", 26044.6, bar) and not nt.forming_against("CALL", 26044.6, None)
    assert nt.REASON_STAND_DOWN == eb.REASON_STAND_DOWN == "forming_stand_down"


def test_tick_feed_first_price_of_a_minute():
    f = tick_feed.TickFeed(lambda: ("k", "t"))
    f._history[256265] = __import__("collections").deque([(99.5, 1.0), (100.2, 2.0), (101.0, 3.0), (125.0, 4.0)])
    assert f.first_between(256265, 100.0, 160.0) == 2.0
    assert f.first_between(256265, 102.0, 124.0) is None          # nothing received in that window
    assert f.first_between(999, 100.0, 160.0) is None


class TickOpen:
    def __init__(self, first):
        self.first, self.asked = first, []

    def minute_open(self, minute, upto, profile):
        self.asked.append((minute, upto, profile.underlying))
        return self.first


def test_forming_open_from_ticks_then_the_broker_candle():
    m = TickOpen(26049.0)
    assert pr.forming_open(SLOT, m, candle_fn=lambda minute: None) == 26049.0
    assert m.asked == [(SLOT.replace(second=0), SLOT, "NIFTY")]
    seen = []
    candle = lambda minute: seen.append(minute) or (26051.0, 26060.0, 26040.0, 26045.0)   # noqa: E731
    assert pr.forming_open(SLOT, TickOpen(None), candle_fn=candle) == 26051.0             # no tick: broker candle
    assert pr.forming_open(SLOT, object(), candle_fn=candle) == 26051.0                   # REST-only market
    assert seen == [SLOT.replace(second=0)] * 2
    assert pr.forming_open(SLOT, TickOpen(None), candle_fn=lambda minute: None) is None


def test_stand_down_is_stored_for_the_day_and_mode(db):  # noqa: F811
    calls = []
    def opened(value):
        return lambda judged, market: calls.append(judged) or value
    assert pr.stand_down(USER, CONN, DAY, True, SLOT, "CALL", 26050.0, None, opened(26049.0)) is None   # with it
    assert pr.stand_down(USER, CONN, DAY, True, SLOT, "CALL", 26050.0, None, opened(None)) == eb.REASON_FORMING_UNKNOWN
    assert svc.get_config(USER, CONN, pr.STAND_DOWN_KEY) == ""                     # unknown holds this entry only
    assert pr.stand_down(USER, CONN, DAY, True, SLOT, "CALL", 26044.6, None, opened(26049.0)) == eb.REASON_STAND_DOWN
    assert svc.get_config(USER, CONN, pr.STAND_DOWN_KEY) == f"{DAY}|dry"
    n = len(calls)
    later = SLOT + timedelta(minutes=48)
    assert pr.stand_down(USER, CONN, DAY, True, later, "PUT", 25990.0, None, opened(26000.0)) == eb.REASON_STAND_DOWN
    assert len(calls) == n                                                          # stood down: not judged again
    assert pr.stand_down(USER, CONN, DAY, False, later, "PUT", 25990.0, None, opened(26000.0)) is None   # live mode
    assert pr.stand_down(USER, CONN, "2026-12-16", True, later, "PUT", 25990.0, None, opened(26000.0)) is None


def test_runner_stands_down_on_a_forming_candle_against_the_entry(db, monkeypatch, caplog):  # noqa: F811
    ctx, market, feed = _guard_setup(monkeypatch, 14.0)
    monkeypatch.setattr(pr, "forming_open", lambda judged, market: market.spots()["NIFTY"] + 4.4)   # CALL under open
    with caplog.at_level("INFO"):
        assert not cycle(ctx, market, feed)
    assert svc.get_trade_state(USER, CONN)["position"] == "NONE"
    assert "stand-down: CALL entry with the forming candle against it" in caplog.text
    assert "entry held (forming_stand_down)" in caplog.text
    monkeypatch.setattr(pr, "forming_open", lambda judged, market: market.spots()["NIFTY"] - 10.0)  # with it now
    assert not cycle(ctx, market, feed, NOW + timedelta(minutes=3))                 # the day stays stood down
    assert svc.get_trade_state(USER, CONN)["position"] == "NONE"


def test_runner_enters_when_the_forming_candle_is_with_the_entry(db, monkeypatch):  # noqa: F811
    ctx, market, feed = _guard_setup(monkeypatch, 14.0)
    monkeypatch.setattr(pr, "forming_open", lambda judged, market: market.spots()["NIFTY"] - 3.0)
    assert cycle(ctx, market, feed)
    assert svc.get_trade_state(USER, CONN)["position"] == "OPEN"
    assert svc.get_config(USER, CONN, pr.STAND_DOWN_KEY) == ""


def test_other_versions_never_stand_down(db, monkeypatch):  # noqa: F811
    ctx, market, feed = _guard_setup(monkeypatch, 14.0)
    svc.set_config(USER, CONN, "strategy_version", pe.STRATEGY_VERSION_NIFTY_SCALPER_V4)
    monkeypatch.setattr(pr, "forming_open", lambda judged, market: market.spots()["NIFTY"] + 50.0)
    assert cycle(ctx, market, feed)
    assert svc.get_trade_state(USER, CONN)["position"] == "OPEN"
