"""Strategy slots, step 4: the status page's strategies card and its routes (labs/ui/live_routes.py)."""
from __future__ import annotations

from pathlib import Path

import pytest
from flask import Flask

from labs.ui import live_routes
from labs.ui.live_routes import live_bp
from live import live_service as svc
from live import strategy_slots as slots
from live.auth_gate import register_auth_gate
import storage.live_db as live_db

USER = "slot-user"
BASE = f"{USER}:angel"
CSRF = "test-csrf-token"
H = {"X-CSRF-Token": CSRF}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(live_db, "LIVE_DB_PATH", tmp_path / "live.db")
    live_db.init_live_db()
    svc.upsert_connection(USER, BASE, broker="angel", account_label="Slots test", account_ref="angel:slots",
                          status="connected")
    svc.set_selected_broker(USER, "angel")
    svc.set_config(USER, BASE, "decision_engine", "nifty_omega")
    svc.set_config(USER, BASE, "strategy_version", "nifty_omega")
    monkeypatch.setattr(live_routes, "_refresh_broker_funds", lambda *a, **k: True)
    root = Path(__file__).resolve().parents[1]
    app = Flask(__name__, template_folder=str(root / "templates"), static_folder=str(root / "static"))
    app.secret_key = "test-secret"
    register_auth_gate(app)
    app.register_blueprint(live_bp)
    c = app.test_client()
    with c.session_transaction() as s:
        s["user_id"], s["live_broker"], s["live_csrf"] = USER, "angel", CSRF
    return c


def _open(conn_id, symbol="NIFTY15DEC2625850CE", qty=130):
    st = svc.get_trade_state(USER, conn_id)
    st.update(position="OPEN", side="CALL", symbol=symbol, qty=qty, entry_price=300.0,
              entry_time="2026-12-08T04:16:29+00:00", virtual=0)
    svc.save_trade_state(USER, conn_id, st)


def test_add_select_configure_and_status(client):
    r = client.post("/live/slots/add", json={"name": "v5"}, headers=H)
    assert r.status_code == 200 and r.json["slot"] == BASE + "#v5"
    sid = r.json["slot"]
    # a new strategy is selected, not set up, and cannot be armed
    assert svc.get_mode(USER, sid) == "DISARMED"
    assert client.post("/live/arm_dry_run", headers=H).status_code == 409
    s = client.get("/live/status").json
    assert s["slot"] == sid and [x["name"] for x in s["slots"]] == ["main", "v5"]
    assert [x["strategy"] for x in s["slots"]][1] == "Not set up" and s["account"]["several"]
    # configuring it sets only this strategy, without a broker-wide flat check
    r = client.post("/live/configure", data={"csrf_token": CSRF, "lots": "1", "daily_loss_cap": "5000",
                                              "strategy": "nifty_scalper_v5_guard"})
    assert r.status_code == 302
    assert svc.get_config(USER, sid, "strategy_version") == "proposer_nifty_scalper_v5_guard"
    assert svc.get_config(USER, BASE, "strategy_version") == "nifty_omega"
    assert client.post("/live/arm_dry_run", headers=H).json["mode"] == "DRY_RUN"
    assert svc.get_mode(USER, sid) == "DRY_RUN" and svc.get_mode(USER, BASE) == "DISARMED"
    # select the main strategy back: controls act on it
    assert client.post("/live/slots/select", json={"slot": BASE}, headers=H).json["ok"]
    assert client.get("/live/status").json["slot"] == BASE
    assert client.post("/live/slots/select", json={"slot": "other:angel#x"}, headers=H).status_code == 409


def test_changing_a_strategy_needs_it_idle(client):
    sid = client.post("/live/slots/add", json={"name": "v5"}, headers=H).json["slot"]
    client.post("/live/configure", data={"csrf_token": CSRF, "lots": "1", "daily_loss_cap": "5000",
                                         "strategy": "nifty_scalper_v5_guard"})
    svc.set_config(USER, sid, "mode", "DRY_RUN")
    r = client.post("/live/configure", data={"csrf_token": CSRF, "lots": "1", "daily_loss_cap": "5000",
                                             "strategy": "oi_unwind_nifty"})
    assert b"Disarm" in r.data
    assert svc.get_config(USER, sid, "strategy_version") == "proposer_nifty_scalper_v5_guard"


def test_settings_priority_pct_and_account_cap(client):
    sid = client.post("/live/slots/add", json={"name": "v5"}, headers=H).json["slot"]
    ok = client.post("/live/slots/settings", headers=H, json={
        "slots": {BASE: {"priority": 2, "capital_pct": 60}, sid: {"priority": 1, "capital_pct": 40}},
        "account_loss_cap": 15000})
    assert ok.json["ok"]
    assert (slots.priority(USER, sid), slots.priority(USER, BASE)) == (1, 2)
    assert (slots.capital_pct(USER, BASE), slots.capital_pct(USER, sid)) == (60.0, 40.0)
    assert client.get("/live/status").json["account"]["loss_cap"] == 15000
    over = client.post("/live/slots/settings", headers=H, json={"slots": {sid: {"priority": 1, "capital_pct": 41}}})
    assert over.status_code == 409 and "100%" in over.json["error"]
    tie = client.post("/live/slots/settings", headers=H, json={"slots": {sid: {"priority": 2, "capital_pct": 40}}})
    assert tie.status_code == 409
    foreign = client.post("/live/slots/settings", headers=H, json={"slots": {"x:angel#y": {"priority": 3}}})
    assert foreign.status_code == 409


