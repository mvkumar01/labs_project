"""Forward Nifty Omega paper ledger. No broker order methods. Rules: live/engine/nifty_omega.py.

BACKFILL: sessions before the forward start (omega.START, 12 Nov 2026) were not traded forward. run_backfill() replays
them after the fact with the current rules on the recorded quotes and stores them with strategy_version
BACKFILL_VERSION; the tab and the trade report label every row dated before omega.START as backfill.

SNAP EXIT: from omega.SNAP_START (23 Nov 2026) the book runs the snap exit and the one fresh entry after it
(omega module notes); sessions before that keep the earlier rules and omega.PRE_SNAP_ABI.

LATE EMA ENTRY: from omega.LATE_START the day's first entry may also come from an EMA-blocked cross confirmed later
(omega module notes); sessions SNAP_START .. LATE_START keep omega.SNAP_ABI.

RECALIBRATED RANGE (from omega.RECAL_START, 3 Dec 2026): both books centre the range on the deep-ITM recalibrated
close and run every rule on every session (Nifty Omega: late EMA + snap; V2: + DIV-30). The whole history from
BACKFILL_START is rebuilt that way by rebuild_step() (paper loop, a few sessions a cycle, once per ABI) and labelled
backfill; the rows it replaces are kept in <key>_daily_pre_recal / <key>_trades_pre_recal.
A full replay costs about a minute of PA CPU a session, so on PA the history is rebuilt elsewhere (rebuild_export, same
code and data) and the paper loop only imports REBUILD_IMPORT; the loop never replays history itself."""
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path

from labs.engine import nna_tracker as nna, nna_twins_tracker as twins, tick_replay
from labs.engine.charges import BROKERAGE_PER_LEG, GST, round_trip_charges
from live.engine import nifty_omega as omega
from config.labs_config import DB_PATH
from storage.db import get_conn

BOOK = twins.Twin(omega.KEY, omega.LABEL, 2, omega.PREMIUM_TARGETS[0], omega.ADVERSE[1], False, omega.ABI, {})
V2_BOOK = twins.Twin(omega.V2_KEY, omega.V2_LABEL, 2, omega.PREMIUM_TARGETS[0], omega.ADVERSE[1], False,
                     omega.V2_ABI, {})
BACKFILL_START = nna.PAPER_START                        # first month with option quotes in the shared archive
BACKFILL_VERSION = omega.PRE_SNAP_ABI+'+backfill'                # sessions before omega.START: the v2 rules
SNAP_BOOK = twins.Twin(omega.KEY, omega.LABEL, 2, omega.PREMIUM_TARGETS[0], omega.ADVERSE[1], False,
                       omega.SNAP_ABI, {})
PRE_SNAP_BOOK = twins.Twin(omega.KEY, omega.LABEL, 2, omega.PREMIUM_TARGETS[0], omega.ADVERSE[1], False,
                           omega.PRE_SNAP_ABI, {})
BACKFILL_BOOK = twins.Twin(omega.KEY, omega.LABEL, 2, omega.PREMIUM_TARGETS[0], omega.ADVERSE[1], False,
                           BACKFILL_VERSION, {})
REBUILT_BOOK = twins.Twin(omega.KEY, omega.LABEL, 2, omega.PREMIUM_TARGETS[0], omega.ADVERSE[1], False,
                          omega.ABI+'+backfill', {})
V2_REBUILT_BOOK = twins.Twin(omega.V2_KEY, omega.V2_LABEL, 2, omega.PREMIUM_TARGETS[0], omega.ADVERSE[1], False,
                             omega.V2_ABI+'+backfill', {})
REBUILD_STATE = Path(DB_PATH).parent / 'omega_recal_rebuild.json'
REBUILD_IMPORT = Path(DB_PATH).parent / 'omega_recal_import.json'   # rows rebuilt off PA (rebuild_export)
REBUILD_BATCH = 3                                       # sessions per paper-loop cycle


def is_backfill(day):
    """True for a session before the forward paper start: its rows are a backfill, not forward paper."""
    return str(day) < omega.RECAL_START


def _div30_bid(day, symbol, fill, asof):
    """First usable recorded bid at or after five seconds from the mark's availability."""
    if tick_replay.ready(day):
        ticks = tick_replay.DayTicks(day)
    elif tick_replay.live_ready(day):
        tick_replay.forget_live(day)
        ticks = tick_replay.DayTicks(day, source='live')
    else:
        return None
    return ticks.first_bid(symbol, fill + timedelta(seconds=5), asof, fill + omega.MINUTE)


