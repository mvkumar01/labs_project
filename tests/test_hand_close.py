"""A position closed by hand in the broker's app (live/hand_close.py; Vipin 2026-12-25). SQLite in a temp folder and a
fake Angel account only: no test reaches a network, and the fake raises if anything tries to send an order."""
import contextlib
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from live import bn_selective_runner as bnr
from live import crudem_live_runner as cl
from live import hand_close as hc
from live import live_executor as ex
from live import live_runner as lr
from live import live_service as svc
from live import nifty_omega_runner as nr
from live import strategy_slots as slots
from live.brokers.angel import AngelAdapter
from live.brokers.base import Position
from storage import live_db

USER, BASE = "u1", "c0ffee:angel"
OMEGA, CRUDE, SCALP = BASE + "#2", BASE + "#3", BASE
CE = "NIFTY29DEC2625400CE"
ENTRY = "2026-12-23T03:51:38.600643+00:00"                       # 09:21:38 IST
NOW = datetime(2026, 12, 23, 14, 17, tzinfo=hc.IST)


class Account:
    """One Angel account: its position book, order book and whether they can be read."""
    def __init__(self):
        self.pos, self.orders, self.down, self.cancelled = {}, [], False, []

    def order(self, oid, symbol, side, qty, price, at, status="complete"):
        self.orders.append(dict(orderid=oid, tradingsymbol=symbol, transactiontype=side, filledshares=str(qty),
                                averageprice=price, orderstatus=status, updatetime=at))
        if status == "complete":
            self.pos[symbol] = self.pos.get(symbol, 0) + (qty if side == "BUY" else -qty)

    def account_snapshot(self):
        if self.down:
            raise RuntimeError("Angel account read failed")
        return [dict(tradingsymbol=s, netqty=str(q)) for s, q in self.pos.items()], list(self.orders)

    def net_positions(self):
        if self.down:
            raise RuntimeError("Angel position read failed")
        return [Position(s, q, "CALL") for s, q in self.pos.items() if q]


class Slot(Account):
    """The account as one strategy's runner sees it."""
    def __init__(self, account, conn_id):
        self.__dict__["_a"], self.__dict__["cid"] = account, conn_id

    def __getattr__(self, name):
        return getattr(self._a, name)

    def account_snapshot(self):
        return self._a.account_snapshot()

    def net_positions(self):
        return self._a.net_positions()

    def get_position(self):
        return slots.slot_position(self, USER, self.cid)

    def is_connected(self):
        return True

    def place_order(self, **k):
        raise AssertionError("no order may be sent")
    exit_all = place_order


@pytest.fixture
def db(monkeypatch, tmp_path):
    monkeypatch.setattr(live_db, "LIVE_DB_PATH", tmp_path / "live.db")
    svc.ensure_schema()
    svc.upsert_connection(USER, BASE, "angel", account_label="A", account_ref="ACC1", status="connected")
    slots.add_slot(USER, BASE, "2")
    slots.add_slot(USER, BASE, "3")
    for cid, v in ((OMEGA, "nifty_omega"), (CRUDE, "crudem_combo_v1"), (SCALP, "proposer_nifty_scalper_v5_guard")):
        svc.set_config(USER, cid, "strategy_version", v)
        svc.set_config(USER, cid, "mode", "LIVE_ARMED")
    hc.reset_memory()
    clock, sent = SimpleNamespace(t=1000.0), []
    monkeypatch.setattr(hc.time, "monotonic", lambda: clock.t)
    monkeypatch.setattr(hc, "check", _with_clock(hc.check, clock))
    monkeypatch.setattr(hc, "due", _with_clock(hc.due, clock))
    for m in (hc, cl, lr, bnr):
        monkeypatch.setattr(m, "notify_telegram", sent.append)
    yield SimpleNamespace(clock=clock, sent=sent)
    hc.reset_memory()


def _with_clock(fn, clock):
    return lambda *a, **k: fn(*a, **{**k, "clock": lambda: clock.t})


def hold(cid=OMEGA, qty=130, symbol=CE, entry=ENTRY, price=191.15):
    st = svc.get_trade_state(USER, cid)
    st.update(position="OPEN", side="CALL", symbol=symbol, qty=qty, entry_price=price, entry_time=entry, virtual=0,
              entry_rule="omega_ema9_21")
    svc.save_trade_state(USER, cid, st)
    return st


