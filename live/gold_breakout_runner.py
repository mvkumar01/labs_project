"""Read-only GOLD quote recorder and three-paper-book runner for the MCX dry loop."""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta

import pandas as pd

from labs.engine import gold_breakout_paper as ledger
from live import crudem_runner as mcx
from live.engine import gold_breakout_engine as engine

log = logging.getLogger(__name__)
SESSION_OPEN, FLAT, FINAL = time(9), time(23,15), time(23,56)


def minute(ts):
    return ts.hour * 60 + ts.minute


def stamp(value):
    if value is None:
        return None
    t=pd.Timestamp(value)
    if t.tzinfo is not None:
        t=t.tz_convert("Asia/Kolkata").tz_localize(None)
    return t.to_pydatetime()


def clock_text(value):
    return stamp(value).isoformat(timespec="milliseconds") if value is not None else None


def bars_from(frame):
    return [engine.Bar(minute(stamp(r.ts)),float(r.open),float(r.high),float(r.low),float(r.close),float(r.volume))
            for r in frame.sort_values("ts").itertuples()]


class Feed(mcx.KiteFeed):
    """Kite market-data methods only. GOLD is the 1 kg future, broker unit one lot."""
    def contracts(self):
        today=mcx.now_ist().date()
        if self._master["date"]!=today or not self._master["rows"]:
            rows=[dict(tradingsymbol=r["tradingsymbol"],instrument_token=int(r["instrument_token"]),expiry=str(r["expiry"])[:10])
                  for r in self._kite().instruments("MCX") if r.get("name")=="GOLD" and r.get("instrument_type")=="FUT"
                  and int(r.get("lot_size") or 0)==1 and float(r.get("tick_size") or 0)==1]
            self._master.update(date=today,rows=rows)
        return self._master["rows"]

    def quote(self,symbol):
        key="MCX:"+symbol
        try:
            q=self._kite().quote(key)[key]
            def touch(side):
                levels=(q.get("depth") or {}).get(side) or []
                level=levels[0] if levels else {}
                return float(level.get("price") or 0),int(level.get("quantity") or 0)
            bid,bid_qty=touch("buy"); ask,ask_qty=touch("sell")
            return dict(observed_at=clock_text(mcx.now_ist()),exchange_at=clock_text(q.get("timestamp")),
                        last_trade_at=clock_text(q.get("last_trade_time")),last=float(q.get("last_price") or 0),
                        bid=bid,ask=ask,bid_lots=bid_qty,ask_lots=ask_qty)
        except Exception as exc:
            log.warning("GOLD breakout quote unavailable: %s",type(exc).__name__)
            return None


def _front(contracts, day):
    eligible=[c for c in contracts if c["expiry"]>day.isoformat()]
    return min(eligible,key=lambda c:c["expiry"]) if eligible else None


def freeze_contract(conn, contracts, day, now):
    """Lock today's front contract and its successor before the broker roll date."""
    current = _front(contracts, day)
    if current is None:
        return None
    key = day.isoformat()
    known = conn.execute("SELECT symbol,expiry FROM live_gold_breakout_contracts WHERE effective_date<=? ORDER BY effective_date DESC LIMIT 1", (key,)).fetchone()
    if known and known[1] > key:
        if tuple(known) != (current["tradingsymbol"], current["expiry"]):
            raise ValueError("GOLD front contract differs from frozen roll schedule")
    else:
        if known:
            raise ValueError("GOLD successor contract was not frozen before roll")
        if key.startswith("2026-12") and current["tradingsymbol"] != "GOLD27FEBFUT":
            raise ValueError("Unexpected December GOLD contract")
        conn.execute("INSERT INTO live_gold_breakout_contracts VALUES (?,?,?,?)", (key,current["tradingsymbol"],current["expiry"],now.isoformat()))
    next_contract = _front(contracts, date.fromisoformat(current["expiry"]))
    if next_contract:
        recorded = conn.execute("SELECT symbol,expiry FROM live_gold_breakout_contracts WHERE effective_date=?", (current["expiry"],)).fetchone()
        if recorded and tuple(recorded) != (next_contract["tradingsymbol"],next_contract["expiry"]):
            raise ValueError("GOLD successor differs from frozen roll schedule")
        conn.execute("INSERT OR IGNORE INTO live_gold_breakout_contracts VALUES (?,?,?,?)", (current["expiry"],next_contract["tradingsymbol"],next_contract["expiry"],now.isoformat()))
    conn.commit()
    return current


