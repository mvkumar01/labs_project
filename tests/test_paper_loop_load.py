"""The paper loop rests finished books and still gives every book a round on the complete day."""
from datetime import datetime, timedelta

import pytest

import pa_paper_tracker_loop as loop
from labs.engine import proposer_px_tracker as tr


def at(h, m, day=14):
    return datetime(2026, 12, day, h, m, tzinfo=loop.IST)


def test_a_last_round_runs_after_the_close_once():
    assert loop._round_due(at(15, 24), None) and loop._round_due(at(15, 40), at(15, 24))
    assert loop._round_due(at(15, 47), at(15, 24))            # begun before the data was complete: once more
    assert not loop._round_due(at(16, 5), at(15, 47))         # that one saw the whole day
    assert not loop._round_due(at(15, 58), at(15, 33))        # so did this
    assert not loop._round_due(at(15, 50), None)              # started after the close: nothing to finish
    assert not loop._round_due(at(8, 0, 15), at(15, 24))      # next morning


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