def state(cid=OMEGA):
    return svc.get_trade_state(USER, cid)


def rows(sql, *args):
    with contextlib.closing(live_db.get_live_conn()) as c:
        return [dict(r) for r in c.execute(sql, args)]


def trades():
    return rows("SELECT * FROM live_trades ORDER BY exit_time")


def omega(db, account, now=NOW, cycles=8, step=3.5, dry=False):
    for _ in range(cycles):
        nr.execute(USER, OMEGA, Slot(account, OMEGA), now, dry)
        db.clock.t += step


def bought(account, qty=130, oid="bot1"):
    account.order(oid, CE, "BUY", qty, 191.15, "23-Dec-2026 09:21:20")
    svc.insert_order_ledger("k" + oid, user_id=USER, conn_id=OMEGA, trade_date="2026-12-23", strategy_version="nifty_omega",
                            bar_timestamp="b", action="ENTER", side="CALL", entry_rule="r", intent_seq=0, symbol=CE, qty=qty,
                            order_type="LIMIT", limit_price=195.75, dry_run=0)
    svc.update_order_ledger("k" + oid, status="complete", broker_order_id=oid)


# ── Omega: the 23 December case ─────────────────────────────────────────────────────────────────────────────────
def test_hand_sale_is_booked_at_its_real_price_and_pauses_the_day(db):
    a = Account(); bought(a); hold()
    a.order("app1", CE, "SELL", 130, 196.55, "23-Dec-2026 14:16:30")
    omega(db, a)
    assert state()["position"] == "NONE"
    t, = trades()
    assert (t["exit_price"], t["qty"], t["reason"], t["strategy"]) == (196.55, 130, "closed_by_hand", "nifty_omega")
    assert t["exit_time"].startswith("2026-12-23T14:16:30") and t["gross_pnl"] == pytest.approx(702.0)
    day, = rows("SELECT * FROM live_day_pnl WHERE conn_id=?", OMEGA)
    assert day["trade_date"] == "2026-12-23" and day["realized_pnl"] == pytest.approx(t["net_pnl"]) and day["trade_count"] == 1
    assert hc.paused(USER, OMEGA, today="2026-12-23") and not hc.paused(USER, OMEGA, today="2026-12-24")
    copy, = rows("SELECT detail FROM live_admin_audit WHERE action='closed_by_hand'")
    assert json.loads(copy["detail"])["record"]["entry_price"] == 191.15
    assert len(db.sent) == 1 and "closed by hand at 196.55" in db.sent[0]


def test_one_read_is_not_enough_and_a_failed_read_starts_again(db):
    a = Account(); bought(a); st = hold()
    a.order("app1", CE, "SELL", 130, 196.55, "23-Dec-2026 14:16:30")
    look = lambda: hc.settle(USER, OMEGA, Slot(a, OMEGA), st, NOW)
    assert look() is None; db.clock.t += 1
    assert look() is None; db.clock.t += 3                          # too soon: not a read
    assert look() is None; db.clock.t += 4
    a.down = True
    assert look() is None; db.clock.t += 4
    a.down = False
    for _ in range(2):
        assert look() is None; db.clock.t += 4
    assert state()["position"] == "OPEN"
    assert look() == "closed"


def test_unreadable_books_never_clear_a_record(db):
    a = Account(); st = hold(); a.down = True
    for _ in range(50):
        assert hc.settle(USER, OMEGA, Slot(a, OMEGA), st, NOW + timedelta(days=1)) is None
        db.clock.t += 20
    assert state()["position"] == "OPEN" and not trades()


def test_flat_today_with_no_order_to_explain_it_is_not_booked(db):
    a = Account(); bought(a); hold()
    a.pos[CE] = 0
    omega(db, a, cycles=30)
    assert state()["position"] == "OPEN" and not trades()
    assert "no order explains it" in hc.status(USER, OMEGA, state(), NOW)["note"] and len(db.sent) == 1


def test_a_working_order_on_the_contract_waits(db):
    a = Account(); bought(a); hold()
    a.order("app1", CE, "SELL", 65, 196.0, "23-Dec-2026 14:16:30")
    a.order("app2", CE, "SELL", 0, 0, "23-Dec-2026 14:16:40", status="open")
    omega(db, a)
    assert state()["qty"] == 130 and not trades()


