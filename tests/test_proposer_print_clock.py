"""Print clocks: Nifty Scalper V3 prints every 3 minutes (live and paper); Pramanaa's timing is a paper book only."""
from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd
import pytest

from labs.engine import proposer_px_tracker as tr
from live import live_executor as ex
from live import live_service as svc
from live import proposer_runner as pr
from live.engine import proposer_engine as pe
from storage import live_db
from storage.live_db import init_live_db
from tests.test_configure_strategy import CONN_ID, CSRF_TOKEN, USER_ID, _set_strategy, _strategy_pair
from tests.test_configure_strategy import client  # noqa: F401  (fixture)

DAY = datetime(2026, 10, 5)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(live_db, "LIVE_DB_PATH", tmp_path / "live.db")
    monkeypatch.delenv("PROPOSER_REGIME_SOURCE", raising=False)
    init_live_db()
    pr.ensure_schema()
    pr.ensure_regime_schema()


def _feed(clock, n_today=60):
    base = DAY.replace(hour=9, minute=15)
    today = [(base + timedelta(minutes=i), 74000.0 + 3 * i) for i in range(n_today)]
    prior = [(datetime(2026, 10, 1, 14, 0) + timedelta(minutes=i), 74000.0) for i in range(80)]
    bars = lambda day: today if day == base.date() else (prior if day.isoformat() == "2026-10-01" else [])  # noqa: E731
    return pr.PredictorFeed(bars_fn=bars, chain_fn=lambda d: pd.DataFrame(), open_fn=lambda d: None, clock=clock)


def test_v3_is_v1_on_a_3_minute_clock_on_nifty():
    v1, v3 = pe.STRATEGY_VERSION_NIFTY_SCALPER_V1, pe.STRATEGY_VERSION_NIFTY_SCALPER_V3
    assert pe.params_for(v3) == pe.params_for(v1)
    assert pe.params_for(v3, 0.02) == pe.params_for(v1, 0.02)              # the day target is editable
    assert v3 in pe.KNOWN_VERSIONS and v3 in pe.DAY_TARGET_VERSIONS and ex.is_proposer_strategy(v3)
    assert pr.instrument_for(v3) is pr.NIFTY_I
    assert pr.print_clock_for(v3) == pr.PRINT_CLOCK_3MIN
    assert pr.print_clock_for(v1) == pr.print_clock_for("proposer_dt35_v5") == pr.PRINT_CLOCK_5MIN


def test_3_minute_feed_prints_on_fixed_slots_in_its_own_table(db):
    feed, five = _feed(pr.PRINT_CLOCK_3MIN), _feed(pr.PRINT_CLOCK_5MIN)
    at = lambda h, m, s: DAY.replace(hour=h, minute=m, second=s)  # noqa: E731
    assert feed.step(at(9, 17, 0)) is None and feed.regime is None        # the broker's 09:15 candle is not served yet
    assert feed.step(at(9, 20, 0)) is None and feed.regime is not None    # settled before the first slot
    assert feed.step(at(9, 22, 24)) is None
    p = feed.step(at(9, 22, 26))
    assert p and p["x5_asof"] == "2026-10-05T09:22:26"
    assert feed.next_due == at(9, 25, 25)                                 # the slot, not 180 s after the print
    assert feed.step(at(9, 25, 24)) is None
    assert feed.step(at(9, 25, 53))                                       # a slow cycle prints late once ...
    assert feed.next_due == at(9, 28, 25)                                 # ... and the next print is back on its slot
    assert feed.step(at(9, 33, 0)) and feed.next_due == at(9, 34, 25)     # a stall past a slot: one print, not two
    assert five.step(at(9, 22, 7)) and five.next_due == at(9, 27, 7)      # the 5-minute clock is unchanged
    assert len(pr.prints_today("2026-10-05", table=pr.PRINTS_TABLE[pr.PRINT_CLOCK_3MIN])) == 3
    assert len(pr.prints_today("2026-10-05")) == 1