def _trade(day, data, asof, signal, snap=True, cut=None, cut_reason='cut', div30=False):
    """One entry on `signal` (mark, side, ATM): both lots at the next minute's ask, lot 1 / lot 2 sold at the
    minute after the bid first reaches ask + 12.5 / + 20, or on an alpha, snap or end-of-day exit.
    cut: a decision minute from which every lot still held is sold at the next minute's bid (reason `cut_reason`)
    when no other exit took them all that minute; None (Omega 3 itself) = no cut. Used by paper books built on
    Omega 3 (labs.engine.omega_loss_cut).
    Returns (trade row or None, (reason, decision minute) of the exit that closed the last lot, or None)."""
    mark, side, atm = signal
    entry = mark+omega.MINUTE
    bar = data['bars'].get(entry)
    if entry > asof or bar is None:
        return None, None
    anchor = float(bar[0])
    strike = omega.pick_strike(data, day, entry, atm, side, anchor)
    quote = omega.contract_quote(data, entry, strike, side)
    if quote is None:
        return None, None
    ask = float(quote.ask)
    lots = list(omega.PREMIUM_TARGETS)
    remaining = list(lots)
    exits = {}
    decision = entry+omega.MINUTE
    end = datetime.combine(entry.date(), time(15,25))
    exit_alpha, closing = None, None
    while remaining and decision <= min(asof, end):
        alpha = data['alpha'].get(decision)
        if decision.minute % 5 == 0 and alpha is None:
            raise omega.core.BnAlphaInputError(f'Omega missing holding alpha {decision:%H:%M}')
        now_q = omega.contract_quote(data, decision, strike, side)
        hit, reason = omega.decide(data, mark, decision, side, float(now_q.bid) if now_q is not None else None,
                                   ask, remaining, decision == end, snap, div30_mark=mark if div30 else None)
        if cut is not None and decision >= cut and len(hit) < len(remaining):
            hit, reason = list(remaining), 'premium' if hit else cut_reason
        if hit:
            fill = decision+omega.MINUTE
            if fill > asof:
                break
            tick = None
            if reason == 'div30':
                if asof < fill + timedelta(seconds=5):
                    break
                tick = _div30_bid(day, quote.tradingsymbol, fill, asof)
            if tick is None:
                bid = omega.contract_quote(data, fill, strike, side)
                if bid is None:
                    if reason == 'div30' and asof < fill + omega.MINUTE:
                        break
                    raise omega.core.BnAlphaInputError(f'Omega missing exit bid {fill:%H:%M}')
                execution, price = fill, float(bid.bid)
            else:
                execution, price = tick
            spot = (data['bars'].get(fill) or data['bars'].get(decision) or (anchor,)*4)[0]
            for target in hit:
                exits[target] = (execution, price, reason, spot)
                remaining.remove(target)
            exit_alpha = alpha
            if not remaining:
                closing = reason, decision
        decision += omega.MINUTE
    a, b = exits.get(lots[0]), exits.get(lots[1])
    closed = a is not None and b is not None
    if closed:
        gross = (a[1]+b[1]-2*ask)*omega.LOT
        if a[0] == b[0]:
            fee = round_trip_charges(ask, b[1], 2*omega.LOT)['raw_total']
        else:
            fee = sum(round_trip_charges(ask, leg[1], omega.LOT)['raw_total'] for leg in (a,b))
            fee -= BROKERAGE_PER_LEG*(1+GST)
    else:
        gross = fee = None
    last = max((x for x in (a, b) if x), key=lambda x: x[0], default=None)
    a_pts = (a[3]-anchor)*side if a else None
    b_pts = (b[3]-anchor)*side if b else None
    return dict(status='closed' if closed else 'open', side='CALL' if side==1 else 'PUT',
                entry_ts=entry, exit_ts=last[0] if closed else None, entry_spot=anchor,
                exit_spot=last[3] if closed else anchor, entry_alpha=data['alpha'][mark], exit_alpha=exit_alpha,
                lotA_ts=a[0] if a else None, lotA_pts=a_pts, lotB_pts=b_pts,
                spot_pts=(a_pts+b_pts)/2 if closed else 0., exit_reason=last[2] if closed else 'holding',
                strike=strike, tradingsymbol=quote.tradingsymbol, entry_ask=ask,
                lotA_bid=a[1] if a else None, exit_bid=b[1] if b else None,
                option_pts=gross/(2*omega.LOT) if closed else None, gross_rs=gross,
                charges_rs=fee, net_rs=round(gross-fee,2) if closed else None,
                qty=2*omega.LOT, lots=2, quote_status='priced' if closed else 'open'), closing