def test_the_bots_own_exit_is_never_taken_for_a_hand_sale(db):
    a = Account(); bought(a); hold()
    a.order("bot2", CE, "SELL", 0, 0, "23-Dec-2026 14:16:30", status="open")
    a.pos[CE] = 65                                              # its first half has filled
    look = lambda own: hc.explain(*a.account_snapshot(), contract=CE, side=1, held=130, entry_time=ENTRY, today="2026-12-23", own=own)
    assert look({"bot1", "bot2"}).kind == "busy"
    a.orders[-1].update(orderstatus="complete", filledshares="130", averageprice=200.0); a.pos[CE] = 0
    assert look({"bot1", "bot2"}).kind == "differs"


def test_one_lot_sold_by_hand_leaves_the_bot_managing_the_other(db, monkeypatch):
    a = Account(); bought(a); hold()
    a.order("app1", CE, "SELL", 65, 205.0, "23-Dec-2026 14:16:30")
    omega(db, a, cycles=3)
    assert (state()["position"], state()["qty"]) == ("OPEN", 65) and trades()[0]["qty"] == 65
    asked = []
    monkeypatch.setattr(nr.omega, "snapshots", lambda *x: asked.append(x) or {})
    monkeypatch.setattr(nr.omega, "contract_quote", lambda *x: None)
    monkeypatch.setattr(nr.omega, "decide", lambda *x, **k: ([], ""))
    omega(db, a, cycles=1)
    assert asked and state()["qty"] == 65                          # past the mismatch return: exits are watched again


def test_other_strategy_on_the_same_contract_is_not_mistaken_for_a_hand_sale(db, monkeypatch):
    monkeypatch.setattr(nr.omega, "snapshots", lambda *x: {})
    monkeypatch.setattr(nr.omega, "contract_quote", lambda *x: None)
    monkeypatch.setattr(nr.omega, "decide", lambda *x, **k: ([], ""))
    a = Account(); bought(a); hold(); hold(SCALP, 65)
    a.pos[CE] = 195
    omega(db, a, cycles=3)
    a.order("app1", CE, "SELL", 195, 200.0, "23-Dec-2026 14:16:30")   # everything sold in one order
    omega(db, a)
    assert state()["position"] == "NONE" and state(SCALP)["position"] == "OPEN"
    for _ in range(4):
        hc.settle(USER, SCALP, Slot(a, SCALP), state(SCALP), NOW); db.clock.t += 4
    assert state(SCALP)["position"] == "NONE" and [t["qty"] for t in trades()] == [130, 65]


def test_sold_more_than_held_is_reported_never_booked(db):
    a = Account(); bought(a); hold()
    a.order("app1", CE, "SELL", 195, 200.0, "23-Dec-2026 14:16:30")
    omega(db, a)
    assert state()["position"] == "OPEN" and not trades() and "-65" in db.sent[0]


def test_dry_run_rows_and_reentry_arm(db):
    a = Account(); bought(a); hold()
    svc.set_config(USER, OMEGA, "omega_reentry", json.dumps(dict(day="2026-12-23", side=1, kind="fresh", mark="x")))
    a.order("app1", CE, "SELL", 130, 196.55, "23-Dec-2026 14:16:30")
    omega(db, a)
    assert svc.get_config(USER, OMEGA, "omega_reentry") == ""


# ── a record from an earlier day ────────────────────────────────────────────────────────────────────────────────
def test_stale_record_is_cleared_then_priced_by_a_person(db):
    a = Account(); hold()
    later = datetime(2026, 12, 28, 9, 15, 5, tzinfo=hc.IST)
    assert "2026-12-23" in hc.status(USER, OMEGA, state(), later)["note"]          # visible with the runner down
    omega(db, a, now=later, cycles=8)
    assert state()["position"] == "OPEN"                            # 28 s: not yet
    omega(db, a, now=later, cycles=3)
    assert state()["position"] == "NONE" and not trades()
    s = hc.status(USER, OMEGA, state(), later)
    assert not s["paused"] and not s["note"] and s["unpriced"][0]["qty"] == 130   # it trades on Monday
    item = s["unpriced"][0]["id"]
    for price, when in (("", "2026-12-23T14:16"), ("0", "2026-12-23T14:16"), ("nan", "2026-12-23T14:16"),
                        ("196.5", "2026-12-23T09:21"), ("196.5", "2036-12-23T14:16"), ("196.5", "")):
        with pytest.raises(slots.SlotError):
            hc.give_price(USER, OMEGA, item, price, when)


