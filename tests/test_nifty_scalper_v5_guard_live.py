"""Live Nifty Scalper V5 guard (Vipin, 2026-12-06: option 1, a new live preset). The live preset trades the paper twin
proposer_nifty_scalper_v5_guard's rules: V5's target-and-floor exits, a 40-point NIFTY floor, one losing trade a day and
the sticky India VIX 16 gate (live/engine/vix_gate.py), run by the v20 Proposer runner."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from labs.engine import proposer_nifty_tracker as nt
from labs.engine import proposer_px_tracker as tr
from labs.ui import live_routes
from live import live_executor as ex, live_service as svc, proposer_runner as pr
from live.engine import proposer_engine as pe, vix_gate as vg
from tests.test_nifty_scalper_v1 import NOW, cycle, setup_nifty
from tests.test_proposer_live import USER, CONN, FakeFeed, _p, db  # noqa: F401

G = pe.STRATEGY_VERSION_NIFTY_SCALPER_V5_GUARD


def test_live_params_are_the_paper_twins_field_by_field():
    for ratio in (0.31, 0.3047):
        live = pe.scaled_for_nifty(pe.params_for(G), ratio)
        paper = nt._params("2026-12-07", tr.NIFTY_SCALPER_V5_GUARD, ratio)
        # the paper book drops the print exit with its own engine class and sets the floor after scaling
        assert replace(live, exit_on_print=True, nifty_spot_floor_pts=0.0) == paper
        assert live.spot_floor_pts == 40.0 and live.daily_target_pct == 0.025 and live.bank_regardless_of_book
        assert live.confirm_bank_on_realized and live.confirm_bank_tolerance == 0.25       # banks at 75% of the target
    assert pe.params_for(G, 0.015).daily_target_pct == 0.025                             # not editable


def test_version_sets_runner_clock_and_preset():
    assert G in pe.KNOWN_VERSIONS and G in pe.NIFTY_SCALPER_VERSIONS and G in pe.ENTRY_BLOCK_VERSIONS
    assert pe.GUARD_VERSIONS == {G} and G not in pe.DAY_TARGET_VERSIONS
    assert pr.print_clock_for(G) == pr.PRINT_CLOCK_3MIN and pr.instrument_for(G) is pr.NIFTY_I
    assert live_routes.STRATEGY_PRESETS["nifty_scalper_v5_guard"] == ("proposer", G)
    assert "nifty_scalper_v5_guard" in live_routes.ACTIVE_PRESETS
    assert "nifty_scalper_v5_guard" not in live_routes.NIFTY_SCALPER_PRESETS
    assert ex.expected_decision_abi(G) == "proposer-dt25-live-v21"


def _print(asof, x5="strong_bull", regime="neutral"):
    return {"regime": regime, "x5": x5, "x5_conf": 0.9, "x5_asof": asof.isoformat()}


def test_engine_exits_only_on_target_or_floor():
    t = datetime(2026, 12, 7, 10, 0)
    e = pe.ProposerEngine(pe.scaled_for_nifty(pe.params_for(G), 0.31))
    held = pe.Position(side="CE", entry_price=200.0, qty=650, entry_spot=26000.0)      # target 2.5% of 1.3L = Rs 3,250
    flip = _print(t, "strong_bear")
    assert e.evaluate(t, flip, held, option_ltp=199.0, spot=25995.0).action == "HOLD"   # no print flip
    assert e.evaluate(t, flip, held, option_ltp=150.0, spot=25961.0).action == "HOLD"   # no premium floor; 39 pts
    assert e.evaluate(t, flip, held, option_ltp=150.0, spot=25960.0).reason == "spot_floor"
    assert e.evaluate(t, flip, held, option_ltp=205.0, spot=26200.0).reason == "daily_target"   # no spot target first
    put = pe.Position(side="PE", entry_price=200.0, qty=650, entry_spot=26000.0)
    assert e.evaluate(t, flip, put, option_ltp=190.0, spot=26040.0).reason == "spot_floor"


def test_block_reason_and_sticky_high():
    assert vg.block_reason([500.0, None], 15.0) is None
    assert vg.block_reason([500.0, -1.0], 15.0) == vg.REASON_ONE_LOSS
    assert vg.block_reason([], 16.0) is None and vg.block_reason([], 16.01) == vg.REASON_VIX
    assert vg.block_reason([], None) == vg.REASON_VIX
    d = datetime(2026, 12, 7)
    bars = {d.replace(hour=9, minute=15): 15.5, d.replace(hour=10, minute=0): 16.2, d.replace(hour=10, minute=1): 15.0,
            d.replace(hour=9, minute=14): 30.0}                                         # pre-open bar ignored
    bars.update({d.replace(hour=9, minute=m): 15.5 for m in range(16, 60)})
    assert vg.sticky_high(bars, d.replace(hour=10, minute=0, second=50)) == 15.5        # 10:00 still forming
    assert vg.sticky_high(bars, d.replace(hour=10, minute=1, second=25)) == 16.2
    assert vg.sticky_high(bars, d.replace(hour=10, minute=2, second=25)) == 16.2        # sticky
    assert vg.sticky_high(bars, d.replace(hour=10, minute=6, second=25)) is None        # stale: 10:01 is 4 min old


class FakeKite:
    def __init__(self, closes):
        self.closes, self.calls = closes, 0

    def __call__(self, start, end):
        self.calls += 1
        return [{"date": t, "close": c} for t, c in self.closes.items() if start <= t < end]


def test_live_vix_reads_complete_bars_and_throttles():
    d = datetime(2026, 12, 7)
    kite = FakeKite({d.replace(hour=9, minute=15 + i): 15.0 + i * 0.01 for i in range(10)})
    now = [0.0]
    v = vg.LiveVix(fetch=kite, refresh_s=15.0, clock=lambda: now[0])
    assert v.high(d.replace(hour=9, minute=20, second=25)) == pytest.approx(15.04)     # 09:20 bar is forming
    assert kite.calls == 1
    assert v.high(d.replace(hour=9, minute=20, second=40)) == pytest.approx(15.04) and kite.calls == 1   # cached
    now[0] = 5.0
    v.high(d.replace(hour=9, minute=21, second=25))
    assert kite.calls == 1                                                             # throttled
    now[0] = 20.0
    assert v.high(d.replace(hour=9, minute=21, second=25)) == pytest.approx(15.05) and kite.calls == 2

    def broken(start, end):
        raise RuntimeError("token")
    assert vg.LiveVix(fetch=broken).high(d.replace(hour=9, minute=30)) is None


# ─────────────────────────────────────────────────────────────── runner cycle ──
def _guard_setup(monkeypatch, vix_close):
    ctx, market, feed = setup_nifty(monkeypatch)
    svc.set_config(USER, CONN, "strategy_version", G)
    monkeypatch.setattr(pr, "entry_block", lambda *a, **k: None)                       # V4's blocks: tested elsewhere
    monkeypatch.setattr(pr, "forming_open", lambda judged, market: market.spots()["NIFTY"])   # stand-down: flat candle
    day = NOW.replace(hour=0, minute=0, second=0)
    bars = {day.replace(hour=9, minute=15) + timedelta(minutes=i): vix_close for i in range(30)}
    ctx["vix"] = vg.LiveVix(fetch=FakeKite(bars))
    return ctx, market, feed


def test_runner_enters_under_vix_16(db, monkeypatch):  # noqa: F811
    ctx, market, feed = _guard_setup(monkeypatch, 15.9)
    assert cycle(ctx, market, feed)
    assert svc.get_trade_state(USER, CONN)["position"] == "OPEN"


def test_runner_holds_the_entry_above_vix_16(db, monkeypatch, caplog):  # noqa: F811
    ctx, market, feed = _guard_setup(monkeypatch, 16.05)
    with caplog.at_level("INFO"):
        assert not cycle(ctx, market, feed)
    assert svc.get_trade_state(USER, CONN)["position"] == "NONE"
    assert "entry held (vix_gate)" in caplog.text and "India VIX high 16.05" in caplog.text


def test_runner_holds_after_a_net_loss(db, monkeypatch):  # noqa: F811
    ctx, market, feed = _guard_setup(monkeypatch, 14.0)
    trades = [{"net_pnl": 120.0}, {"net_pnl": -15.0}]
    assert pr.guard_block(USER, CONN, NOW.date().isoformat(), True, NOW, ctx,
                          trades_fn=lambda *a: (trades, trades)) == (vg.REASON_ONE_LOSS, None)
    assert pr.guard_block(USER, CONN, NOW.date().isoformat(), True, NOW, ctx,
                          trades_fn=lambda *a: (trades[:1], trades[:1])) == (None, 14.0)


# ───────────────────────────────────── decided on the print's slot, as paper ──
DAY = datetime(2026, 12, 8)
SLOT = DAY.replace(hour=9, minute=46, second=25)


def test_the_slot_of_a_print():
    c3 = pr.PRINT_CLOCK_3MIN
    for late in (0, 1, 9, 59):
        assert pr.print_slot((SLOT + timedelta(seconds=late)).isoformat(), c3) == SLOT
    assert pr.print_slot(DAY.replace(hour=9, minute=22, second=24).isoformat(), c3) is None
    assert pr.print_slot(SLOT.isoformat(), pr.PRINT_CLOCK_5MIN) is None and pr.print_slot(None, c3) is None


class SlotMarket:
    def __init__(self, price):
        self.price, self.asked = price, []

    def spot_at(self, when, profile):
        self.asked.append((when, profile.underlying))
        return self.price


def test_a_late_cycle_judges_the_entry_on_the_slots_price():
    snap, c3 = _print(SLOT + timedelta(seconds=2)), pr.PRINT_CLOCK_3MIN
    m = SlotMarket(25972.1)
    assert pr.entry_view(snap, c3, SLOT + timedelta(seconds=9), 25959.0, m, pr.NIFTY_I) == (SLOT, 25972.1)
    assert m.asked == [(SLOT, "NIFTY")]
    now = SLOT + timedelta(seconds=9)
    assert pr.entry_view(snap, c3, now, 25959.0, SlotMarket(None), pr.NIFTY_I) == (now, 25959.0)    # no tick then
    assert pr.entry_view(snap, c3, now, 25959.0, object(), pr.NIFTY_I) == (now, 25959.0)             # REST market
    assert pr.entry_view(snap, pr.PRINT_CLOCK_5MIN, now, 25959.0, m, pr.NIFTY_I) == (now, 25959.0)
    old = SLOT + timedelta(seconds=61)
    assert pr.entry_view(snap, c3, old, 25959.0, m, pr.NIFTY_I) == (old, 25959.0)


def test_runner_filters_strike_and_stop_use_the_slots_price(db, monkeypatch):  # noqa: F811
    ctx, market, feed = _guard_setup(monkeypatch, 15.0)
    feed, slot, seen = FakeFeed(_p(asof=NOW.replace(second=26))), NOW.replace(second=25), []
    monkeypatch.setattr(pr, "entry_block", lambda now, side, spot, cache: seen.append((now, spot)))
    at = market.spots()["NIFTY"] + 7.0
    market.spot_at = lambda when, profile: at
    assert cycle(ctx, market, feed)
    assert seen == [(slot, at)] and svc.get_trade_state(USER, CONN)["entry_spot"] == at


def test_the_flat_loop_wakes_on_the_slot():
    class F:
        def __init__(self, clock, due):
            self.clock, self.next_due = clock, due
    c3, c5 = pr.PRINT_CLOCK_3MIN, pr.PRINT_CLOCK_5MIN
    now = SLOT - timedelta(seconds=0.6)
    assert pr.flat_rest([F(c5, now + timedelta(seconds=0.1)), F(c3, SLOT)], now) == pytest.approx(0.6)
    assert pr.flat_rest([F(c3, SLOT)], SLOT - timedelta(seconds=30)) == pr.POLL_FLAT_S
    assert pr.flat_rest([F(c3, SLOT), F(c5, None)], SLOT + timedelta(seconds=1)) == pr.POLL_FLAT_S   # due now or past