def test_manual_exit_one_strategy_and_exit_all(client):
    sid = client.post("/live/slots/add", json={"name": "v5"}, headers=H).json["slot"]
    client.post("/live/configure", data={"csrf_token": CSRF, "lots": "1", "daily_loss_cap": "5000",
                                         "strategy": "nifty_scalper_v5_guard"})
    assert client.post("/live/slots/exit", json={"slot": sid}, headers=H).status_code == 409   # nothing open
    _open(sid)
    assert client.post("/live/slots/exit", json={"slot": sid}, headers=H).json["symbol"] == "NIFTY15DEC2625850CE"
    st = svc.get_trade_state(USER, sid)
    assert slots.manual_exit_requested(USER, sid, st)
    assert not slots.manual_exit_requested(USER, BASE, svc.get_trade_state(USER, BASE))
    row = next(x for x in client.get("/live/status").json["slots"] if x["id"] == sid)
    assert row["exit_pending"] and not row["can_exit"] is False
    # a later position is not closed by the old request
    st["entry_time"] = "2026-12-08T05:00:00+00:00"
    svc.save_trade_state(USER, sid, st)
    assert not slots.manual_exit_requested(USER, sid, svc.get_trade_state(USER, sid))
    _open(BASE, "NIFTY15DEC2625850PE", 65)
    r = client.post("/live/slots/exit_all", json={}, headers=H).json
    assert sorted(r["asked"]) == ["NIFTY15DEC2625850CE", "NIFTY15DEC2625850PE"] and r["skipped"] == []


def test_account_kill_and_remove(client):
    sid = client.post("/live/slots/add", json={"name": "v5"}, headers=H).json["slot"]
    client.post("/live/slots/account_kill", json={}, headers=H)
    assert svc.is_kill_switch_on(USER, sid) and svc.is_kill_switch_on(USER, BASE)
    client.post("/live/slots/account_resume", json={}, headers=H)
    assert not svc.is_kill_switch_on(USER, sid)
    assert client.post("/live/slots/remove", json={"slot": BASE}, headers=H).status_code == 409
    assert client.post("/live/slots/remove", json={"slot": sid}, headers=H).json["ok"]
    assert slots.list_slots(USER, BASE) == [BASE] and client.get("/live/status").json["slot"] == BASE


def test_dashboard_renders_the_strategies_card(client):
    client.post("/live/slots/add", json={"name": "v5"}, headers=H)
    page = client.get("/live/").data
    assert b"Strategies on this account" in page and b"SELECTED STRATEGY" in page


def test_readiness_follows_the_selected_strategy(client, monkeypatch):
    from labs.ui import live_admin_routes
    seen = []
    monkeypatch.setattr(live_admin_routes, "readiness", lambda u, c: seen.append(c) or {"ready": False, "checks": []})
    sid = client.post("/live/slots/add", json={"name": "v5"}, headers=H).json["slot"]
    urls = [r.rule for r in client.application.url_map.iter_rules() if "readiness" in r.rule]
    client.get(urls[0])
    assert seen == [sid]


# ── group arm / disarm, names on the page, adding a strategy by choosing it ──────────────────────────────────
from live import live_executor as ex


def _pass_live_checks(monkeypatch, fail=None):
    from labs.ui import live_admin_routes
    monkeypatch.setattr(live_admin_routes, "readiness", lambda u, c: (
        {"ready": False, "checks": [{"name": "static_order_proxy", "detail": "no route", "passed": False}]}
        if c == fail else {"ready": True, "checks": []}))
    monkeypatch.setattr(ex, "evaluate_all", lambda *a, **k: [])


def test_add_by_preset_names_rows_by_strategy(client):
    r = client.post("/live/slots/add", json={"preset": "nifty_scalper_v5_guard"}, headers=H).json
    assert r["slot"] == BASE + "#nifty_scalper_v5_guard" and "preset=nifty_scalper_v5_guard" in r["configure"]
    page = client.get(r["configure"]).data
    assert b'value="nifty_scalper_v5_guard" selected' in page
    again = client.post("/live/slots/add", json={"preset": "nifty_scalper_v5_guard"}, headers=H).json
    assert again["slot"] == BASE + "#nifty_scalper_v5_guard_2"
    shown = [x["display"] for x in client.get("/live/status").json["slots"]]
    assert shown == ["Nifty Omega V2", "New strategy (not set up)", "New strategy (not set up) (2)"]
    assert client.post("/live/slots/add", json={"preset": "no_such"}, headers=H).status_code == 409


