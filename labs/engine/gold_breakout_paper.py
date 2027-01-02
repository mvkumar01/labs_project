"""Shared persistence and reporting for the three GOLD paper books."""
from __future__ import annotations

import gzip
import json
from functools import lru_cache
from collections import defaultdict
from pathlib import Path

from live.engine.gold_breakout_engine import BOOKS, LABELS, december_plan

START = "2026-12-28"
SEED = Path(__file__).resolve().parent / "seeds" / "gold_breakout_calibration.json.gz"
OFFSETS = (0, 5, 15, 30, 60)


def ensure_schema(conn=None):
    own = conn is None
    if own:
        from storage.live_db import get_live_conn
        conn = get_live_conn()
    try:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS live_gold_breakout_days (
            trade_date TEXT NOT NULL, book TEXT NOT NULL, symbol TEXT,
            status TEXT NOT NULL, reason TEXT, decision_json TEXT, market_json TEXT,
            test_json TEXT, replay_status TEXT, market_session INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL, PRIMARY KEY(trade_date,book)
        );
        CREATE TABLE IF NOT EXISTS live_gold_breakout_quotes (
            trade_date TEXT NOT NULL, book TEXT NOT NULL, event TEXT NOT NULL, offset_s INTEGER NOT NULL,
            observed_at TEXT, quote_json TEXT, status TEXT NOT NULL,
            PRIMARY KEY(trade_date,book,event,offset_s)
        );
        CREATE TABLE IF NOT EXISTS live_gold_breakout_calibration (
            trade_date TEXT PRIMARY KEY, symbol TEXT, status TEXT NOT NULL, record_json TEXT, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS live_gold_breakout_months (
            month TEXT PRIMARY KEY, plan_json TEXT NOT NULL, frozen_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS live_gold_breakout_halts (
            book TEXT PRIMARY KEY, reason TEXT NOT NULL, halted_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS live_gold_breakout_contracts (
            effective_date TEXT PRIMARY KEY, symbol TEXT NOT NULL, expiry TEXT NOT NULL, frozen_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS live_gold_breakout_runtime (
            runner TEXT PRIMARY KEY, updated_at TEXT NOT NULL, state TEXT NOT NULL,
            symbol TEXT, detail TEXT, last_quote_at TEXT
        );
        CREATE TABLE IF NOT EXISTS live_gold_breakout_self_check (
            runner TEXT PRIMARY KEY, checked_at TEXT NOT NULL, status TEXT NOT NULL, result_json TEXT
        );
        """)
        conn.commit()
    finally:
        if own:
            conn.close()


@lru_cache(maxsize=1)
def seed_data():
    if not SEED.exists():
        return {"records": [], "history": [], "plans": {}, "through": None}
    with gzip.open(SEED, "rt", encoding="utf-8") as f:
        return json.load(f)


def jsonify(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False) if value is not None else None


def _dicts(cursor):
    cols = [c[0] for c in cursor.description]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


def _decode(row):
    for name in ("decision", "market", "test"):
        raw = row.pop(name + "_json", None)
        row[name] = json.loads(raw) if raw else None
    return row


def read_days(conn, day=None):
    sql = "SELECT * FROM live_gold_breakout_days"
    params = ()
    if day is not None:
        sql += " WHERE trade_date=?"
        params = (day,)
    return [_decode(r) for r in _dicts(conn.execute(sql + " ORDER BY trade_date,book", params))]


def blank(day, book, symbol=None):
    return dict(trade_date=day, book=book, symbol=symbol, status="waiting", reason=None, decision=None,
                market=None, test=None, replay_status=None, market_session=0)


def save_day(conn, row, now):
    conn.execute("""INSERT INTO live_gold_breakout_days
        (trade_date,book,symbol,status,reason,decision_json,market_json,test_json,replay_status,market_session,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(trade_date,book) DO UPDATE SET
        symbol=excluded.symbol,status=excluded.status,reason=excluded.reason,decision_json=excluded.decision_json,
        market_json=excluded.market_json,test_json=excluded.test_json,replay_status=excluded.replay_status,
        market_session=excluded.market_session,updated_at=excluded.updated_at""",
        (row["trade_date"], row["book"], row.get("symbol"), row["status"], row.get("reason"),
         jsonify(row.get("decision")), jsonify(row.get("market")), jsonify(row.get("test")),
         row.get("replay_status"), int(row.get("market_session", 0)), now.isoformat(timespec="seconds")))


def store_quote(conn, row, event, offset, quote, status):
    conn.execute("""INSERT OR IGNORE INTO live_gold_breakout_quotes
        (trade_date,book,event,offset_s,observed_at,quote_json,status) VALUES (?,?,?,?,?,?,?)""",
        (row["trade_date"], row["book"], event, offset, quote.get("observed_at") if quote else None, jsonify(quote), status))


def sampled(conn, row):
    return {x[0] for x in conn.execute("SELECT offset_s FROM live_gold_breakout_quotes WHERE trade_date=? AND book=? AND event='entry'",
                                      (row["trade_date"], row["book"])).fetchall()}


def calibration_records(conn):
    records = {r["date"]: r for r in seed_data()["records"]}
    for day, payload in conn.execute("SELECT trade_date,record_json FROM live_gold_breakout_calibration WHERE status='complete'"):
        records[day] = json.loads(payload)
    return [records[d] for d in sorted(records)]


def month_plan(conn, month):
    row = conn.execute("SELECT plan_json FROM live_gold_breakout_months WHERE month=?", (month,)).fetchone()
    if row:
        return json.loads(row[0])
    return december_plan() if month == "2026-12" else None


def freeze_month(conn, month, plan, now):
    conn.execute("INSERT OR IGNORE INTO live_gold_breakout_months (month,plan_json,frozen_at) VALUES (?,?,?)",
                 (month, jsonify(plan), now.isoformat(timespec="seconds")))
    conn.commit()


def drawdown(values):
    equity = peak = fall = 0
    for value in values:
        equity += value
        peak = max(peak, equity)
        fall = max(fall, peak - equity)
    return round(fall, 2)


def execution_gap(row):
    market, test = row.get("market"), row.get("test")
    if row.get("replay_status") != "matched" or not market or not test or market.get("exit") is None or market["side"] != test["side"]:
        return None
    side = market["side"]
    return round(side * (market["entry"] - test["entry"] + test["exit"] - market["exit"]), 2)


def statistics(rows, result_key):
    rows = sorted(rows, key=lambda r: r["trade_date"])
    days = [r for r in rows if r.get("market_session")]
    values = [r[result_key]["net"] for r in days if r.get(result_key) and r[result_key].get("net") is not None]
    wins = sum(v > 0 for v in values)
    loss = -sum(v for v in values if v < 0)
    taken = sum(bool(r.get(result_key)) for r in days)
    # Every market session is counted, but unresolved or missed executions are not silently classified as a deliberate skip.
    if result_key == "test":
        no_trade = sum(not r.get("test") and (bool(r.get("source")) or r.get("replay_status") in ("matched_no_trade", "missed_or_extra_trade")) for r in days)
    else:
        no_trade = sum(not r.get("market") and r["status"] in ("no_trade", "halted") for r in days)
    return dict(days=len(days), trades=len(values), wins=wins, no_trade=no_trade, incomplete=len(days)-taken-no_trade,
                open_trades=taken-len(values), net=round(sum(values), 2),
                win_traded=round(100*wins/len(values), 2) if values else None,
                win_all=round(100*wins/len(days), 2) if days else None,
                pf=round(sum(v for v in values if v>0)/loss, 3) if loss else None,
                drawdown=drawdown(values), worst=min(values) if values else None)


def risk_status(rows):
    stats = statistics(rows, "market")
    gaps = [g for r in rows if r.get("market_session") and (g:=execution_gap(r)) is not None]
    average = round(sum(gaps)/len(gaps), 2) if gaps else None
    if stats["drawdown"] >= 400000:
        reason = "four lakh drawdown"
    elif stats["trades"] >= 60 and stats["net"] < 0:
        reason = "negative after 60 trades"
    elif len(gaps) >= 40 and average > 45:
        reason = "execution gap above 45 points after 40 matched trades"
    else:
        reason = None
    review = len(gaps)>=40 and 30<=average<=45 if average is not None else False
    return dict(halt=reason, review=review, matched=len(gaps), average_gap=average)


def update_halts(conn, now):
    rows = read_days(conn)
    for book in BOOKS:
        status = risk_status([r for r in rows if r["book"]==book])
        if status["halt"]:
            conn.execute("INSERT OR IGNORE INTO live_gold_breakout_halts VALUES (?,?,?)", (book,status["halt"],now.isoformat()))


def heartbeat(conn, now, state, symbol=None, detail=None, last_quote_at=None):
    conn.execute("""INSERT INTO live_gold_breakout_runtime VALUES ('gold_breakout',?,?,?,?,?)
        ON CONFLICT(runner) DO UPDATE SET updated_at=excluded.updated_at,state=excluded.state,
        symbol=excluded.symbol, detail=excluded.detail,
        last_quote_at=COALESCE(excluded.last_quote_at,live_gold_breakout_runtime.last_quote_at)""",
        (now.isoformat(timespec="seconds"),state,symbol,detail,last_quote_at))
    conn.commit()


def record_self_check(conn, now, status, result):
    conn.execute("""INSERT INTO live_gold_breakout_self_check VALUES ('gold_breakout',?,?,?)
        ON CONFLICT(runner) DO UPDATE SET checked_at=excluded.checked_at,
        status=excluded.status,result_json=excluded.result_json""", (now.isoformat(timespec="seconds"),status,jsonify(result)))
    conn.commit()


def tab_data(date_from=None, date_to=None, conn=None):
    own = conn is None
    if own:
        from storage.live_db import get_live_conn
        conn = get_live_conn()
    try:
        try:
            rows = read_days(conn)
            quote_rows = _dicts(conn.execute("SELECT * FROM live_gold_breakout_quotes ORDER BY trade_date DESC,book,event,offset_s"))
            halts = dict(conn.execute("SELECT book,reason FROM live_gold_breakout_halts"))
            plans = _dicts(conn.execute("SELECT month,frozen_at,plan_json FROM live_gold_breakout_months ORDER BY month DESC"))
            contracts = _dicts(conn.execute("SELECT * FROM live_gold_breakout_contracts ORDER BY effective_date"))
            runtime = _dicts(conn.execute("SELECT * FROM live_gold_breakout_runtime WHERE runner='gold_breakout'"))
            checks = (_dicts(conn.execute("SELECT * FROM live_gold_breakout_self_check WHERE runner='gold_breakout'"))
                      if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='live_gold_breakout_self_check'").fetchone() else [])
        except Exception as exc:
            if "no such table" not in str(exc):
                raise
            rows, quote_rows, halts, plans, contracts, runtime, checks = [], [], {}, [], [], [], []
    finally:
        if own:
            conn.close()
    def includes(day):
        return (not date_from or day>=date_from) and (not date_to or day<=date_to)
    forward = [r for r in rows if includes(r["trade_date"])]
    books = []
    for book in BOOKS:
        own_rows = [r for r in forward if r["book"]==book]
        seeded = [dict(trade_date=r["date"],status="no_trade" if not r["result"] else "closed",test=r["result"],market_session=1,source=r["source"])
                  for r in seed_data()["history"] if r["book"]==book and includes(r["date"]) and r["date"]>="2025-07-01"]
        hist=[r for r in seeded if r["source"]=="backtest"]
        replay_only=[r for r in seeded if r["source"]=="forward_replay"]
        months=[]
        for month in sorted({r["trade_date"][:7] for r in own_rows}, reverse=True):
            selected=[r for r in own_rows if r["trade_date"].startswith(month)]
            months.append(dict(month=month,market=statistics(selected,"market"),test=statistics(selected,"test")))
        historical=[]
        for month in sorted({r["trade_date"][:7] for r in hist},reverse=True):
            selected=[r for r in hist if r["trade_date"].startswith(month)]
            historical.append(dict(month=month,**statistics(selected,"test")))
        for row in own_rows:
            row["gap_points"]=execution_gap(row)
        books.append(dict(key=book,label=LABELS[book],rows=list(reversed(own_rows)),months=months,
                          historical=historical,history_total=statistics(hist,"test"),replay_only=statistics(replay_only,"test"),market=statistics(own_rows,"market"),
                          test=statistics(own_rows,"test"),halt=halts.get(book),risk=risk_status([r for r in rows if r["book"]==book])))
    positions = {(r["trade_date"],r["book"]):r.get("market") for r in rows}
    for q in quote_rows:
        q["quote"]=json.loads(q.pop("quote_json") or "null")
        p=positions.get((q["trade_date"],q["book"]))
        q["delay_cost_points"]=None
        if p and q["quote"] and q["event"]=="entry":
            touch="ask" if p["side"]==1 else "bid"
            if q["quote"].get(touch+"_lots",0)>=1 and q["quote"].get(touch,0)>0:
                q["delay_cost_points"]=round(p["side"]*(q["quote"][touch]-p["entry"]),2)
    check=checks[0] if checks else None
    if check:
        check["result"]=json.loads(check.pop("result_json") or "null")
    return dict(books=books,quotes=[q for q in quote_rows if includes(q["trade_date"])],plans=plans,contracts=contracts,
                runtime=runtime[0] if runtime else None,self_check=check,seed_through=seed_data()["through"],start=START)