def replay(day, data, asof, snap=None, late=None, div30=False):
    """The day's trades: the first signal that passes the filters; after a snap exit (the first of the day) one
    fresh entry on the next signal; after a PUT loss exit (or a later PUT snap exit) the day's one re-entry.
    snap: run the snap exit (default: sessions from omega.SNAP_START). late: the late EMA first entry (default:
    sessions from omega.LATE_START). div30: the V2 exit, active only on the first attempt."""
    snap = day >= omega.SNAP_START if snap is None else snap
    late = day >= omega.LATE_START if late is None else late
    signal = omega.first_signal(data, day, asof, late=late)
    trades, used = [], set()
    while signal is not None:
        try:
            trade, closing = _trade(day, data, asof, signal, snap, div30=div30 and not trades)
        except omega.core.BnAlphaInputError:
            if not trades:
                raise
            break                               # as the research: a later entry that cannot be priced is not taken
        if trade is None:
            break
        trades.append(trade)
        side = signal[1]
        allowed = omega.after_exit(closing[0], side, closing[1], used) if closing else None
        signal = None
        if allowed is not None:
            kind, mark = allowed
            used.add(kind)
            signal = (omega.fresh_signal(data, day, mark, asof) if kind == 'fresh'
                      else omega.reentry_signal(data, day, side, mark, asof))
    return trades


def _record(day, asof, book, data=None):
    """Replay `day` to `asof` with every rule (late EMA + snap, + DIV-30 for V2) on the recalibrated range; save it."""
    data = data or omega.snapshots(day, asof)
    trades = replay(day, data, asof, snap=True, late=True, div30=book.key == omega.V2_KEY)
    marks = sorted(data['alpha'])
    inp = dict(expiry=data['expiry'], range_lo=data['range_lo'], range_hi=data['range_hi'],
               marks=marks, alpha=[data['alpha'][mark] for mark in marks],
               spot=[data['bars'].get(mark-omega.MINUTE, (0,0,0,0))[3] for mark in marks],
               session_done=asof.time() >= time(15,26) and not any(t['status']=='open' for t in trades))
    result = dict(data, inp=inp, trades=trades, vix_open=None, vix_source=None,
                  replay=tick_replay.ONE_MINUTE)
    conn = get_conn()
    try:
        twins._ensure_tables(conn, book.key)
        twins._save(conn, day, book, result)
    finally:
        conn.close()
    return dict(trades=len(trades), net_rs=sum(t['net_rs'] or 0 for t in trades))


def run_paper_day(trade_date=None, now=None):
    now = now or datetime.now(omega.core.IST)
    asof = now.astimezone(omega.core.IST).replace(tzinfo=None) if now.tzinfo else now
    day = trade_date or asof.date().isoformat()
    if day < omega.RECAL_START:
        return None                                 # history: rebuild_step()
    return _record(day, asof, BOOK)


def run_v2_paper_day(trade_date=None, now=None):
    now = now or datetime.now(omega.core.IST)
    asof = now.astimezone(omega.core.IST).replace(tzinfo=None) if now.tzinfo else now
    day = trade_date or asof.date().isoformat()
    if day >= omega.RECAL_START:
        return _record(day, asof, V2_BOOK)
    return None


def _rebuild_day(day):
    """One past session for both books, on one read of its data. Errors are saved as 'unavailable'."""
    asof = datetime.combine(date.fromisoformat(day), time(15,30))
    error = None
    try:
        data = omega.snapshots(day, asof)
    except Exception as exc:
        data, error = None, f'{type(exc).__name__}: {exc}'
    out = {}
    for book in (REBUILT_BOOK, V2_REBUILT_BOOK):
        if data is not None:
            try:
                out[book.key] = _record(day, asof, book, data)
                continue
            except Exception as exc:
                error = f'{type(exc).__name__}: {exc}'
        conn = get_conn()
        try:
            twins._ensure_tables(conn, book.key)
            twins._save(conn, day, book, None, error=error)
        finally:
            conn.close()
        out[book.key] = dict(error=error)
    return out


def _archive_tables():
    """Keep the rows the rebuild replaces (once): <key>_daily_pre_recal / <key>_trades_pre_recal."""
    conn = get_conn()
    try:
        for key in (omega.KEY, omega.V2_KEY):
            twins._ensure_tables(conn, key)
            for part in ('daily', 'trades'):
                conn.execute(f'CREATE TABLE IF NOT EXISTS {key}_{part}_pre_recal AS SELECT * FROM {key}_{part}')
        conn.commit()
    finally:
        conn.close()


def rebuild_export(path, days):
    """Write the rebuilt rows of `days` (both books, from this database) to `path` for rebuild_import on PA."""
    conn = get_conn()
    try:
        books = {}
        for key in (omega.KEY, omega.V2_KEY):
            out = {}
            for part in ('daily', 'trades'):
                cur = conn.execute(f'SELECT * FROM {key}_{part} WHERE trade_date IN ({",".join("?"*len(days))})', days)
                cols = [c[0] for c in cur.description]
                out[part] = [dict(zip(cols, row)) for row in cur.fetchall()]
            books[key] = out
    finally:
        conn.close()
    Path(path).write_text(json.dumps(dict(abi=omega.ABI, days=list(days), books=books)))