def test_given_price_books_on_the_day_it_happened(db):
    svc.set_config(USER, OMEGA, hc.UNPRICED_KEY, json.dumps([dict(
        id="x1", symbol=CE, side="CALL", qty=130, entry_price=191.15, entry_time="2026-01-05T03:51:38+00:00", strategy="nifty_omega")]))
    hc.give_price(USER, OMEGA, "x1", "196.55", "2026-01-05T14:16")
    t, = trades()
    assert t["exit_time"] == "2026-01-05T14:16:00+05:30" and t["gross_pnl"] == pytest.approx(702.0)
    assert rows("SELECT trade_date FROM live_day_pnl")[0]["trade_date"] == "2026-01-05"
    assert hc.unpriced(USER, OMEGA) == []
    with pytest.raises(slots.SlotError):
        hc.give_price(USER, OMEGA, "x1", "196.55", "2026-01-05T14:16")
    assert len(trades()) == 1


def test_stale_record_still_held_at_the_broker_stays(db):
    a = Account(); hold(); a.pos[CE] = 130
    omega(db, a, now=datetime(2026, 12, 24, 9, 16, tzinfo=hc.IST), cycles=20, step=5)
    assert state()["position"] == "OPEN" and "still open at the broker" in db.sent[0]


def test_stale_dry_record_and_dead_pending_entry_do_not_idle_omega(db):
    st = hold(); st["virtual"] = 1; svc.save_trade_state(USER, OMEGA, st)
    nr.execute(USER, OMEGA, Slot(Account(), OMEGA), NOW + timedelta(days=1), True)
    assert state()["position"] == "NONE"
    svc.set_config(USER, OMEGA, "omega_pending_entry", json.dumps(dict(day="2026-12-22", order_id="z", state={})))
    nr.execute(USER, OMEGA, Slot(Account(), OMEGA), NOW, False)
    assert svc.get_config(USER, OMEGA, "omega_pending_entry") == ""


def test_out_of_hours_the_runner_settles_it_before_the_open(db, monkeypatch):
    a = Account(); hold()
    monkeypatch.setattr(lr, "_now_ist", lambda: datetime(2026, 12, 26, 11, 0, tzinfo=hc.IST))      # a Saturday
    monkeypatch.setattr(lr, "_strategy_adapter", lambda *x, **k: Slot(a, OMEGA))
    monkeypatch.setattr(lr, "publish_runner_heartbeat", lambda *x: True)
    for _ in range(100):
        lr.process_connection(USER, OMEGA, adapters={}, reconciled=set(), task_id="t", signal_engines={}, alpha_seen={})
        db.clock.t += 2
    assert state()["position"] == "NONE" and len(hc.unpriced(USER, OMEGA)) == 1


def test_disarmed_after_a_hand_sale_books_it_too(db, monkeypatch):
    a = Account(); bought(a); hold()
    svc.set_config(USER, OMEGA, "mode", "DISARMED")
    a.order("app1", CE, "SELL", 130, 196.55, "23-Dec-2026 14:16:30")
    monkeypatch.setattr(lr, "_now_ist", lambda: NOW)
    monkeypatch.setattr(lr, "_strategy_adapter", lambda *x, **k: Slot(a, OMEGA))
    monkeypatch.setattr(lr, "publish_runner_heartbeat", lambda *x: True)
    for _ in range(8):
        lr.process_connection(USER, OMEGA, adapters={}, reconciled=set(), task_id="t", signal_engines={}, alpha_seen={})
        db.clock.t += 2
    assert state()["position"] == "NONE" and trades()[0]["exit_price"] == 196.55


# ── the pause ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_pause_blocks_entries_only_and_can_be_lifted(db):
    svc.set_config(USER, OMEGA, hc.PAUSE_KEY, svc.today_ist_iso())
    assert not ex.gate_hand_close_clear(USER, OMEGA).passed and ex.gate_hand_close_clear(USER, SCALP).passed
    names = [g.name for g in ex.evaluate_all(SimpleNamespace(is_connected=lambda: True, account_ref=lambda: "ACC1"), USER, OMEGA)]
    assert "hand_close_clear" in names
    hc.resume(USER, OMEGA)
    assert ex.gate_hand_close_clear(USER, OMEGA).passed