def cached_frames(start,end):
    from live.gold_runner import cached_history
    return cached_history(start,end)[0]


class SessionData:
    """Unadjusted, same-contract candles, shared by all three books."""
    def __init__(self,feed,cache=cached_frames):
        self.feed,self.cache=feed,cache
        self.day=None; self.contract=None; self.ctx=None; self.bars=[]; self.forming=None
        self.frame=pd.DataFrame(); self.last_request=None

    def _history(self,day,contract,now):
        start=day-timedelta(days=30)
        frames=self.cache(start,day)
        current=frames.get(contract["tradingsymbol"],pd.DataFrame())
        if not current.empty:
            current=current.copy(); current["ts"]=pd.to_datetime(current["ts"])
        prior=current[current["ts"].dt.date<day] if not current.empty else current
        # Read the broker's historical data once when the cached contract has insufficient warmup.
        days=prior["ts"].dt.date.nunique() if not prior.empty else 0
        if days<12 and contract.get("instrument_token"):
            fresh=self.feed.candles(contract["instrument_token"],datetime.combine(start,time()),min(now,datetime.combine(day,time(23,59))))
            current=pd.concat([current,fresh],ignore_index=True)
        if current.empty:return None,pd.DataFrame()
        current["ts"]=pd.to_datetime(current["ts"])
        current=current.drop_duplicates("ts",keep="last").sort_values("ts")
        histories={d:bars_from(g) for d,g in current[current["ts"].dt.date<day].groupby(current["ts"].dt.date)}
        known={d for d,b in histories.items() if engine.traded(b)}
        for f in frames.values():
            if not f.empty:
                known.update(pd.to_datetime(f.loc[f["volume"]>0,"ts"]).dt.date)
        prior_days=sorted(d for d in known if d<day)
        ctx=(engine.context(histories.get(prior_days[-1],[]),[histories[d] for d in prior_days[-12:] if d in histories])
             if prior_days else None)
        return ctx,current[current["ts"].dt.date==day].copy()

    def refresh(self,now):
        day=now.date(); cutoff=now.replace(second=0,microsecond=0)
        if self.day!=day:
            contract=_front(self.feed.contracts(),day)
            if contract is None:return
            # The December book was explicitly frozen on the February contract.
            if day.isoformat().startswith("2026-12") and contract["tradingsymbol"]!="GOLD27FEBFUT":
                raise ValueError("Unexpected December GOLD contract")
            self.ctx,self.frame=self._history(day,contract,now)
            self.day,self.contract=day,contract
            self.last_request=None
        if self.contract is None:return
        maximum=stamp(self.frame["ts"].max()) if not self.frame.empty else None
        if maximum is None or maximum<cutoff or self.forming is None:
            if self.last_request is None or (now-self.last_request).total_seconds()>=2:
                self.last_request=now
                start=max(datetime.combine(day,SESSION_OPEN),maximum-timedelta(minutes=2)) if maximum else datetime.combine(day,SESSION_OPEN)
                fresh=self.feed.candles(self.contract["instrument_token"],start,now)
                if len(fresh):
                    self.frame=pd.concat([self.frame,fresh],ignore_index=True).drop_duplicates("ts",keep="last").sort_values("ts")
        if self.frame.empty:
            self.bars=[]; self.forming=None
            return
        self.bars=bars_from(self.frame[self.frame["ts"]<cutoff])
        current=self.frame[(self.frame["ts"]==cutoff)&(self.frame["volume"]>0)]
        self.forming=bars_from(current)[0] if len(current) else None

    def official(self,day,now,symbol_hint=None):
        # Prefer the pinned contract held that day, including at a roll boundary.
        available=self.feed.contracts()
        if symbol_hint:
            contract=next((c for c in available if c["tradingsymbol"]==symbol_hint),{"tradingsymbol":symbol_hint,"instrument_token":None})
        else:
            contract=self.contract if self.day==day else _front(available,day)
        if contract is None:return None,None,[]
        ctx,bars=self._history(day,contract,now)
        frame=bars
        if contract.get("instrument_token"):
            fresh=self.feed.candles(contract["instrument_token"],datetime.combine(day,SESSION_OPEN),min(now,datetime.combine(day,time(23,59))))
            frame=pd.concat([bars,fresh],ignore_index=True)
        if len(frame):frame=frame.drop_duplicates("ts",keep="last").sort_values("ts")
        return contract["tradingsymbol"],ctx,bars_from(frame) if len(frame) else []


