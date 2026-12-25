"""Bank Nifty Selective live: decisions equal the paper book's, orders through the shared rails, restart safety."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import random

import numpy as np
import pandas as pd
import pytest

from labs.engine import bn_alpha_tracker as core
from labs.engine import bn_selective_tracker as book
from live import bn_selective_runner as r
from live import hand_close, live_executor as ex, live_runner as lr, live_service as svc
from live import strategy_slots as slots
from live.brokers.angel import AngelAdapter
from live.brokers.base import OrderResult, Position
from live.engine import bn_selective as bn
import storage.live_db as live_db

IST = timezone(timedelta(hours=5, minutes=30))
DAY = "2026-12-14"
T0 = datetime(2026, 12, 14, 9, 15)
USER, CID = "bn-user", "bn-user:angel"
KITE, ANGEL = "BANKNIFTY26DEC59500CE", "BANKNIFTY29DEC2659500CE"


# ── decisions against the book ────────────────────────────────────────────────────────────────────────────────
def session(alpha, spot, high=None, low=None, done=True):
    marks = [T0 + timedelta(minutes=5 * i) for i in range(len(alpha))]
    s = np.array(spot, float)
    return dict(alpha=np.array(alpha, float), spot=s, win_high=np.array(spot if high is None else high, float),
                win_low=np.array(spot if low is None else low, float), marks=marks, session_done=done,
                quotes={}, expiry="26DEC", range_lo=59100, range_hi=59900)


def upto(inp, i):
    cut = {k: inp[k][:i + 1] for k in ("alpha", "spot", "win_high", "win_low", "marks")}
    return dict(inp, **cut, session_done=False)


def walk(inp):
    """The session seen one mark at a time, as the runner sees it: (side, entry mark, exit reason, exit mark)."""
    trade = None
    for i, mark in enumerate(inp["marks"]):
        seen = upto(inp, i)
        if trade is None:
            signal = bn.entry_signal(seen)
            if signal:
                trade = signal
            continue
        if mark.time() >= bn.EXIT_AT:
            return trade["side"], trade["mark"], "EOD", mark
        out = bn.review(seen, trade["mark"], trade["side"], trade["spot"])
        if out["exit"]:
            return trade["side"], trade["mark"], out["exit"], mark
    return trade and (trade["side"], trade["mark"], None, None)


def test_every_decision_equals_the_book_on_random_sessions():
    rng, traded, reasons = random.Random(7), 0, set()
    for _ in range(1500):
        a, s, alpha, spot, high, low = rng.uniform(-80, 80), 59500.0, [], [], [], []
        for i in range(75):
            alpha.append(a)
            spot.append(s)
            high.append(s + rng.uniform(0, 60))
            low.append(s - rng.uniform(0, 60))
            a = max(-230, min(230, a + rng.gauss(0, 30)))
            s += rng.gauss(0, 45)
        inp = session(alpha, spot, high, low)
        closed, _open = book.simulate(inp, stop_pts=book.STOP_PTS)
        want = closed[0] if closed and closed[0]["entry_ts"].time() <= bn.LAST_ENTRY else None
        got = walk(inp)
        if want is None:
            assert got is None
            continue
        traded += 1
        reasons.add(want["exit_reason"])
        # an exit the book finds at the 15:25 mark itself is the 15:25 close for live
        reason = "EOD" if want["exit_ts"].time() >= bn.EXIT_AT else want["exit_reason"]
        assert got == (want["side"], want["entry_ts"], reason, want["exit_ts"])
    assert traded > 800 and reasons == {"TRAIL", "SPOT_STOP", "ALPHA_TGT", "ALPHA_SL", "EOD"}


def test_the_level_watched_between_marks_is_the_books_fill_level():
    up = session([0, 65, 70, 70], [59500, 59500, 59620, 59600], high=[59500, 59500, 59620, 59610],
                 low=[59500, 59500, 59500, 59600])
    assert bn.review(upto(up, 1), up["marks"][1], "CALL", 59500.0)["level"] == 59300.0
    seen = bn.review(upto(up, 2), up["marks"][1], "CALL", 59500.0)
    assert (seen["exit"], seen["level"], seen["level_reason"]) == (None, 59570.0, "TRAIL")
    assert bn.touched(59569.9, 59570.0, "CALL") and not bn.touched(59571.0, 59570.0, "CALL")
    assert bn.touched(59701.0, 59700.0, "PUT") and not bn.touched(None, 59700.0, "PUT")


# ── reading the store at the mark ─────────────────────────────────────────────────────────────────────────────
def option_rows(minute, pe, ce, strikes=range(59100, 60000, 100)):
    ts = minute.replace(tzinfo=IST).isoformat()
    return [dict(timestamp=ts, strike=k, option_type=t, expiry="26DEC", oi=oi, ltp=800.0, bid=798.0, ask=802.0,
                 tradingsymbol=f"BANKNIFTY26DEC{k}{t}") for k in strikes for t, oi in (("PE", pe), ("CE", ce))]


@pytest.fixture
def store(monkeypatch):
    """A day whose 09:20 alpha crosses to +80 (puts +900 against calls +100 a strike over a baseline of 1,000)."""
    data = dict(rows=option_rows(T0, 1000, 1000) + option_rows(T0 + timedelta(minutes=5), 1900, 1100),
                bars={T0 + timedelta(minutes=i): (59480.0 + i, 59490.0 + i, 59470.0 + i, 59484.0 + i) for i in range(5)},
                base_date="2026-12-11")
    base = pd.DataFrame([dict(strike=float(k), type=t, oi=1000.0) for k in range(58000, 61100, 100) for t in ("ce", "pe")])
    monkeypatch.setattr(core, "options_frame", lambda day: pd.DataFrame(data["rows"]))
    monkeypatch.setattr(core, "spot_bars", lambda day: data["bars"])
    monkeypatch.setattr(core, "baseline", lambda day, expiry: (base, data["base_date"]))
    monkeypatch.setattr(core, "prev_close", lambda day, kite=None: (59510.0, "2026-12-11", data.get("src", "kite_daily")))
    return data


REF = {"day": DAY, "close": 59510.0, "close_date": "2026-12-11"}
M = T0 + timedelta(minutes=5)


def test_inputs_at_the_mark_match_the_book_a_minute_later(store):
    live = bn.inputs(DAY, M, REF)
    signal = bn.entry_signal(live)
    assert (signal["side"], signal["mark"], signal["spot"], signal["strike"]) == ("CALL", M, 59488.0, 59500)
    assert (signal["symbol"], signal["ask"], round(signal["alpha"])) == (KITE, 802.0, 80)
    store["bars"][M] = (59485.0, 59999.0, 59000.0, 59700.0)           # the mark's own bar, known a minute later
    now = (M + timedelta(minutes=1, seconds=10)).replace(tzinfo=IST)
    r_book = book.replay_day(DAY, now=now, known_close=(59510.0, "2026-12-11", "kite_daily"))
    assert list(r_book["inp"]["alpha"]) == list(live["alpha"]) and list(r_book["inp"]["spot"]) == list(live["spot"])
    trade = r_book["trades"][0]
    assert (trade["side"], trade["entry_ts"], trade["entry_spot"], trade["tradingsymbol"], trade["entry_ask"]) == (
        signal["side"], signal["mark"], signal["spot"], signal["symbol"], signal["ask"])


def test_inputs_wait_for_the_snapshot_the_bar_and_all_strikes(store):
    rows = store["rows"]
    store["rows"] = rows[:18]
    with pytest.raises(bn.NotReady, match="snapshot"):
        bn.inputs(DAY, M, REF)
    store["rows"] = rows[:30]
    with pytest.raises(bn.NotReady, match="12 of 18"):
        bn.inputs(DAY, M, REF)
    assert len(bn.inputs(DAY, M, REF, strict=False)["marks"]) == 2    # later, missing strikes count 0 as in the book
    store["rows"] = rows
    store["bars"].pop(M - timedelta(minutes=1))
    with pytest.raises(bn.NotReady, match="09:19"):
        bn.inputs(DAY, M, REF)


def test_the_option_file_is_not_read_before_it_can_hold_the_mark(tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(core, "SHARED_LIVE_DIR", tmp_path)
    assert r.snapshot_may_be_in(DAY, M)                               # no file: the reader reports it
    (tmp_path / DAY).mkdir()
    f = tmp_path / DAY / "BANKNIFTY_options_1min.csv"
    f.write_text("x")
    at = M.replace(tzinfo=IST).timestamp()
    os.utime(f, (at - 54, at - 54))
    assert not r.snapshot_may_be_in(DAY, M)
    os.utime(f, (at + 6, at + 6))
    assert r.snapshot_may_be_in(DAY, M)


def test_no_trading_on_a_stale_baseline_or_an_unofficial_close(store):
    store["base_date"] = "2026-12-10"
    with pytest.raises(core.BnAlphaInputError, match="baseline is from 2026-12-10"):
        bn.inputs(DAY, M, REF)
    store["base_date"] = "2026-12-12"                                 # written on a holiday after the last session
    assert bn.inputs(DAY, M, REF)["marks"][-1] == M
    store["src"] = "collector_last_1min"
    with pytest.raises(core.BnAlphaInputError, match="official"):
        bn.reference(DAY)


# ── Angel contracts ───────────────────────────────────────────────────────────────────────────────────────────
def row(symbol, name, expiry, strike, lot="30"):
    return dict(token="1" + symbol[-6:-2], symbol=symbol, name=name, expiry=expiry, strike=f"{strike * 100:.6f}",
                lotsize=lot, instrumenttype="OPTIDX", exch_seg="NFO")


def angel(rows, monkeypatch):
    a = AngelAdapter(user_id=USER, conn_id=CID, creds={})
    a._keeps_rows = False
    monkeypatch.setattr(a, "_ensure_instrument_master", lambda: rows)
    return a


def test_angel_finds_the_bank_nifty_monthly_contract(monkeypatch):
    rows = [row("FINNIFTY29DEC2659500CE", "FINNIFTY", "29DEC2026", 59500, "60"),
            row("NIFTY29DEC2659500CE", "NIFTY", "29DEC2026", 59500, "65"),
            row("BANKNIFTY25JAN2759500CE", "BANKNIFTY", "25JAN2027", 59500),
            row("BANKNIFTY29DEC2659500PE", "BANKNIFTY", "29DEC2026", 59500), row(ANGEL, "BANKNIFTY", "29DEC2026", 59500)]
    a = angel(rows, monkeypatch)
    a.use_segment("NFO", "BANKNIFTY")
    assert a.broker_symbol(KITE) == ANGEL and a._resolve_symbol_meta(KITE)["lotsize"] == 30
    assert a.broker_symbol(ANGEL) == ANGEL                            # an exit uses the broker's own symbol
    assert a.broker_symbol("BANKNIFTY27JAN59500CE") == "BANKNIFTY25JAN2759500CE"    # a holiday-shifted expiry day
    a = angel(rows + [row("BANKNIFTY22DEC2659500CE", "BANKNIFTY", "22DEC2026", 59500)], monkeypatch)
    a.use_segment("NFO", "BANKNIFTY")
    with pytest.raises(RuntimeError, match="more than one expiry"):
        a.broker_symbol(KITE)
    assert bn.kite_from_broker(ANGEL) == KITE and bn.kite_from_broker(KITE) == KITE


def test_each_strategy_reads_its_own_index(monkeypatch):
    """NIFTY and Bank Nifty on one account: neither sees the other's position; the plain adapter follows the strategy."""
    book_rows = [dict(tradingsymbol="NIFTY15DEC2625850CE", netqty="65"), dict(tradingsymbol=ANGEL, netqty="30")]
    a = angel([], monkeypatch)
    a._smart = type("S", (), {"position": lambda self: {"status": True, "data": book_rows}})()
    monkeypatch.setattr(lr, "_ensure_connected_adapter", lambda *x, **k: a)
    version = {}
    monkeypatch.setattr(svc, "get_config", lambda u, c, key, conn=None: version["v"])
    monkeypatch.setattr(a, "warm_symbols", lambda: None)
    for v, want in (("bn_selective", ANGEL), ("nifty_omega", "NIFTY15DEC2625850CE"), ("bn_selective", ANGEL)):
        version["v"] = v
        assert lr._strategy_adapter(USER, CID, adapters={}).get_position().symbol == want