def test_fixed_slots_are_the_paper_books_print_times(db):
    feed, live = _feed(pr.PRINT_CLOCK_3MIN), []
    now = DAY.replace(hour=9, minute=16, second=0)
    while now < DAY.replace(hour=10, minute=14):
        p = feed.step(now)
        if p:
            live.append(p["x5_asof"][11:])
        now += timedelta(seconds=1)
    base = DAY.replace(hour=9, minute=15)
    today = [(base + timedelta(minutes=i), 74000.0 + 3 * i) for i in range(60)]
    prior = [(datetime(2026, 10, 1, 14, 0) + timedelta(minutes=i), 74000.0) for i in range(80)]
    paper, _ = tr._prints("2026-10-05", prior, today, 74000.0, {}, base + timedelta(minutes=58),
                          gap_s=tr.NIFTY_SCALPER_V5_GUARD.print_gap_s, print_lag_s=tr.NIFTY_SCALPER_V5_GUARD.print_lag_s)
    assert live == [f"{p['t']:%H:%M}:{p['sec']:02.0f}" for p in paper] and len(live) == 18


def test_a_restart_returns_to_the_slots(db):
    at = lambda m, s: DAY.replace(hour=10, minute=m, second=s)  # noqa: E731
    late = _feed(pr.PRINT_CLOCK_3MIN)
    assert late.step(at(6, 0)) is None and late.next_due == at(7, 25)     # 95 s past the 10:04:25 slot: wait
    soon = _feed(pr.PRINT_CLOCK_3MIN)
    assert soon.step(at(7, 40)) and soon.next_due == at(10, 25)           # 15 s past it: still taken
    again = _feed(pr.PRINT_CLOCK_3MIN)
    assert again.step(at(7, 55)) is None and again.next_due == at(10, 25)  # already printed before the restart
    assert again.latest["x5_asof"] == "2026-10-05T10:07:40"


def test_a_slot_waits_briefly_for_the_collectors_last_bar(db):
    at = lambda s: DAY.replace(hour=9, minute=25, second=s)  # noqa: E731
    bars = _feed(pr.PRINT_CLOCK_3MIN, n_today=9)                          # bars to 09:23: the 09:24 bar is missing
    assert bars.step(at(26)) is None and bars.step(at(39)) is None
    assert bars.step(at(40))                                              # not for ever


def test_a_slot_prints_on_time_from_the_brokers_candle(db):
    """The collector writes SENSEX 30-40 s into the minute; the print takes the broker's finished candle (the
    collector's own source) at its slot and predicts exactly what it would with the collector's bar."""
    at = lambda s: DAY.replace(hour=9, minute=25, second=s)  # noqa: E731
    asked = []
    full = _feed(pr.PRINT_CLOCK_3MIN, n_today=10)                          # the 09:24 bar is in the file
    early = _feed(pr.PRINT_CLOCK_3MIN, n_today=9)                          # ... not yet
    close_0924 = 74000.0 + 3 * 9
    early.candle_fn = lambda m: asked.append(m) or (1.0, 2.0, 0.5, close_0924)
    full.store = lambda x: None                                           # one print table: keep it for `early`
    q, p = full.step(at(25)), early.step(at(25))
    assert p and q and p["x5_asof"] == "2026-10-05T09:25:25"              # on the slot, not 15 s later
    assert asked == [DAY.replace(hour=9, minute=24)]
    assert (p["x5"], p["x5_conf"], p["probs5"]) == (q["x5"], q["x5_conf"], q["probs5"])


def test_no_broker_candle_keeps_the_wait_and_retries_once_a_second(db):
    at = lambda s: DAY.replace(hour=9, minute=25, second=s)  # noqa: E731
    asked = []
    feed = _feed(pr.PRINT_CLOCK_3MIN, n_today=9)
    feed.candle_fn = lambda m: asked.append(m) and None
    assert feed.step(at(25)) is None and feed.step(DAY.replace(hour=9, minute=25, second=25, microsecond=500000)) is None
    assert len(asked) == 1                                                 # not every cycle
    assert feed.step(at(26)) is None and len(asked) == 2
    assert feed.step(at(40))                                               # the collector's wait still ends it


