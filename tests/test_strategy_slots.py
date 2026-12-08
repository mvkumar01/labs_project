"""Strategy slots, step 1: slot ids, the account resolver, the slot list, and the account lookups a slot resolves
to its broker connection (live/strategy_slots.py). A plain conn_id behaves exactly as before."""
import contextlib

import pytest

from live import control_plane as cp
from live import live_service as svc
from live import strategy_slots as slots
from storage import live_db

USER, BASE = "u1", "c0ffee:angel"
OMEGA = BASE + "#omega"


@pytest.fixture
def db(monkeypatch, tmp_path):
    monkeypatch.setattr(live_db, "LIVE_DB_PATH", tmp_path / "live.db")
    from cryptography.fernet import Fernet
    monkeypatch.setenv("LABS_CRED_KEY", Fernet.generate_key().decode())
    svc.ensure_schema()
    with contextlib.closing(live_db.get_live_conn()) as c, c:
        c.execute("INSERT OR IGNORE INTO live_users(user_id, username, passcode_hash, created_at) "
                  "VALUES (?, 'u', 'x', '2026-12-08')", (USER,))
    svc.upsert_connection(USER, BASE, "angel", account_label="A", account_ref="ACC1", status="connected")
    return tmp_path


def test_ids_and_resolver():
    assert slots.base_conn(BASE) == BASE and slots.slot_name(BASE) is None and not slots.is_slot(BASE)
    assert slots.slot_id(BASE, "omega") == OMEGA and slots.slot_id(BASE, None) == BASE
    assert slots.base_conn(OMEGA) == BASE and slots.slot_name(OMEGA) == "omega" and slots.is_slot(OMEGA)
    for bad in ("", "Omega", "a b", "x#y", "_lead", "a" * 33):
        if bad:
            with pytest.raises(slots.SlotError):
                slots.slot_id(BASE, bad)
    with pytest.raises(slots.SlotError):
        slots.slot_id(OMEGA, "v5")


def test_family_sql_matches_connection_and_its_slots_only(db):
    with contextlib.closing(live_db.get_live_conn()) as c, c:
        for cid in (BASE, OMEGA, BASE + "#v5_guard", "c0ffee:angelx", "other:angel#omega"):
            c.execute("INSERT INTO live_orders(idem_key, user_id, conn_id, dry_run) VALUES (?, ?, ?, 1)",
                      ("k" + cid, USER, cid))
        got = {r[0] for r in c.execute("SELECT conn_id FROM live_orders WHERE " + slots.family_sql(),
                                       slots.family_args(OMEGA))}
    assert got == {BASE, OMEGA, BASE + "#v5_guard"}


def test_slot_list_add_remove(db):
    assert slots.list_slots(USER, BASE) == [BASE]
    assert slots.add_slot(USER, BASE, "omega") == OMEGA
    slots.add_slot(USER, OMEGA, "v5_guard")
    slots.add_slot(USER, BASE, "omega")                          # again: no-op
    assert slots.list_slots(USER, OMEGA) == [BASE, OMEGA, BASE + "#v5_guard"]
    with pytest.raises(slots.SlotError):
        slots.add_slot(USER, "missing:angel", "omega")
    with pytest.raises(slots.SlotError):
        slots.remove_slot(USER, BASE)
    svc.set_config(USER, OMEGA, "mode", "LIVE_ARMED")
    with pytest.raises(slots.SlotError, match="Disarm"):
        slots.remove_slot(USER, OMEGA)
    svc.set_config(USER, OMEGA, "mode", "DISARMED")
    slots.remove_slot(USER, OMEGA)
    assert slots.list_slots(USER, BASE) == [BASE, BASE + "#v5_guard"]


def test_slot_reads_its_accounts_connection_credentials_and_funds(db):
    svc.store_credentials(USER, BASE, "angel", {"api_key": "k", "client_code": "c"})
    assert svc.get_connection(USER, OMEGA)["account_ref"] == "ACC1"
    assert svc.load_credentials(USER, OMEGA) == svc.load_credentials(USER, BASE) != {}
    svc.update_connection_funds(USER, OMEGA, 123456.0)
    assert svc.get_connection(USER, BASE)["funds_available"] == 123456.0
    svc.set_connection_status(USER, OMEGA, "disconnected")
    assert svc.get_connection(USER, BASE)["status"] == "disconnected"
    assert not svc.account_ref_claimed_by_other(USER, OMEGA, "ACC1")


def test_slot_settings_and_position_stay_its_own(db):
    svc.set_config(USER, BASE, "strategy_version", "nifty_omega")
    svc.set_config(USER, OMEGA, "strategy_version", "proposer_nifty_scalper_v5_guard")
    assert svc.get_config(USER, BASE, "strategy_version") == "nifty_omega"
    assert svc.get_config(USER, OMEGA, "strategy_version") == "proposer_nifty_scalper_v5_guard"


def test_slot_route_and_idle_check_use_the_account(db):
    with contextlib.closing(live_db.get_live_conn()) as c:
        with pytest.raises(cp.ControlError, match="No order proxy"):
            cp.resolve_route(c, USER, OMEGA)                     # found the connection, no route assigned
        cp.require_idle(c, USER, OMEGA)                          # the account exists: no "Connection not found"
        with pytest.raises(cp.ControlError, match="Connection not found"):
            cp.require_idle(c, USER, "missing:angel#omega")