# ── orders ────────────────────────────────────────────────────────────────────────────────────────────────────
class Broker:
    def __init__(self):
        self.qty, self.funds, self.fills, self.orders, self.status = 0, 100000.0, [None], [], {}

    def broker_symbol(self, symbol):
        return ANGEL if symbol == KITE else symbol

    def get_position(self):
        return Position(ANGEL, self.qty, "CALL") if self.qty else Position(None, 0, None)

    def available_funds(self):
        return self.funds

    def get_order_status(self, oid):
        return self.status.get(oid, {})

    def place_order(self, *, side, symbol, qty, price, idempotency_key):
        got = self.fills.pop(0) if self.fills else None
        got = qty if got is None else got
        self.qty += got
        return self._result("buy", symbol, qty, price, got)

    def exit_all(self, *, symbol, qty, reason, idempotency_key, price=None):
        self.qty -= qty
        return self._result("sell", symbol, qty, price, qty)

    def _result(self, kind, symbol, qty, price, got):
        oid = f"o{len(self.orders) + 1}"
        self.orders.append((kind, symbol, qty, price))
        snap = dict(status="complete" if got == qty else "cancelled", filledshares=got, averageprice=price if got else 0)
        self.status[oid] = snap
        return OrderResult(oid, snap["status"].upper(), price if got else None, {"status_snapshot": snap})


