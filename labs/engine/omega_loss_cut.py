"""Omega 3 · early loss cut (paper only; never calls a broker order API). Vipin 2026-11-29: "Yes update it as another
paper bot. With less confusing names." Research: alphaIMB research/experiments/2026-11-24_omega_unseen_2025q2
(loser_anatomy.py, loser_anatomy2.py, entry_filters.py part B, div30_nov26_bhav.py; SHORTLIST.md 'DIV-30').

What it is: Nifty Omega 3 exactly (the Nifty Omega tab's rules, replayed on the same recorded quotes) plus ONE extra
exit on the day's first trade:

  cut    on a 5-min mark at least 30 minutes after the first trade's signal mark, sell every lot still held when
         BOTH  NIFTY is 20+ points against the trade, measured from NIFTY at the signal mark
               (CALL: spot <= E - 20, PUT: spot >= E + 20; E and spot = close of the 1-min bar labelled with the mark)
         AND   alpha has moved 10+ points further the trade's way since the signal mark (CALL: alpha >= entry alpha
               + 10, PUT: alpha <= entry alpha - 10), |alpha| <= 200.
         Price going one way while the OI keeps leaning the other way: the research's 'divergence' losers.
         Decided on the mark, sold at the next minute's bid like every Omega exit (reason 'loss_cut'). A target,
         alpha, snap or end-of-day exit that takes all lots first wins.
  rest   only the first trade changes. The day's later Omega 3 trades (the fresh entry after a snap exit, the PUT
         re-entry) are kept exactly as Omega 3 has them, as in the research (day = Omega 3 day - plain first trade
         + cut first trade).

Evidence (in-sample; the rule was picked on these data): research engine, 326 Omega 3 first trades 2025-01..2026-11,
cuts 15 (12 of them losers), +Rs 24.9k, positive in both 2025 and 2026, placebo p 0.002. Replayed on the recorded
quotes Jun - 27 Nov 2026 with the Omega 3 rules of each date (this module, 2026-11-29): fires twice, 19 Aug -1,837 and
26 Nov +2,518 (Omega 3 -6,611 -> -4,092), net +Rs 682. (13 Nov's -3,009 PUT ran under the pre-16-Nov rules; under the
Omega 3 rules that Friday 12:20 signal is not taken, so it is not a cut day here.)

Forward paper starts START. Sessions before it are a BACKFILL replayed with the rules Omega 3 had on each date (so the
backfill differs from the Nifty Omega tab only by the cut) and are labelled backfill.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from labs.engine import bn_alpha_tracker as core, nifty_omega_book as ob, nna_tracker as nna, \
    nna_twins_tracker as twins, tick_replay
from live.engine import nifty_omega as omega
from storage.db import get_conn

KEY = 'omega_loss_cut'
LABEL = 'Omega 3 · early loss cut'
START = '2026-11-30'
REASON = 'loss_cut'
HOLD_MIN, AGAINST_PTS, ALPHA_PTS, ALPHA_MAX = 30, 20.0, 10.0, 200.0
RULE = f'losscut-hold{HOLD_MIN}-against{AGAINST_PTS:g}-alpha{ALPHA_PTS:g}'
BACKFILL_START = ob.BACKFILL_START


def _omega_abi(day):
    """The Omega 3 rule set the Nifty Omega book uses on `day` (its own strategy_version)."""
    if day < omega.START:
        return ob.BACKFILL_VERSION
    if day < omega.SNAP_START:
        return omega.PRE_SNAP_ABI
    return omega.PRE_RECAL_ABI if day >= omega.LATE_START else omega.SNAP_ABI


def book(day):
    version = f'{RULE}|{_omega_abi(day)}' + ('+backfill' if day < START else '')
    return twins.Twin(KEY, LABEL, 2, omega.PREMIUM_TARGETS[0], omega.ADVERSE[1], False, version, {})


def mark_spot(data, mark):
    """NIFTY at a 5-min mark: the close of the one-minute bar labelled with the mark (the research's mark spot)."""
    bar = data['bars'].get(mark)
    return float(bar[3]) if bar is not None else None


def cut_minute(data, signal, asof):
    """The first 5-min mark on which the loss cut holds for a trade signalled on `signal` (mark, side, ATM), or None.
    Only marks up to `asof` are looked at."""
    mark, side = signal[0], signal[1]
    e, a0 = mark_spot(data, mark), data['alpha'].get(mark)
    if e is None or a0 is None:
        return None
    for m in sorted(data['alpha']):
        if m > asof:
            break
        if m - mark < timedelta(minutes=HOLD_MIN):
            continue
        a, x = data['alpha'][m], mark_spot(data, m)
        if x is None or a is None or abs(a) > ALPHA_MAX:
            continue
        if side*(e - x) >= AGAINST_PTS and side*(a - a0) >= ALPHA_PTS:
            return m
    return None


def replay(day, data, asof, snap=None, late=None):
    """(trades, cut mark or None). Omega 3's day (labs.engine.nifty_omega_book.replay, same defaults by date) with the
    first trade re-run under the loss cut when the cut fires before that trade is flat."""
    snap = day >= omega.SNAP_START if snap is None else snap
    late = day >= omega.LATE_START if late is None else late
    base = ob.replay(day, data, asof, snap=snap, late=late)
    if not base:
        return base, None
    signal = omega.first_signal(data, day, asof, late=late)
    cut = cut_minute(data, signal, asof) if signal is not None else None
    if cut is None:
        return base, None
    first, _ = ob._trade(day, data, asof, signal, snap, cut=cut, cut_reason=REASON)
    same = lambda a, b: all(a.get(k) == b.get(k) for k in ('status', 'exit_ts', 'lotA_ts', 'lotA_bid', 'exit_bid'))  # noqa: E731
    if first is None or same(first, base[0]):
        return base, None                       # the trade was flat before the cut (or the cut sale is not due yet)
    return [first] + base[1:], cut


def _record(day, asof):
    data = omega.snapshots(day, asof, recal=False)   # Omega 3 on the official close, as built
    trades, cut = replay(day, data, asof)
    marks = sorted(data['alpha'])
    inp = dict(expiry=data['expiry'], range_lo=data['range_lo'], range_hi=data['range_hi'],
               marks=marks, alpha=[data['alpha'][mark] for mark in marks],
               spot=[data['bars'].get(mark-omega.MINUTE, (0, 0, 0, 0))[3] for mark in marks],
               session_done=asof.time() >= time(15, 26) and not any(t['status'] == 'open' for t in trades))
    result = dict(data, inp=inp, trades=trades, vix_open=None, vix_source=None, replay=tick_replay.ONE_MINUTE)
    conn = get_conn()
    try:
        twins._ensure_tables(conn, KEY)
        twins._save(conn, day, book(day), result)
    finally:
        conn.close()
    return dict(trades=len(trades), net_rs=sum(t['net_rs'] or 0 for t in trades),
                cut=cut.strftime('%H:%M') if cut else None)


def run_paper_day(trade_date=None, now=None):
    now = now or datetime.now(core.IST)
    asof = now.astimezone(core.IST).replace(tzinfo=None) if now.tzinfo else now
    day = trade_date or asof.date().isoformat()
    if day < START:
        return None
    return _record(day, asof)


def run_backfill(start=BACKFILL_START, end=None, sessions=None):
    """BACKFILL of the sessions before START, each replayed to 15:30. A session whose inputs are missing is saved as
    'unavailable' with the reason. Returns {'done': {day: result}, 'failed': {day: reason}}."""
    last = (date.fromisoformat(START)-timedelta(days=1)).isoformat()
    end = min(end or last, last)
    days = sessions(start, end) if sessions else nna.sessions_with_quotes(start, end)
    done, failed = {}, {}
    for day in days:
        if day >= START:
            continue
        try:
            done[day] = _record(day, datetime.combine(date.fromisoformat(day), time(15, 30)))
        except Exception as exc:                    # one bad session must not stop the backfill
            failed[day] = f'{type(exc).__name__}: {exc}'
            conn = get_conn()
            try:
                twins._ensure_tables(conn, KEY)
                twins._save(conn, day, book(day), None, error=failed[day])
            finally:
                conn.close()
    return dict(done=done, failed=failed)


def tab_data(conn, date_clause='', date_params=()):
    """The tab's rows, with Omega 3's own net for the same day next to each (so the cut's effect reads directly)."""
    twins._ensure_tables(conn, KEY)
    twins._ensure_tables(conn, omega.KEY)
    rows, trades, stats = core.tab_data(conn, date_clause, date_params, prefix=KEY, first_unseen=START,
                                        extra={'label': LABEL, 'key': KEY, 'backfill_before': START})
    omega_net = dict(conn.execute(f'SELECT trade_date, net_rs FROM {omega.KEY}_daily').fetchall())
    cuts = {}
    for t in trades:
        if t.get('exit_reason') == REASON:
            cuts[t['trade_date']] = (t.get('exit_ts') or '')[11:16]
    for r in rows:
        o = omega_net.get(r['trade_date'])
        r['omega_net'] = o
        r['cut_at'] = cuts.get(r['trade_date'])
        r['vs_omega'] = round((r.get('net_rs') or 0) - o, 2) if o is not None else None
    fired = [r for r in rows if r['cut_at']]
    stats = dict(stats or {}, cuts=len(fired), cut_effect=round(sum(r['vs_omega'] or 0 for r in fired), 2))
    return rows, trades, stats
