"""The paper loop rests finished books and still gives every book a round on the complete day."""
from datetime import datetime, timedelta

import pytest

import pa_paper_tracker_loop as loop
from labs.engine import proposer_px_tracker as tr


def at(h, m, day=14):
    return datetime(2026, 12, day, h, m, tzinfo=loop.IST)


def test_one_final_round_once_the_days_data_has_settled():
    day = "2026-12-14"
    assert not loop._final_due(at(15, 41), None)              # housekeeping is still moving the day's quotes
    assert loop._final_due(at(15, 42), None) and loop._final_due(at(15, 59), "2026-12-11")
    assert loop._final_due(at(16, 45), None)                  # restarted after the close
    assert not loop._final_due(at(16, 5), day)                # done for today
    assert not loop._final_due(at(18, 1), None) and not loop._final_due(at(16, 0, 13), None)     # evening, Sunday


def test_the_final_round_leaves_tick_books_and_gives_alpha_books_their_window():
    from labs.engine import tick_replay
    seen = []
    live = {"sx_alpha": seen.append}
    plain = lambda day: "ran"                                 # noqa: E731
    pick = lambda name, now=at(16, 50): loop._final_runner(name, plain, now, live, tick_replay.TICK_BOOKS)  # noqa: E731
    assert pick("proposer_nifty_v4") is None and pick("proposer_v6_dt25_ivh") is None and pick("nna_twins") is None
    assert pick("proposer_v3") is plain and pick("nifty_omega") is plain
    pick("sx_alpha")("2026-12-14"); pick("sx_alpha", at(15, 43))("2026-12-14")
    assert seen == [at(15, 44), at(15, 43)]


@pytest.mark.parametrize("module", ["bn_alpha_tracker", "sx_alpha_tracker", "nna_tracker", "oi_unwind_tracker",
                                    "bn_selective_tracker"])
def test_alpha_books_take_a_clock(module):
    import importlib
    import inspect
    entry = "run_day" if module == "bn_selective_tracker" else "run_live"
    assert "now" in inspect.signature(getattr(importlib.import_module(f"labs.engine.{module}"), entry)).parameters


def result(**over):
    r = dict(trade_date="2026-12-14", status="live", regime="neutral", n_trades=1, gross_rs=1.0, net_rs=1.0,
             day_banked=True, through_ts="2026-12-14T10:30", trades=[{"exit_ts": "2026-12-14T10:19:41"}])
    return {**r, **over}


def test_only_a_banked_and_quiet_day_is_settled():
    assert tr._day_settled(result(), tr.PX)
    assert not tr._day_settled(result(day_banked=False), tr.PX)
    assert not tr._day_settled(result(through_ts="2026-12-14T10:25"), tr.PX)
    assert not tr._day_settled(result(trades=[{"exit_ts": "2026-12-14T09:30:00"}, {"exit_ts": None}]), tr.PX)
    assert not tr._day_settled(result(), tr.NIFTY_V3_REVERSE)


@pytest.fixture
def calls(monkeypatch):
    made = []
    monkeypatch.setattr(tr, "_settled", {})
    monkeypatch.setattr(tr, "_ensure_tables", lambda *a: None)
    monkeypatch.setattr(tr, "_book_before", lambda *a: 0.0)
    monkeypatch.setattr(tr, "_persist", lambda conn, r, book: made.append("stored"))
    monkeypatch.setattr(tr, "simulate_day", lambda day, **k: (made.append("replayed"), result())[1])
    return made


def test_a_settled_day_is_not_replayed_until_the_close(calls):
    day, now = "2026-12-14", at(10, 31)
    first = tr.run_day(day, connection=object(), now=now, book=tr.PX)
    for k in range(5):
        assert tr.run_day(day, connection=object(), now=now + timedelta(minutes=30 * k), book=tr.PX) == first
    assert calls == ["replayed", "stored"]
    tr.run_day(day, connection=object(), now=at(15, 32), book=tr.PX)      # the full day, stored as before
    assert calls == ["replayed", "stored"] * 2
    tr.run_day(day, connection=object(), now=now, book=tr.V3)             # another book has its own day
    assert len(calls) == 6