@pytest.fixture
def live(monkeypatch, tmp_path, store):
    monkeypatch.setattr(live_db, "LIVE_DB_PATH", tmp_path / "live.db")
    live_db.init_live_db()
    svc.upsert_connection(USER, CID, broker="angel", account_label="t", account_ref="angel:t", status="connected")
    for k, v in {"strategy_version": "bn_selective", "decision_engine": "bn_selective", "lots": 2, "mode": "LIVE_ARMED",
                 "armed": 1, "daily_loss_cap": 20000}.items():
        svc.set_config(USER, CID, k, v)
    monkeypatch.setattr(ex, "evaluate_all", lambda *a, **k: [])
    for gate in ("gate_broker_connected", "gate_account_isolation", "gate_static_order_proxy"):
        monkeypatch.setattr(ex, gate, lambda *a, **k: ex.GateResult("t", True, ""))
    monkeypatch.setattr(ex, "_refresh_order_result", lambda adapter, result, **k: result)
    told, world = [], {"index": 59490.0, "ltp": 800.0}
    for mod in (hand_close, r, lr):
        monkeypatch.setattr(mod, "notify_telegram", lambda text, *a, **k: told.append(text))
    monkeypatch.setattr(r, "index_price", lambda: world["index"])
    monkeypatch.setattr(lr, "get_kite_ltp", lambda s: world["ltp"] if s == KITE else None)
    monkeypatch.setattr(lr, "get_kite_ask", lambda s: world["ltp"] + 2 if s == KITE else None)
    monkeypatch.setattr(lr, "_today_ist_iso", lambda: DAY)
    r.reset_memory()
    stamp = {"t": None}

    def at(hhmmss, dry=False, broker=None):
        t = datetime.combine(T0.date(), datetime.strptime(hhmmss, "%H:%M:%S").time())
        stamp["t"] = t
        monkeypatch.setattr(lr, "_now_iso", lambda: t.replace(tzinfo=IST).astimezone(timezone.utc).isoformat())
        monkeypatch.setattr(lr, "_bar_timestamp_now", lambda: t.strftime("%Y-%m-%dT%H:%M"))
        r.execute(USER, CID, broker or world["b"], t.replace(tzinfo=IST), dry)

    world["b"] = Broker()
    return dict(at=at, world=world, told=told, b=world["b"], state=lambda: svc.get_trade_state(USER, CID),
                trades=lambda: svc.trade_history(USER, CID, limit=10, date_from="2020-01-01", date_to="2030-01-01")["trades"])


