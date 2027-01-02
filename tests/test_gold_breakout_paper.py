import inspect
import sqlite3
from datetime import datetime, timedelta

from labs.engine import gold_breakout_paper as ledger
from live import gold_breakout_runner as runner
from live.engine import gold_breakout_engine as engine
from live.gold_breakout_selftest import RecordedData, Quotes, run_check


def test_paper_entry_restart_samples_and_after_close_reconciliation():
    assert run_check()==dict(books=3,matched=3,quote_rows=18)


def test_history_seed_and_no_trade_denominators():
    seed = ledger.seed_data()
    assert len(seed["records"])==452
    assert {r["source"] for r in seed["history"]}=={"backtest","forward_replay"}
    rows = [dict(ledger.blank("2026-12-28", "champion"),market_session=1),
            dict(ledger.blank("2026-12-29", "champion"),market_session=1,status="no_trade",replay_status="matched_no_trade")]
    for key in ("test","market"):
        stat = ledger.statistics(rows,key)
        assert stat["days"]==2 and stat["no_trade"]==1 and stat["incomplete"]==1


def test_execution_gap_and_risk_thresholds():
    rows=[]
    for n in range(40):
        row=dict(ledger.blank(f"2027-{1+n//28:02}-{1+n%28:02}","champion"), market_session=1,
                 status="closed", replay_status="matched",market=dict(side=1,entry=100,exit=150,net=1000),test=dict(side=1,entry=100,exit=200,net=6000))
        rows.append(row)
    assert ledger.risk_status(rows)["halt"]=="execution gap above 45 points after 40 matched trades"
    rows[-1]["replay_status"]="signal_or_plan_mismatch"
    assert ledger.risk_status(rows)["matched"]==39 and ledger.risk_status(rows)["halt"] is None
    assert all(word not in inspect.getsource(runner) for word in ("place_order","send_order","live.brokers"))


def test_unexecutable_stop_remains_pending_when_market_recovers():
    conn=sqlite3.connect(":memory:")
    ledger.ensure_schema(conn)
    data=RecordedData([], {})
    paper=runner.Runner(Quotes(data),data)
    row=ledger.blank("2026-12-28","champion","GOLD27FEBFUT")
    row.update(status="open", market=dict(side=1,entry=125000,exit=None,plan=engine.asdict(engine.CHAMPION[1]),
                                         peak=0,distance=-400,last_minute=600,entry_minute=600))
    at=datetime.fromisoformat("2026-12-28T10:00:10")
    quote=dict(observed_at=at.isoformat(),exchange_at=at.isoformat(),last=124599,bid=0,bid_lots=0)
    paper._manage(row,quote,at,conn)
    assert row["status"]=="open" and row["market"]["pending_exit"]["reason"]=="stop"
    at+=timedelta(seconds=2)
    quote.update(observed_at=at.isoformat(),exchange_at=at.isoformat(),last=124800,bid=124799,bid_lots=1)
    paper._manage(row,quote,at,conn)
    assert row["status"]=="closed" and row["market"]["exit_level"]==124600
    assert row["market"]["exit_reason"]=="stop" and row["market"]["exit_delay_s"]==2


def test_month_parameters_are_frozen_only_after_the_prior_month_is_assessed(monkeypatch):
    conn=sqlite3.connect(":memory:")
    ledger.ensure_schema(conn)
    paper=runner.Runner(Quotes(None),None)
    at=datetime.fromisoformat("2026-12-31T23:56:00")
    calls=[]
    monkeypatch.setattr(engine,"calibrate",lambda month,records,prior: calls.append(month) or engine.december_plan())
    paper._freeze(at,conn,"2027-01")
    assert not calls and ledger.month_plan(conn,"2027-01") is None
    for day in range(28,32):
        conn.execute("INSERT INTO live_gold_breakout_calibration VALUES (?,?,?,NULL,?)",
                     (f"2026-12-{day}","GOLD27FEBFUT","no_market",at.isoformat()))
    paper._freeze(at,conn,"2027-01")
    paper._freeze(at,conn,"2027-01")
    assert calls==["2027-01"] and ledger.month_plan(conn,"2027-01") is not None


def test_gold_paper_dashboard_and_commodity_cards():
    from app import app
    client=app.test_client()
    for url in ("/labs/live?tab=gold_breakout", "/labs/live?asset=commodities"):
        response=client.get(url)
        assert response.status_code==200
        html=response.get_data(as_text=True)
        for name in engine.LABELS.values():
            assert name in html
    assert "Execution quality and after-close check" in client.get("/labs/live?tab=gold_breakout").get_data(as_text=True)