# ── Scalper (Proposer runner): it does not read the position every cycle ────────────────────────────────────────
def test_watch_reads_rarely_until_something_differs(db):
    a = Account(); hold(SCALP, 130); a.pos[CE] = 130
    s = Slot(a, SCALP); reads = []
    s.__dict__["get_position"] = lambda: reads.append(1) or slots.slot_position(s, USER, SCALP)
    for _ in range(60):
        assert not hc.watch(USER, SCALP, s, state(SCALP), NOW); db.clock.t += 1
    assert len(reads) == 2
    a.order("app1", CE, "SELL", 130, 199.0, "23-Dec-2026 14:16:30")
    took = 0
    while not hc.watch(USER, SCALP, s, state(SCALP), NOW):
        db.clock.t += 1; took += 1
        assert took < 45
    assert state(SCALP)["position"] == "NONE" and hc.paused(USER, SCALP, today="2026-12-23")


# ── Bank Nifty Selective ────────────────────────────────────────────────────────────────────────────────────────
def test_bank_nifty_mismatch_and_stale_go_the_same_way(db, monkeypatch):
    bnr.reset_memory()
    a = Account(); hold(); a.order("app1", CE, "SELL", 130, 180.0, "23-Dec-2026 14:16:30")
    monkeypatch.setattr(ex, "resolve_working_exit", lambda *x, **k: None)
    a.pos[CE] = 0
    for _ in range(4):
        bnr.execute(USER, OMEGA, Slot(a, OMEGA), NOW, False); db.clock.t += 4
    assert state()["position"] == "NONE" and trades()[0]["exit_price"] == 180.0


# ── crude ───────────────────────────────────────────────────────────────────────────────────────────────────────
KITE, ANGEL = "CRUDEOILM27JANFUT", "CRUDEOILM19JAN27FUT"


class Crude(Account):
    def __init__(self):
        super().__init__(); self.sends = []

    def broker_symbol(self, s):
        assert s == KITE
        return ANGEL

    def get_position(self):
        if self.down:
            raise RuntimeError("Angel CRUDEOILM position read failed")
        q = self.pos.get(ANGEL, 0)
        return Position(KITE, q, "LONG" if q > 0 else "SHORT") if q else Position(None, 0, None)

    def get_order_status(self, oid):
        return next((o for o in self.orders if o["orderid"] == oid), {})

    def cancel_stop(self, oid, key):
        self.sends.append(("cancel", oid)); self.get_order_status(oid)["orderstatus"] = "cancelled"

    def is_connected(self):
        return True

    def get_ltp(self, s):
        return 7557.0

    def __getattr__(self, name):
        if name in ("place_order", "exit_all", "place_stop"):
            raise AssertionError("no order may be sent")
        raise AttributeError(name)


def crude_long(a, day="2026-12-24", stop="open"):
    a.order("e1", ANGEL, "BUY", 10, 7520.0, "24-Dec-2026 15:35:12")
    a.order("s1", ANGEL, "SELL", 0, 0, "24-Dec-2026 15:35:20", status=stop)
    with contextlib.closing(live_db.get_live_conn()) as c:
        cl.ensure_schema(c)
        s = cl.load(c, USER, CRUDE)
        s["position"] = dict(symbol=KITE, side=1, qty=10, entry=7520.0, entry_time=day + "T15:35:19.905311+05:30", trade_date=day,
                             dry=False, rule=593002, signal_ts="x", stop_dist=75.2, stop=7444.0, target=7746.0, stop_failed=None,
                             stop_order=dict(id="s1", key="ks", state="working", tries=0), stop_booked=0, exit_reason=None)
        cl.save(c, USER, CRUDE, s); c.commit()
        for oid, action in (("e1", "ENTER"), ("s1", "STOP")):
            c.execute("INSERT INTO live_orders(idem_key,user_id,conn_id,action,symbol,broker_order_id,dry_run,created_at) "
                      "VALUES(?,?,?,?,?,?,0,'x')", ("k" + oid, USER, CRUDE, action, KITE, oid))
        c.commit()


def crude(db, a, now, cycles=8, step=3.5):
    for i in range(cycles):
        with contextlib.closing(live_db.get_live_conn()) as c:
            s = cl.load(c, USER, CRUDE)
            if not s["position"]:
                return s
            cl.manage(c, USER, CRUDE, s, a, now + timedelta(seconds=i * step))
        db.clock.t += step
    with contextlib.closing(live_db.get_live_conn()) as c:
        return cl.load(c, USER, CRUDE)