def test_buys_the_atm_call_at_the_mark_and_only_once(live):
    live["at"]("09:20:06")
    assert live["b"].orders == [("buy", KITE, 60, 818.05)]            # 2 lots; ask 802 + 2%, rounded to the tick
    st = live["state"]()
    assert (st["position"], st["symbol"], st["qty"], st["side"], st["entry_spot"]) == ("OPEN", ANGEL, 60, "CALL", 59488.0)
    live["at"]("09:20:09")
    assert len(live["b"].orders) == 1


def test_lots_shrink_to_the_funds_share_and_skip_when_one_lot_does_not_fit(live):
    live["b"].funds = 40000.0
    live["at"]("09:20:06")
    assert live["b"].orders[0][2] == 30


def test_no_entry_without_funds_for_one_lot(live):
    live["b"].funds = 20000.0
    live["at"]("09:20:06")
    live["at"]("09:20:10")
    assert not live["b"].orders and live["state"]()["position"] != "OPEN"
    assert sum("do not cover one lot" in t for t in live["told"]) == 1


def test_a_bad_baseline_is_reported_once_and_not_traded(live, store):
    store["base_date"] = "2026-12-10"
    for t in ("09:20:06", "09:21:05", "09:21:10"):
        live["at"](t)
    assert not live["b"].orders and sum("baseline is from 2026-12-10" in t for t in live["told"]) == 1


