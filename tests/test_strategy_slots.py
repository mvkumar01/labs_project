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


# ── Step 2: runners enrol slots, one broker session per account, a slot's own view of the position ─────────────
from live import live_runner as lr
from live.brokers.base import Position


class FakeAdapter:
    logins = 0

    def __init__(self, *, user_id, conn_id, creds):
        self.user_id, self.conn_id, self._creds = user_id, conn_id, creds
        self._read_cache, self._token_cache, self.rows = {}, {}, []

    def connect(self):
        FakeAdapter.logins += 1

    def is_connected(self):
        return True

    def account_ref(self):
        return "ACC1"

    def available_funds(self):
        return 500000.0

    def net_positions(self):
        return list(self.rows)

    def get_position(self):
        return self.rows[0] if self.rows else Position(None, 0, None)


def _open(conn_id, symbol, qty):
    st = svc.get_trade_state(USER, conn_id)
    st.update(position="OPEN", side="CALL", symbol=symbol, qty=qty, entry_price=100.0,
              entry_time="2026-12-08T04:16:29+00:00", virtual=0)
    svc.save_trade_state(USER, conn_id, st)


def test_runner_lists_enrol_armed_slots(db):
    slots.add_slot(USER, BASE, "omega")
    slots.add_slot(USER, BASE, "v5_guard")
    svc.set_config(USER, BASE, "mode", "LIVE_ARMED")
    svc.set_config(USER, OMEGA, "mode", "DRY_RUN")
    assert sorted(svc.runner_connections()) == sorted([(USER, BASE), (USER, OMEGA)])
    _open(BASE + "#v5_guard", "NIFTY15DEC2625850CE", 130)       # disarmed but holding a real position: still listed
    assert (USER, BASE + "#v5_guard") in svc.runner_connections()
    assert set(svc.readiness_connections()) >= {(USER, BASE), (USER, OMEGA), (USER, BASE + "#v5_guard")}


def test_plain_connection_keeps_its_adapter_unchanged(db):
    adapters = {}
    a = lr._ensure_connected_adapter(USER, BASE, adapters=adapters, adapter_factory=FakeAdapter)
    assert type(a) is FakeAdapter and a.conn_id == BASE and adapters == {BASE: a}


def test_slots_share_one_login_and_carry_their_own_id(db):
    slots.add_slot(USER, BASE, "omega")
    FakeAdapter.logins, adapters = 0, {}
    a0 = lr._ensure_connected_adapter(USER, BASE, adapters=adapters, adapter_factory=FakeAdapter)
    a1 = lr._ensure_connected_adapter(USER, OMEGA, adapters=adapters, adapter_factory=FakeAdapter)
    assert FakeAdapter.logins == 1
    assert (a0.conn_id, a1.conn_id) == (BASE, OMEGA) and a0._slot_account is a1._slot_account is adapters[BASE]
    assert lr._ensure_connected_adapter(USER, OMEGA, adapters=adapters, adapter_factory=FakeAdapter) is a1
    rows = svc.list_user_connections(USER)
    assert [r["conn_id"] for r in rows] == [BASE]                # no broker-connection row for a slot


def test_slot_sees_only_its_share_of_the_broker_position(db):
    slots.add_slot(USER, BASE, "omega")
    adapters = {}
    acct = lr._ensure_connected_adapter(USER, BASE, adapters=adapters, adapter_factory=FakeAdapter)._slot_account
    v0 = lr._ensure_connected_adapter(USER, BASE, adapters=adapters, adapter_factory=FakeAdapter)
    v1 = lr._ensure_connected_adapter(USER, OMEGA, adapters=adapters, adapter_factory=FakeAdapter)
    ce, pe = "NIFTY15DEC2625850CE", "NIFTY15DEC2625850PE"
    # both slots in the same option: the broker shows the sum, each slot its own lots
    acct.rows[:] = [Position(ce, 325, "CALL")]
    _open(BASE, ce, 130)
    _open(OMEGA, ce, 195)
    assert (v0.get_position().qty, v1.get_position().qty) == (130, 195)
    # one slot's fill not yet in its DB state: it sees what the others don't hold
    svc.reset_trade_state(USER, OMEGA)
    assert v1.get_position() == Position(ce, 195, "CALL")
    # different options: each slot sees its own contract first
    acct.rows[:] = [Position(pe, 65, "PUT"), Position(ce, 130, "CALL")]
    _open(OMEGA, pe, 65)
    assert v0.get_position() == Position(ce, 130, "CALL") and v1.get_position() == Position(pe, 65, "PUT")
    # the broker flat: every slot flat
    acct.rows[:] = []
    assert v0.get_position().qty == v1.get_position().qty == 0


# ── Step 3: capital %, priority, account loss cap and kill switch, account reconcile ─────────────────────────────
from live import live_executor as ex


def test_capital_share_of_live_free_funds(db):
    slots.add_slot(USER, BASE, "omega")
    adapters = {}
    v0 = lr._ensure_connected_adapter(USER, BASE, adapters=adapters, adapter_factory=FakeAdapter)
    v1 = lr._ensure_connected_adapter(USER, OMEGA, adapters=adapters, adapter_factory=FakeAdapter)
    assert v0.available_funds() == v1.available_funds() == 500000.0       # no share set: all of it
    svc.set_config(USER, OMEGA, slots.PCT_KEY, "30")
    assert v1.available_funds() == 150000.0 and v0.available_funds() == 500000.0
    slots.validate_pcts(USER, BASE, {BASE: 70})
    with pytest.raises(slots.SlotError, match="over 100%"):
        slots.validate_pcts(USER, BASE, {BASE: 71})