def test_the_slot_chain_is_the_last_complete_snapshot_before_its_minute(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "SHARED_LIVE_DIR", tmp_path)
    d = tmp_path / "2026-10-05"
    d.mkdir()
    rows = []
    for ts, oi in (("2026-10-05 09:24:00", 100), ("2026-10-05 09:25:00", 999)):    # 09:25 is being written
        for k in (74000, 74100):
            for typ in ("CE", "PE"):
                rows.append(dict(timestamp=ts, tradingsymbol=f"SENSEX26O08{k}{typ}", strike=k, option_type=typ,
                                 expiry="26O08", ltp=10.0, oi=oi, spot=74050.0))
    pd.DataFrame(rows).to_csv(d / "SENSEX_options_1min.csv", index=False)
    monkeypatch.setattr(pr, "select_expiry_code", lambda codes, day, rule: "26O08")
    assert set(pr.option_chain(DAY.date())["oi"]) == {999}
    got = pr.option_chain(DAY.date(), before=DAY.replace(hour=9, minute=25))
    assert set(got["oi"]) == {100} and set(got["timestamp"]) == {"2026-10-05 09:24:00"}


def test_paper_books_v3_every_3_min_and_pramanaa_timing():
    base = DAY.replace(hour=9, minute=15)
    today = [(base + timedelta(minutes=i), 74000.0 + 3 * i) for i in range(60)]
    prior = [(datetime(2026, 10, 1, 14, 0) + timedelta(minutes=i), 74000.0) for i in range(80)]
    through = base + timedelta(minutes=40)
    v3, _ = tr._prints("2026-10-05", prior, today, 74000.0, {}, through, gap_s=tr.NIFTY_V3.print_gap_s)
    pc, _ = tr._prints("2026-10-05", prior, today, 74000.0, {}, through, gap_s=tr.NIFTY_V3_PCLOCK.print_gap_s,
                       forming=tr.NIFTY_V3_PCLOCK.forming)
    assert [p["t"].strftime("%H:%M") for p in v3[:4]] == ["09:22", "09:25", "09:28", "09:31"]
    assert (pc[0]["t"].strftime("%H:%M"), pc[0]["sec"]) == ("09:21", 45.0)
    assert [p["t"].strftime("%H:%M") for p in pc[:4]] == ["09:21", "09:26", "09:32", "09:37"]
    for book in (tr.NIFTY_V3, tr.NIFTY_V3_PCLOCK):
        assert book.key in tr.NIFTY_BOOKS and book.key in tr.DELTA_STRIKE_BOOKS
        assert tr.params_on("2026-10-20", book) == tr.params_on("2026-10-20", tr.NIFTY_V5)


def _post(client, strategy, day_target="1.5"):                               # noqa: F811
    return client.post("/live/configure", data={"csrf_token": CSRF_TOKEN, "lots": "1", "daily_loss_cap": "3000",
                                                "strategy": strategy, "day_target": day_target})


def test_configure_offers_nifty_scalper_v3_with_a_day_target(client):       # noqa: F811
    _set_strategy("proposer", pe.STRATEGY_VERSION_NIFTY_SCALPER_V1)
    svc.set_config(USER_ID, CONN_ID, "runner_decision_abi", ex.PROPOSER_DECISION_ABI)
    page = client.get("/live/configure").get_data(as_text=True)
    assert 'value="nifty_scalper_v3"' in page and 'name="print_clock"' not in page
    assert _post(client, "nifty_scalper_v3", "2.5").status_code == 302
    assert _strategy_pair() == ("proposer", pe.STRATEGY_VERSION_NIFTY_SCALPER_V3)
    assert svc.get_config(USER_ID, CONN_ID, "proposer_day_target_pct") == "2.5"
    svc.set_config(USER_ID, CONN_ID, "runner_decision_abi", "proposer-dt25-live-v14")
    _set_strategy("proposer", pe.STRATEGY_VERSION_NIFTY_SCALPER_V1)
    assert "restarted first" in _post(client, "nifty_scalper_v3").get_data(as_text=True)
    assert _strategy_pair() == ("proposer", pe.STRATEGY_VERSION_NIFTY_SCALPER_V1)