def test_a_late_snapshot_is_not_chased(live):
    live["at"]("09:21:45")
    assert not live["b"].orders


def test_an_unfilled_ioc_is_retried_then_given_up_for_the_day(live):
    live["b"].fills = [0, 0, 0]
    live["at"]("09:20:06")
    live["at"]("09:20:20")
    assert [o[0] for o in live["b"].orders] == ["buy"] * 3 and live["b"].qty == 0
    assert any("did not fill after 3 tries" in t for t in live["told"])


def test_a_part_fill_is_held_not_topped_up(live):
    live["b"].fills = [30]
    live["at"]("09:20:06")
    assert live["b"].orders[0][2] == 60 and len(live["b"].orders) == 1 and live["state"]()["qty"] == 30


def test_stop_touched_between_marks_sells_at_once_and_books_the_trade(live):
    live["at"]("09:20:06")
    live["world"]["index"] = 59289.0
    live["at"]("09:22:00")
    assert live["state"]()["position"] == "OPEN"                      # 59,289 is still above the 59,288 stop
    live["world"].update(index=59287.0, ltp=690.0)
    live["at"]("09:22:04")
    assert live["b"].orders[-1][:3] == ("sell", ANGEL, 60) and live["b"].qty == 0
    trade = live["trades"]()[0]
    assert live["state"]()["position"] != "OPEN" and trade["reason"] == "SPOT_STOP" and trade["symbol"] == ANGEL
    live["at"]("09:25:05")
    assert len(live["b"].orders) == 2                                 # one trade a day


def test_a_decided_exit_survives_a_failed_price_read(live):
    live["at"]("09:20:06")
    live["world"].update(index=59200.0, ltp=None)
    with pytest.raises(RuntimeError):
        live["at"]("09:22:00")
    live["world"].update(index=59500.0, ltp=700.0)                    # the index is back above the stop
    live["at"]("09:22:05")
    assert live["b"].qty == 0 and live["trades"]()[0]["reason"] == "SPOT_STOP"


def test_alpha_stop_at_a_mark_manual_exit_and_the_close(live, store):
    live["at"]("09:20:06")
    store["bars"].update({M + timedelta(minutes=i): (59490.0,) * 4 for i in range(5)})
    store["rows"] = store["rows"] + option_rows(M + timedelta(minutes=5), 1100, 1900)       # alpha -80
    live["at"]("09:25:05")
    assert live["trades"]()[0]["reason"] == "ALPHA_SL"


def test_manual_exit(live):
    live["at"]("09:20:06")
    assert slots.request_manual_exit(USER, CID) == ANGEL
    live["at"]("09:21:00")
    assert live["b"].qty == 0 and live["trades"]()[0]["reason"] == "manual_exit"


