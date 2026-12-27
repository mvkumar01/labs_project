"""Strategy slots for CRUDEOILM Combo: manual exit, capital share and the configure rules (one crude per account)."""
from datetime import timedelta

from live import crudem_live_runner as r
from live import live_service as svc
from live import strategy_slots as slots
from tests.test_crudem_live import (CID, NOW, RULE_LONG, USER, Broker, conn, cycle, fires, go,  # noqa: F401
                                    open_position, later)
from tests.test_strategy_slots_web import BASE, CSRF, H, client  # noqa: F401
import pytest


@pytest.fixture(autouse=True)
def pinned_clock(monkeypatch):
    """The runner rechecks an entry's window on the wall clock; these tests live on NOW."""
    monkeypatch.setattr(r, "now_ist", lambda: NOW)


def test_manual_exit_cancels_the_stop_then_closes(conn):
    b = Broker()
    open_position(conn, b)
    assert slots.request_manual_exit(USER, CID, conn) == svc.get_trade_state(USER, CID, conn)["symbol"]
    s = cycle(conn, b, later(2))                  # cancels the resting stop first, sends no exit yet
    assert len(b.cancels) == 1 and [o[0] for o in b.orders] == ["entry", "stop"]
    s = cycle(conn, b, later(4))                  # stop seen dead: exits
    assert s["position"] is None and [o[0] for o in b.orders] == ["entry", "stop", "exit"]
    assert conn.execute("SELECT reason FROM live_trades").fetchone()[0].startswith("manual_exit")


def test_a_manual_exit_for_an_earlier_position_is_ignored(conn):
    b = Broker()
    open_position(conn, b)
    svc.set_config(USER, CID, slots.MANUAL_EXIT_KEY, "2026-11-03T09:00:00+05:30", conn)
    s = cycle(conn, b, later(2))
    assert s["position"] is not None and not b.cancels


def test_capital_share_gates_the_margin(conn, monkeypatch):
    fires(monkeypatch, RULE_LONG)
    svc.set_config(USER, CID, slots.PCT_KEY, "20", conn)     # 20% of 100,000 < 30,000 margin
    b = Broker()
    go(conn, b, NOW)
    assert not b.orders
    assert conn.execute("SELECT outcome FROM live_crudem_decisions").fetchone()[0] == "no_funds"
    r._runtime.clear()
    svc.set_config(USER, CID, slots.PCT_KEY, "40", conn)     # 40,000 covers it
    go(conn, b, NOW + timedelta(minutes=1))
    assert [o[0] for o in b.orders][:1] == ["entry"]


def _configure(c, strategy):
    return c.post("/live/configure", data={"csrf_token": CSRF, "lots": "1", "daily_loss_cap": "5000",
                                            "strategy": strategy})


def test_crude_can_be_one_of_several_strategies_once(client):
    crude = client.post("/live/slots/add", json={"name": "crude"}, headers=H).json["slot"]
    assert _configure(client, "crudem_combo_v1").status_code == 302
    assert svc.get_config("slot-user", crude, "strategy_version") == "crudem_combo_v1"
    client.post("/live/slots/add", json={"name": "crude2"}, headers=H)
    assert b"already a strategy on this account" in _configure(client, "crudem_combo_v1").data
    assert b"already a strategy on this account" in _configure(client, "crudem_trailing_v1").data
    assert b"Gold runs one strategy per account" in _configure(client, "gold_cci_v2").data


def test_trailing_preset_saves_without_arming(client):
    crude = client.post("/live/slots/add", json={"name": "trail"}, headers=H).json["slot"]
    assert _configure(client, "crudem_trailing_v1").status_code == 302
    assert svc.get_config("slot-user", crude, "strategy_version") == "crudem_trailing_v1"
    assert svc.get_config("slot-user", crude, "decision_engine") == "crudem_combo"
    assert svc.get_mode("slot-user", crude) == "DISARMED"