def rebuild_import(payload):
    """Replace every listed session of both books with the payload's rows, in one transaction."""
    conn = get_conn()
    try:
        for key, parts in payload['books'].items():
            if key not in (omega.KEY, omega.V2_KEY):
                raise ValueError(f'not an Omega book: {key}')
            twins._ensure_tables(conn, key)
            for part in ('daily', 'trades'):
                conn.executemany(f'DELETE FROM {key}_{part} WHERE trade_date=?', [(d,) for d in payload['days']])
                for row in parts[part]:
                    cols = list(row)
                    conn.execute(f'INSERT INTO {key}_{part} ({",".join(cols)}) VALUES ({",".join("?"*len(cols))})',
                                 [row[c] for c in cols])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return sum(len(p['daily']) for p in payload['books'].values())


def rebuild_step(now=None, limit=REBUILD_BATCH, sessions=None, replay=False):
    """Rebuild the history (BACKFILL_START .. the day before RECAL_START or today, whichever is earlier) with the
    recalibrated range and every rule, `limit` sessions a call, once per omega.ABI (state in REBUILD_STATE).
    Returns None when there is nothing left to do."""
    now = now or datetime.now(omega.core.IST)
    today = (now.astimezone(omega.core.IST) if now.tzinfo else now).date()
    state = json.loads(REBUILD_STATE.read_text()) if REBUILD_STATE.is_file() else {}
    if state.get('abi') != omega.ABI:
        state = dict(abi=omega.ABI, done=[], archived=False)
    if state.get('complete'):
        return None
    if not state['archived']:
        _archive_tables()
        state['archived'] = True
        REBUILD_STATE.write_text(json.dumps(state))
    if REBUILD_IMPORT.is_file():
        payload = json.loads(REBUILD_IMPORT.read_text())
        if payload.get('abi') != omega.ABI:
            return dict(import_refused=f"abi {payload.get('abi')}")
        n = rebuild_import(payload)
        state.update(complete=True, imported=len(payload['days']))
        REBUILD_STATE.write_text(json.dumps(state))
        REBUILD_IMPORT.rename(REBUILD_IMPORT.with_suffix('.imported.json'))
        return dict(imported_days=len(payload['days']), rows=n)
    if not replay:
        return None                                 # waiting for REBUILD_IMPORT (no history replay on PA)
    last = (min(today, date.fromisoformat(omega.RECAL_START))-timedelta(days=1)).isoformat()
    days = sessions(BACKFILL_START, last) if sessions else nna.sessions_with_quotes(BACKFILL_START, last)
    todo = [d for d in days if d not in state['done']]
    results = {}
    for day in todo[:limit]:
        results[day] = _rebuild_day(day)
        state['done'].append(day)
    state['complete'] = len(todo) <= limit
    REBUILD_STATE.write_text(json.dumps(state))
    return dict(rebuilt=len(results), left=max(len(todo)-limit, 0), last=max(results) if results else None)


def run_backfill(start=BACKFILL_START, end=None, sessions=None):
    """BACKFILL of the sessions before omega.START: each replayed to 15:30 with the current rules and saved with
    BACKFILL_VERSION. Forward sessions (omega.START on) are never touched. A session whose inputs are missing is
    saved as 'unavailable' with the reason. Returns {'done': {day: result}, 'failed': {day: reason}}."""
    last = (date.fromisoformat(omega.START)-timedelta(days=1)).isoformat()
    end = min(end or last, last)
    days = sessions(start, end) if sessions else nna.sessions_with_quotes(start, end)
    done, failed = {}, {}
    for day in days:
        if not is_backfill(day):
            continue
        try:
            done[day] = _record(day, datetime.combine(date.fromisoformat(day), time(15,30)), BACKFILL_BOOK)
        except Exception as exc:                    # one bad session must not stop the backfill
            failed[day] = f'{type(exc).__name__}: {exc}'
            conn = get_conn()
            try:
                twins._ensure_tables(conn, omega.KEY)
                twins._save(conn, day, BACKFILL_BOOK, None, error=failed[day])
            finally:
                conn.close()
    return dict(done=done, failed=failed)


def tab_data(conn, date_clause='', date_params=()):
    twins._ensure_tables(conn, omega.KEY)
    return omega.core.tab_data(conn, date_clause, date_params, prefix=omega.KEY,
                               first_unseen=omega.RECAL_START, extra={'label':omega.LABEL, 'backfill_before':omega.RECAL_START})


def tab_v2_data(conn, date_clause='', date_params=()):
    twins._ensure_tables(conn, omega.V2_KEY)
    rows, trades, stats = omega.core.tab_data(conn, date_clause, date_params, prefix=omega.V2_KEY,
                                             first_unseen=omega.RECAL_START)
    return rows, trades, dict(stats, label=omega.V2_LABEL, start=omega.RECAL_START, backfill_before=omega.RECAL_START)