def test_group_arm_live_dry_and_disarm(client, monkeypatch):
    _pass_live_checks(monkeypatch)
    v5 = client.post("/live/slots/add", json={"preset": "nifty_scalper_v5_guard"}, headers=H).json["slot"]
    client.post("/live/configure", data={"csrf_token": CSRF, "lots": "1", "daily_loss_cap": "5000",
                                         "strategy": "nifty_scalper_v5_guard"})
    new = client.post("/live/slots/add", json={"preset": "oi_unwind_nifty"}, headers=H).json["slot"]
    r = client.post("/live/slots/bulk", headers=H, json={"action": "live", "slots": [BASE, v5, new]}).json
    got = {x["slot"]: (x["ok"], x.get("mode")) for x in r["results"]}
    assert got[BASE] == (True, "LIVE_ARMED") and got[v5] == (True, "LIVE_ARMED")
    assert got[new][0] is False and not r["ok"]                     # not set up: skipped, the others armed
    assert svc.get_mode(USER, new) == "DISARMED"
    r = client.post("/live/slots/bulk", headers=H, json={"action": "disarm", "slots": [BASE, v5]}).json
    assert r["ok"] and svc.get_mode(USER, BASE) == svc.get_mode(USER, v5) == "DISARMED"
    r = client.post("/live/slots/bulk", headers=H, json={"action": "dry", "slots": [v5]}).json
    assert r["ok"] and svc.get_mode(USER, v5) == "DRY_RUN" and svc.get_mode(USER, BASE) == "DISARMED"


def test_group_arm_reports_a_failed_check_and_arms_the_rest(client, monkeypatch):
    v5 = client.post("/live/slots/add", json={"preset": "nifty_scalper_v5_guard"}, headers=H).json["slot"]
    client.post("/live/configure", data={"csrf_token": CSRF, "lots": "1", "daily_loss_cap": "5000",
                                         "strategy": "nifty_scalper_v5_guard"})
    _pass_live_checks(monkeypatch, fail=BASE)
    r = client.post("/live/slots/bulk", headers=H, json={"action": "live", "slots": [BASE, v5]}).json
    by = {x["slot"]: x for x in r["results"]}
    assert not by[BASE]["ok"] and "static_order_proxy" in by[BASE]["error"] and by[BASE]["mode"] == "DRY_RUN"
    assert by[v5]["ok"] and by[v5]["mode"] == "LIVE_ARMED"


def test_group_refuses_foreign_or_empty(client):
    assert client.post("/live/slots/bulk", headers=H, json={"action": "live", "slots": []}).status_code == 409
    assert client.post("/live/slots/bulk", headers=H,
                       json={"action": "live", "slots": ["other:angel#x"]}).status_code == 409
    assert client.post("/live/slots/bulk", headers=H, json={"action": "sell", "slots": [BASE]}).status_code == 409


def test_single_arm_still_works(client, monkeypatch):
    _pass_live_checks(monkeypatch)
    assert client.post("/live/arm_dry_run", headers=H).json["mode"] == "DRY_RUN"
    assert client.post("/live/arm", headers=H).json["mode"] == "LIVE_ARMED"


def test_hand_close_notes_resume_and_exit_price(client):
    from live import hand_close as hc
    _open(BASE)
    s = client.get("/live/status").json["slots"][0]["hand_close"]
    assert "2026-12-08" in s["note"] and not s["paused"]
    svc.reset_trade_state(USER, BASE)
    svc.set_config(USER, BASE, hc.PAUSE_KEY, svc.today_ist_iso())
    svc.set_config(USER, BASE, hc.UNPRICED_KEY, '[{"id":"a1","symbol":"NIFTY15DEC2625850CE","side":"CALL","qty":65,'
                   '"entry_price":300.0,"entry_time":"2026-01-06T04:16:29+00:00","strategy":"nifty_omega"}]')
    s = client.get("/live/status").json["slots"][0]["hand_close"]
    assert s["paused"] and s["unpriced"][0]["id"] == "a1"
    assert client.post("/live/slots/trade_again", json={"slot": BASE}).status_code in (400, 403)      # needs the token
    assert client.post("/live/slots/trade_again", json={"slot": BASE}, headers=H).json["ok"]
    assert client.post("/live/slots/exit_price", json={"slot": BASE, "id": "a1", "price": "x", "when": "2026-01-06T12:00"},
                       headers=H).status_code == 409
    assert client.post("/live/slots/exit_price", json={"slot": BASE, "id": "a1", "price": "310", "when": "2026-01-06T12:00"},
                       headers=H).json["ok"]
    s = client.get("/live/status").json["slots"][0]["hand_close"]
    assert s == {"note": "", "paused": False, "unpriced": []}
    assert client.post("/live/slots/trade_again", json={"slot": "other:angel"}, headers=H).status_code == 409