def test_the_day_ends_flat_at_1525_even_without_data(live, store):
    live["at"]("09:20:06")
    r.reset_memory()
    store["rows"] = []
    live["at"]("15:24:50")
    assert live["b"].qty == 60
    live["at"]("15:25:01")
    assert live["b"].qty == 0 and live["trades"]()[0]["reason"] == "EOD"


def test_restart_after_entry_neither_buys_again_nor_loses_the_stop(live):
    live["at"]("09:20:06")
    r.reset_memory()
    live["at"]("09:20:30")
    assert len(live["b"].orders) == 1
    live["world"]["index"] = 59280.0
    live["at"]("09:21:00")
    assert live["b"].qty == 0


def test_a_fill_the_runner_never_heard_of_is_adopted(live):
    """The process died between sending the buy and booking it."""
    live["b"].fills = [0]
    live["b"].qty = 60
    svc.set_config(USER, CID, r.DAY_KEY, json.dumps(dict(
        day=DAY, dry_run=False, mark=M.isoformat(), side="CALL", spot=59488.0, alpha=80.0, strike=59500, symbol=KITE,
        broker_symbol=ANGEL, ask=802.0, sent=True, qty=60, order_id=None)))
    live["at"]("09:21:00")
    st = live["state"]()
    assert (st["position"], st["qty"], st["entry_price"]) == ("OPEN", 60, 802.0) and not live["b"].orders


def test_a_broker_position_that_differs_blocks_orders_and_says_so_once(live):
    live["at"]("09:20:06")
    live["b"].qty = 0
    live["world"]["index"] = 59000.0
    live["at"]("09:22:00")
    live["at"]("09:22:05")
    assert len(live["b"].orders) == 1 and sum("position differs" in t for t in live["told"]) == 1


def test_someone_elses_bank_nifty_position_blocks_the_entry(live):
    live["b"].qty = 30
    live["at"]("09:20:06")
    assert not live["b"].orders and any("did not open" in t for t in live["told"])


def test_dry_run_trades_on_paper_only(live):
    live["at"]("09:20:06", dry=True)
    assert not live["b"].orders and live["state"]()["virtual"] == 1 and live["state"]()["qty"] == 60
    live["world"].update(index=59200.0)
    live["at"]("09:22:00", dry=True)
    assert not live["b"].orders and live["state"]()["position"] != "OPEN" and live["trades"]()[0]["dry_run"] == 1


# ── wiring ────────────────────────────────────────────────────────────────────────────────────────────────────
def test_wired_into_the_runner_the_gates_and_the_page():
    from labs.ui import live_routes as w
    assert ex.expected_decision_abi("bn_selective") == bn.ABI
    assert w.STRATEGY_PRESETS["bn_selective"] == ("bn_selective", "bn_selective") and "bn_selective" in w.ACTIVE_PRESETS
    assert w.strategy_name("bn_selective") == "Bank Nifty Selective"
    assert "bn_selective" in slots.MANUAL_EXIT_ENGINES and w.LOT_SIZES["BANKNIFTY"] == bn.LOT
    assert ex.freeze_capped_lots(100, bn.LOT, "BANKNIFTY") * bn.LOT <= ex.FREEZE_QTY["BANKNIFTY"]


def test_process_connection_hands_the_cycle_to_the_strategy(live, monkeypatch):
    calls = []
    monkeypatch.setattr(lr, "_ensure_connected_adapter", lambda *a, **k: live["b"])
    monkeypatch.setattr(lr, "_now_ist", lambda: datetime(2026, 12, 14, 9, 20, 5, tzinfo=IST))
    monkeypatch.setattr(r, "execute", lambda *a: calls.append(a))
    kw = dict(adapters={}, reconciled=set(), task_id="t", signal_engines={}, alpha_seen={})
    lr.process_connection(USER, CID, **kw)
    assert calls and calls[0][:2] == (USER, CID) and calls[0][4] is False
    svc.set_config(USER, CID, "kill_switch", 1)
    lr.process_connection(USER, CID, **kw)
    assert len(calls) == 1
