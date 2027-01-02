"""Startup exercise of the deployed paper entry, quote sampling, exit and replay.

All data is synthetic and all writes are confined to a private in-memory SQLite DB.
"""
from datetime import datetime, timedelta
import sqlite3

from labs.engine import gold_breakout_paper as ledger
from live import gold_breakout_runner as runner
from live.engine import gold_breakout_engine as engine


CONTRACTS = [dict(tradingsymbol="GOLD27FEBFUT", instrument_token=1, expiry="2027-02-05"),
             dict(tradingsymbol="GOLD27APRFUT", instrument_token=2, expiry="2027-04-05")]


class RecordedData:
    def __init__(self, bars, ctx):
        self.all_bars, self.ctx = bars, ctx
        self.contract = CONTRACTS[0]
        self.by_minute = {b.minute: b for b in bars}

    def refresh(self, now):
        minute = runner.minute(now)
        self.bars = [b for b in self.all_bars if b.minute < minute]
        self.forming = self.by_minute.get(minute)

    def official(self, day, now, symbol_hint=None):
        return self.contract["tradingsymbol"], self.ctx, self.all_bars


class Quotes:
    def __init__(self, data):
        self.data = data

    def contracts(self):
        return CONTRACTS

    def quote(self, symbol):
        b = self.data.by_minute[runner.minute(self.now)]
        price = b.open if self.now.second < 15 else b.low if self.now.second < 30 else b.high if self.now.second < 45 else b.close
        at = self.now.isoformat()
        return dict(observed_at=at, exchange_at=at, last_trade_at=at, last=price,
                    bid=price-1, ask=price+1, bid_lots=1, ask_lots=1)


def run_check():
    bars = [engine.Bar(m,125000,125010,124990,125000) for m in range(540,550)]
    bars += [engine.Bar(550,125000,125030,125000,125020), engine.Bar(551,125020,125023,125018,125020),
             engine.Bar(552,125020,125600,125020,125590), engine.Bar(553,125590,127500,125590,127500)]
    bars += [engine.Bar(m,127500,127500,127500,127500) for m in range(554,1420)]
    ctx = dict(previous_close=125000,cpr_low=124500,cpr_high=124700,prior_range_pct=1,med=1800)
    data = RecordedData(bars,ctx)
    feed = Quotes(data)
    conn = sqlite3.connect(":memory:")
    try:
        ledger.ensure_schema(conn)
        paper = runner.Runner(feed,data)
        start = datetime.fromisoformat("2026-12-28T09:11:02")
        for elapsed in (0,5,15,30):
            feed.now = start + timedelta(seconds=elapsed)
            paper.step(feed.now,conn)
        opened = ledger.read_days(conn)
        if len(opened)!=3 or any(r["status"]!="open" for r in opened):
            raise RuntimeError("Gold startup exercise failed to open three books")
        paper = runner.Runner(feed,data)  # verify restart from persistent positions
        for elapsed in (60,90,120,150,190):
            feed.now = start + timedelta(seconds=elapsed)
            paper.step(feed.now,conn)
        paper.step(datetime.fromisoformat("2026-12-28T23:56:00"),conn)
        rows = ledger.read_days(conn)
        if len(rows)!=3 or any(r["status"]!="closed" or r["replay_status"]!="matched" for r in rows):
            raise RuntimeError("Gold startup exercise failed to reconcile three books")
        for row in rows:
            if (ledger.sampled(conn,row)!=set(ledger.OFFSETS)
                    or row["market"]["entry"]!=125021 or row["test"]["entry"]!=125021
                    or ledger.execution_gap(row) is None):
                raise RuntimeError("Gold startup exercise failed quote or entry reconciliation")
        quotes = conn.execute("SELECT COUNT(*) FROM live_gold_breakout_quotes").fetchone()[0]
        if quotes!=18 or conn.execute("SELECT COUNT(*) FROM live_gold_breakout_contracts").fetchone()[0]!=2:
            raise RuntimeError("Gold startup exercise failed quote or contract persistence")
        if ledger.tab_data(conn=conn)["runtime"]["state"]!="market_closed":
            raise RuntimeError("Gold startup exercise failed dashboard heartbeat")
        return dict(books=len(rows),matched=len(rows),quote_rows=quotes)
    finally:
        conn.close()