def _fresh(quote,now):
    if not quote or not quote.get("exchange_at") or quote.get("last",0)<=0:
        return False
    observed=stamp(quote.get("observed_at")) or now
    return -2 <= (observed-stamp(quote["exchange_at"])).total_seconds() <= 10


def _touch(quote,side):
    price=quote.get("ask" if side==1 else "bid",0)
    qty=quote.get("ask_lots" if side==1 else "bid_lots",0)
    return float(price) if price>0 and qty>=1 else None


class Runner:
    def __init__(self,feed=None,data=None):
        self.feed=feed or Feed()
        self.data=data or SessionData(self.feed)
        self.contract_day=None
        self.final_attempts={}
        self.last_heartbeat=None
        self.last_runtime_state=None
        self.last_quote_at=None
        self.runtime_state="starting"
        self.startup_error=None

    def _freeze(self,now,conn,month):
        if ledger.month_plan(conn,month) is not None:return
        # A new month's parameters may only be created before its first trading session.
        if now.date().isoformat().startswith(month) and now.time()>=SESSION_OPEN:return
        first=date.fromisoformat(month+"-01")
        if now.date()>first:return
        # All weekdays after forward recording started in the preceding month must have been assessed.
        assessed={r[0]:r[1] for r in conn.execute("SELECT trade_date,status FROM live_gold_breakout_calibration")}
        previous=first-timedelta(days=1)
        while previous.isoformat()>=ledger.START and previous.isoformat()[:7]==engine.month_before(month,1):
            if previous.weekday()<5 and assessed.get(previous.isoformat()) not in ("complete","no_market","short_session"):
                return
            previous-=timedelta(days=1)
        records=ledger.calibration_records(conn)
        if not records or not any(r["date"].startswith(engine.month_before(month,1)) for r in records):return
        prior=ledger.month_plan(conn,engine.month_before(month,1))
        plan=engine.calibrate(month,records,prior)
        if len(plan["refresh"])!=2:return
        ledger.freeze_month(conn,month,plan,now)
        log.info("Gold breakout frozen exits for %s",month)

    def _record_samples(self,row,quote,now,conn):
        market=row.get("market")
        if not market:return
        observed=stamp(quote.get("observed_at")) if quote else None
        since=((observed or now)-stamp(market["entry_at"])).total_seconds()
        existing=ledger.sampled(conn,row)
        for offset in ledger.OFFSETS[1:]:
            if offset not in existing and since>=offset:
                good=since-offset<=5 and _fresh(quote,now)
                ledger.store_quote(conn,row,"entry",offset,quote if good else None,"observed" if good else "missed_sample")

    def _enter(self,row,signal,quote,now,conn,monthly):
        side=signal["side"]
        row["decision"]=signal.copy()
        row["decision"].update(decision_at=now.isoformat(),entry_reference=(self.data.forming.open if self.data.forming else quote["last"]),
                               reference_source="forming_open" if self.data.forming else "observed_last")
        reference=row["decision"]["entry_reference"]
        if not engine.aligned(signal,reference):
            row.update(status="no_trade",reason="against_cpr"); return
        if row["book"]=="refined" and not engine.approved(signal):
            row.update(status="no_trade",reason="refined_filter");return
        if row["book"]!="champion" and monthly is None:
            row.update(status="blocked",reason="monthly_parameters_not_frozen");return
        plan=engine.plan_for(row["book"],signal,monthly or {})
        fill=_touch(quote,side)
        ledger.store_quote(conn,row,"entry",0,quote,"observed" if fill else "no_depth")
        if plan is None or fill is None:
            row.update(status="missed_entry",reason="no_executable_quote" if fill is None else "plan_missing");return
        seen=stamp(quote["observed_at"])
        if minute(seen)>engine.LAST_ENTRY:
            row.update(status="missed_entry",reason="quote_after_cutoff");return
        end=datetime.combine(now.date(),time())+timedelta(minutes=signal["trigger_minute"]+1)
        row["market"]=dict(side=side,entry=fill,entry_at=seen.isoformat(),entry_minute=minute(seen),
                           delay_s=round((seen-end).total_seconds(),3),plan=engine.asdict(plan),peak=0,distance=-plan.stop,
                           last_minute=minute(seen),last_price=quote["last"],exit=None,net=None)
        row.update(status="open",reason=None)

    def _manage(self,row,quote,now,conn):
        pos=row.get("market")
        if not pos or pos.get("exit") is not None or not _fresh(quote,now):return
        side=pos["side"]; plan=engine.ExitPlan(**pos["plan"]); price=quote["last"]
        now=stamp(quote["observed_at"])
        current=minute(now); previous=pos["last_minute"]
        was_late=row["trade_date"]!=now.date().isoformat()
        pending=pos.get("pending_exit")
        reason=pending["reason"] if pending else "missed_flat" if was_late else "time" if current>=engine.FLAT else None
        stalled=False
        if current!=previous and not was_late:
            pos["distance"]=engine.protection(plan,pos["peak"],pos["distance"])
            completed=[b for b in self.data.bars if previous<=b.minute<current and b.volume>0]
            signal=row.get("decision") or {}
            stalled=bool(completed and row["book"]=="refined" and side==-1 and signal.get("prior_range_pct",0)>=2.25
                         and completed[-1].minute-pos["entry_minute"]+1>=20 and pos["peak"]<150
                         and side*(completed[-1].close-pos["entry"])<=-50)
            pos["last_minute"]=current
        stop=pos["entry"]+side*pos["distance"]; target=pos["entry"]+side*plan.target
        if reason is None:
            if side*(price-stop)<=0:reason="stop" if pos["distance"]==-plan.stop else "trail"
            elif stalled:reason="early_exit"
            elif side*(price-target)>=0:reason="target"
        if reason:
            if pending is None:
                level=stop if reason in ("stop","trail") else target if reason=="target" else price
                pending=dict(reason=reason,level=level,triggered_at=quote["observed_at"])
                pos["pending_exit"]=pending
            fill=_touch(quote,-side)
            if fill is None:
                ledger.store_quote(conn,row,"exit_signal",0,quote,"no_depth")
                return
            pos.update(exit=fill,exit_at=quote["observed_at"],exit_reason=reason,exit_level=pending["level"],
                       exit_delay_s=round((now-stamp(pending["triggered_at"])).total_seconds(),3),
                       net=engine.net(side,pos["entry"],fill))
            ledger.store_quote(conn,row,"exit",0,quote,"observed")
            row.update(status="closed",reason=reason)
        else:
            pos["peak"]=max(pos["peak"],side*(price-pos["entry"]))
        pos["last_price"]=price

    def _finalize(self,day,now,conn):
        key=day.isoformat()
        prior=conn.execute("SELECT status FROM live_gold_breakout_calibration WHERE trade_date=?",(key,)).fetchone()
        if prior and prior[0] in ("complete","no_market","short_session"):return
        last=self.final_attempts.get(key)
        if last and (now-last).total_seconds()<300:return
        self.final_attempts[key]=now
        old={r["book"]:r for r in ledger.read_days(conn,key)}
        pinned=next((r["symbol"] for r in old.values() if r.get("symbol")),None)
        if not pinned:
            scheduled=conn.execute("SELECT symbol FROM live_gold_breakout_contracts WHERE effective_date<=? AND expiry>? ORDER BY effective_date DESC LIMIT 1",(key,key)).fetchone()
            pinned=scheduled[0] if scheduled else None
        symbol,ctx,bars=self.data.official(day,now,pinned)
        valid=bool(ctx and engine.eligible(bars))
        # An empty/part-session response could be a holiday or a data outage. Keep it visible;
        # only a complete session (or a documented short session) enters the calibration ledger.
        positive=engine.traded(bars)
        short=bool(positive and positive[0].minute>engine.OPEN+30 and positive[-1].minute>=1390)
        status="complete" if valid else "short_session" if short else "no_market" if not positive else "incomplete"
        signal,reason=engine.official_signal(bars,ctx) if valid else (None,status)
        record=dict(date=key,signal=signal)
        conn.execute("""INSERT INTO live_gold_breakout_calibration VALUES (?,?,?,?,?) ON CONFLICT(trade_date) DO UPDATE SET
                     symbol=excluded.symbol,status=excluded.status,record_json=excluded.record_json,updated_at=excluded.updated_at""",
                     (key,symbol,status,ledger.jsonify(record) if valid else None,now.isoformat()))
        monthly=ledger.month_plan(conn,key[:7])
        for book in engine.BOOKS:
            row=old.get(book,ledger.blank(key,book,symbol))
            if row.get("symbol") and symbol and row["symbol"]!=symbol:
                row["replay_status"]="contract_mismatch"
                ledger.save_day(conn,row,now);continue
            row["market_session"]=int(valid or bool(row.get("market")))
            if not valid:
                row["replay_status"]=status
                if row["status"]=="waiting":row.update(status="data_issue",reason=status)
            else:
                plan=engine.plan_for(book,signal,monthly or {}) if signal and (monthly or book=="champion") else None
                result=engine.replay(signal,plan,refined=book=="refined") if plan else None
                row["test"]=result
                market=row.get("market"); decision=row.get("decision")
                if signal and monthly is None and book!="champion":
                    row["replay_status"]="monthly_parameters_not_frozen"
                elif result and market and decision:
                    same=(market["side"]==result["side"] and decision["trigger_minute"]==signal["trigger_minute"]
                          and market["entry_minute"]==result["entry_minute"] and market["plan"]==engine.asdict(plan))
                    row["replay_status"]="matched" if same else "signal_or_plan_mismatch"
                elif bool(result)!=bool(market):row["replay_status"]="missed_or_extra_trade"
                else:row["replay_status"]="matched_no_trade"
                if row["status"]=="waiting":
                    row.update(status="missed_entry" if result else "no_trade",reason="runner_missed" if result else reason or "filtered")
                elif result and not market and row.get("reason")=="entry_cutoff":
                    row.update(status="missed_entry",reason="runner_missed")
            ledger.save_day(conn,row,now)
        ledger.update_halts(conn,now);conn.commit()

    def step(self,now,conn):
        now=stamp(now)
        detail=self.startup_error
        try:
            self._step(now,conn)
        except Exception as exc:
            conn.rollback()
            self.runtime_state="error"
            detail=type(exc).__name__
            raise
        finally:
            # Persist a health signal even while the venue is closed, independently of trades.
            if (self.last_heartbeat is None or self.last_runtime_state!=self.runtime_state
                    or (now-self.last_heartbeat).total_seconds()>=30):
                contract=getattr(self.data,"contract",None)
                ledger.heartbeat(conn,now,self.runtime_state,contract.get("tradingsymbol") if contract else None,
                                 detail,self.last_quote_at)
                self.last_heartbeat=now
                self.last_runtime_state=self.runtime_state

    def _step(self,now,conn):
        now=stamp(now); day=now.date().isoformat()
        if self.startup_error:
            self.runtime_state="self_check_failed"
            return
        self.runtime_state="scheduled" if day<ledger.START else "market_closed"
        if day<ledger.START:return
        # Recover unfinished official days without fabricating real-time quote observations.
        if now.time()<SESSION_OPEN or now.time()>=FINAL:
            start=date.fromisoformat(ledger.START)
            limit=now.date() if now.time()>=FINAL else now.date()-timedelta(days=1)
            while start<=limit:
                if start.weekday()<5:self._finalize(start,now,conn)
                start+=timedelta(days=1)
            if now.time()<SESSION_OPEN:self._freeze(now,conn,day[:7])
            tomorrow=now.date()+timedelta(days=1)
            if now.time()>=FINAL and tomorrow.month!=now.month:self._freeze(now,conn,tomorrow.isoformat()[:7])
        if now.weekday()>=5 or not SESSION_OPEN<=now.time()<FINAL:return
        self.runtime_state="monitoring"
        monthly=ledger.month_plan(conn,day[:7])
        old=ledger.read_days(conn)
        rows={r["book"]:r for r in old if r["trade_date"]==day}
        past=[r for r in old if r["trade_date"]!=day and r["status"]=="open"]
        if len(rows)==len(engine.BOOKS) and not past:
            needed=any(r["status"] in ("waiting","open") or (r.get("market") and len(ledger.sampled(conn,r))<len(ledger.OFFSETS)) for r in rows.values())
            if not needed:return
        for row in past:
            quote=self.feed.quote(row["symbol"]);self._manage(row,quote,now,conn);ledger.save_day(conn,row,now)
        if past:conn.commit()
        self.data.refresh(now)
        if not self.data.contract or not self.data.ctx:
            self.runtime_state="awaiting_candles"
            return
        symbol=self.data.contract["tradingsymbol"]
        if self.contract_day!=day:
            locked=freeze_contract(conn,self.feed.contracts(),now.date(),now)
            if not locked or locked["tradingsymbol"]!=symbol:return
            self.contract_day=day
        opening=[b for b in self.data.bars if engine.OPEN<=b.minute<engine.RANGE_END]
        ready=(len(opening)==engine.RANGE_END-engine.OPEN and any(b.minute<engine.OPEN+5 and b.volume>0 for b in opening))
        signal=engine.first_breakout(self.data.bars,self.data.ctx) if ready else None
        market_exists=bool(engine.traded(self.data.bars))
        if not market_exists:return
        for book in engine.BOOKS:
            rows.setdefault(book,ledger.blank(day,book,symbol))
        waiting=any(r["status"]=="waiting" for r in rows.values())
        watching=any(r["status"]=="open" or (r.get("market") and len(ledger.sampled(conn,r))<len(ledger.OFFSETS)) for r in rows.values())
        quote=self.feed.quote(symbol) if (signal and waiting) or watching else None
        if quote:
            self.last_quote_at=quote.get("observed_at")
        halts=dict(conn.execute("SELECT book,reason FROM live_gold_breakout_halts"))
        for book,row in rows.items():
            before=ledger.jsonify(row)
            row["market_session"]=1
            if row.get("symbol")!=symbol:
                row.update(status="blocked",reason="contract_changed_intraday")
            elif row["status"]=="waiting":
                if book in halts:row.update(status="halted",reason=halts[book])
                elif any(r["book"]==book and r["status"]=="open" for r in past):row.update(status="blocked",reason="previous_position_unresolved")
                elif minute(now)>engine.LAST_ENTRY:row.update(status="no_trade" if ready else "data_issue",reason="entry_cutoff" if ready else "opening_candles_incomplete")
                elif signal:
                    later=[b for b in self.data.bars if b.minute>signal["trigger_minute"] and b.volume>0]
                    if later:row.update(status="missed_entry",reason="first_traded_minute_already_closed",decision=signal)
                    elif _fresh(quote,now) and quote.get("last_trade_at"):
                        fresh_trade=stamp(quote["last_trade_at"])
                        if fresh_trade.date()==now.date() and minute(fresh_trade)>signal["trigger_minute"]:
                            self._enter(row,signal,quote,now,conn,monthly)
            if row["status"]=="open":self._manage(row,quote,now,conn)
            self._record_samples(row,quote,now,conn)
            if before!=ledger.jsonify(row) or not any(r["book"]==book and r["trade_date"]==day for r in old):
                ledger.save_day(conn,row,now)
        ledger.update_halts(conn,now);conn.commit()