def test_crude_hand_sale_cancels_the_bots_stop_then_books(db):
    a = Crude(); crude_long(a)
    a.order("app1", ANGEL, "SELL", 10, 7556.0, "24-Dec-2026 17:02:40")
    s = crude(db, a, datetime(2026, 12, 24, 17, 2, 43), cycles=12)
    assert s["position"] is None and a.sends == [("cancel", "s1")]
    t, = trades()
    assert (t["exit_price"], t["gross_pnl"], t["symbol"]) == (7556.0, 360.0, KITE) and t["reason"].startswith("closed_by_hand")
    assert t["exit_time"].startswith("2026-12-24T17:02:40")
    assert svc.get_config(USER, CRUDE, "reconcile_blocked") == "0" and hc.paused(USER, CRUDE, today="2026-12-24")
    assert state(CRUDE)["position"] == "NONE"


def test_crude_unexplained_flat_keeps_the_stop_and_blocks(db):
    a = Crude(); crude_long(a); a.pos[ANGEL] = 0
    s = crude(db, a, datetime(2026, 12, 24, 17, 2, 43), cycles=20)
    assert s["position"] and a.sends == [] and svc.get_config(USER, CRUDE, "reconcile_blocked") == "1"


def test_crude_left_from_an_earlier_day_clears_in_the_session_only(db):
    a = Crude(); crude_long(a, stop="cancelled"); a.pos.clear(); a.orders.clear()
    svc.set_config(USER, CRUDE, "reconcile_blocked", "1")
    s = crude(db, a, datetime(2026, 12, 26, 11, 0), cycles=30)       # Saturday: the book may simply be empty
    assert s["position"]
    s = crude(db, a, datetime(2026, 12, 28, 9, 0, 5), cycles=30)
    assert s["position"] is None and not trades() and svc.get_config(USER, CRUDE, "reconcile_blocked") == "0"
    item, = hc.unpriced(USER, CRUDE)
    assert item["side"] == "LONG" and item["seen_at"]
    svc.set_config(USER, CRUDE, hc.UNPRICED_KEY, json.dumps([dict(item, entry_time="2026-01-05T15:35:19+05:30")]))
    hc.give_price(USER, CRUDE, item["id"], 7556, "2026-01-05T17:02")
    t, = trades()
    assert t["gross_pnl"] == 360.0 and t["strategy"] == "crudem_combo_v1"
    assert rows("SELECT trade_date FROM live_day_pnl")[0]["trade_date"] == "2026-01-05"


def test_crude_part_closed_is_left_to_a_person(db):
    a = Crude(); crude_long(a); a.order("x", ANGEL, "BUY", 10, 7520.0, "24-Dec-2026 15:35:13")
    with contextlib.closing(live_db.get_live_conn()) as c:
        s = cl.load(c, USER, CRUDE); s["position"]["qty"] = 20; cl.save(c, USER, CRUDE, s)
        c.execute("INSERT INTO live_orders(idem_key,user_id,conn_id,broker_order_id,dry_run) VALUES('kx',?,?,'x',0)", (USER, CRUDE)); c.commit()
    a.order("app1", ANGEL, "SELL", 10, 7556.0, "24-Dec-2026 17:02:40")
    s = crude(db, a, datetime(2026, 12, 24, 17, 2, 43), cycles=20)
    assert s["position"]["qty"] == 20 and a.sends == [] and "10 of 20 left" in hc.status(USER, CRUDE, state(CRUDE), NOW)["note"]


# ── the broker read ─────────────────────────────────────────────────────────────────────────────────────────────
def test_angel_snapshot_needs_two_good_answers():
    good, empty = {"status": True, "data": [{"netqty": "0"}]}, {"status": True, "data": None}
    def adapter(p, o):
        a = AngelAdapter(user_id="u", conn_id="c", creds={})
        a._smart = SimpleNamespace(position=lambda: p, orderBook=lambda: o)
        return a
    assert adapter(good, empty).account_snapshot() == ([{"netqty": "0"}], [])
    for p, o in ((good, None), ({"status": False}, good), (good, {"status": False, "data": []}), ({"status": True, "data": "x"}, good)):
        with pytest.raises(RuntimeError):
            adapter(p, o).account_snapshot()