def test_priority_order_and_turns(db):
    slots.add_slot(USER, BASE, "omega")
    assert (slots.priority(USER, BASE), slots.priority(USER, OMEGA)) == (1, 2)
    svc.set_config(USER, OMEGA, slots.PRIORITY_KEY, "1")
    svc.set_config(USER, BASE, slots.PRIORITY_KEY, "2")
    t = [1000.0]
    naps = []

    def sleep(s):
        naps.append(s)
        t[0] += s
        if len(naps) == 4:                       # the higher slot's order comes back: its turn is released
            slots.release_entry_turn(USER, OMEGA)

    clock = lambda: t[0]
    # the top-priority slot never waits
    assert slots.claim_entry_turn(USER, OMEGA, sleep=sleep, clock=clock) == 0.0 and naps == []
    # the lower slot waits while the higher one's entry is in flight, then goes
    waited = slots.claim_entry_turn(USER, BASE, sleep=sleep, clock=clock)
    assert waited == pytest.approx(slots.GRACE_S + 3 * slots.POLL_S)
    slots.release_entry_turn(USER, BASE)
    # nothing in flight above: only the short grace
    naps.clear()
    assert slots.claim_entry_turn(USER, BASE, sleep=sleep, clock=clock) == slots.GRACE_S
    slots.release_entry_turn(USER, BASE)
    # a stuck mark expires, and the wait is capped
    svc.set_config(USER, OMEGA, slots.INTENT_KEY, f"{t[0] - slots.INTENT_TTL_S - 1:.3f}")
    assert slots.claim_entry_turn(USER, BASE, sleep=lambda s: t.__setitem__(0, t[0] + s), clock=clock) == slots.GRACE_S
    svc.set_config(USER, OMEGA, slots.INTENT_KEY, f"{t[0]:.3f}")
    assert slots.claim_entry_turn(USER, BASE, sleep=lambda s: None, clock=clock) >= slots.WAIT_MAX_S
    # dry runs and single-strategy accounts never wait or mark
    assert slots.claim_entry_turn(USER, BASE, dry_run=True, sleep=sleep, clock=clock) == 0.0


def test_single_strategy_account_never_marks_a_turn(db):
    assert slots.claim_entry_turn(USER, BASE, sleep=lambda s: 1 / 0) == 0.0
    assert svc.get_config(USER, BASE, slots.INTENT_KEY) in (None, "")


def test_account_loss_cap_and_kill_switch(db):
    slots.add_slot(USER, BASE, "omega")
    day = svc.today_ist_iso()
    with contextlib.closing(live_db.get_live_conn()) as c, c:
        for cid, pnl in ((BASE, -6000.0), (OMEGA, -5000.0)):
            c.execute("INSERT INTO live_day_pnl(trade_date, user_id, conn_id, realized_pnl, trade_count, halted) "
                      "VALUES (?, ?, ?, ?, 1, 0)", (day, USER, cid, pnl))
    svc.set_config(USER, BASE, "daily_loss_cap", "20000")
    svc.set_config(USER, OMEGA, "daily_loss_cap", "20000")
    assert slots.account_loss_ok(USER, OMEGA) and lr.check_daily_loss(USER, OMEGA, dry_run=False)
    svc.set_config(USER, BASE, slots.ACCOUNT_LOSS_KEY, "10000")
    assert not slots.account_loss_ok(USER, OMEGA) and not slots.account_loss_ok(USER, BASE)
    assert not lr.check_daily_loss(USER, OMEGA, dry_run=False)
    assert not ex.gate_daily_loss_ok(None, USER, OMEGA).passed
    # the account's kill switch stops every slot; a strategy's own stops only that strategy
    svc.set_config(USER, OMEGA, "kill_switch", "1")
    assert svc.is_kill_switch_on(USER, OMEGA) and not svc.is_kill_switch_on(USER, BASE)
    svc.set_config(USER, OMEGA, "kill_switch", "0")
    svc.set_config(USER, BASE, "kill_switch", "1")
    assert svc.is_kill_switch_on(USER, BASE) and not svc.is_kill_switch_on(USER, OMEGA)
    svc.set_config(USER, BASE, "kill_switch", "0")
    svc.set_config(USER, BASE, slots.ACCOUNT_KILL_KEY, "1")
    assert svc.is_kill_switch_on(USER, OMEGA) and svc.is_kill_switch_on(USER, BASE)


def test_account_reconcile_lists_only_differences(db):
    slots.add_slot(USER, BASE, "omega")
    acct = FakeAdapter(user_id=USER, conn_id=BASE, creds={})
    ce, pe = "NIFTY15DEC2625850CE", "NIFTY15DEC2625850PE"
    acct.rows = [Position(ce, 325, "CALL"), Position(pe, 65, "PUT")]
    _open(BASE, ce, 130)
    _open(OMEGA, ce, 195)
    assert slots.account_mismatches(acct, USER, BASE) == [{"symbol": pe, "broker_qty": 65, "slots_qty": 0}]
