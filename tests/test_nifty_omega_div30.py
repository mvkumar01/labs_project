import json
import sqlite3
from datetime import timedelta

import pytest

from labs.engine import nifty_omega_book as book, tick_replay
from live.engine import nifty_omega as omega
from tests.test_nifty_omega_refinements import DAY, session, t
from tests.test_nifty_omega_snap_exit import Live, open_put, put_snap_day


SIGNAL, FIRST, SECOND, FILL = (t(DAY, hm) for hm in ('10:00', '10:30', '10:35', '10:36'))


def div_data(side=1, partial=False):
    quotes = {(t(DAY, '10:10'), 24000, 'ce'): (114.0, 115.0)} if partial else None
    data = session(DAY, {SIGNAL: side * 40, FIRST: side * 50, SECOND: side * 55}, ema=side, quotes=quotes)
    data['mark_spot'] = {SIGNAL: 24000.0, FIRST: 24000.0 - side * 20, SECOND: 24000.0 - side * 30}
    return data


@pytest.mark.parametrize('side', [1, -1])
def test_div30_requires_consecutive_qualified_marks(side):
    data = div_data(side)
    assert not omega.div30_exit(data, SIGNAL, FIRST, side)
    assert omega.div30_exit(data, SIGNAL, SECOND, side)
    assert not omega.div30_exit(data, SIGNAL, SECOND + omega.MINUTE, side)
    data['alpha'][FIRST] = 49.9 * side
    assert not omega.div30_exit(data, SIGNAL, SECOND, side)
    data['alpha'][FIRST] = 50 * side
    data['mark_spot'].pop(FIRST)
    assert not omega.div30_exit(data, SIGNAL, SECOND, side)


def test_paper_waits_for_a_fresh_tick_then_exits_only_the_remaining_lot(monkeypatch):
    data = div_data(partial=True)
    seen = []
    tick = FILL + timedelta(seconds=7)

    def bid(day, symbol, fill, asof):
        seen.append((day, symbol, fill))
        return tick, 77.0

    monkeypatch.setattr(book, '_div30_bid', bid)
    earlier = book.replay(DAY, data, FILL, div30=True)[0]
    assert earlier['status'] == 'open' and not seen
    later = book.replay(DAY, data, tick, div30=True)[0]
    assert seen == [(DAY, 'N24000ce', FILL)]
    assert later['lotA_ts'] == t(DAY, '10:11')
    assert (later['exit_ts'], later['exit_bid'], later['exit_reason']) == (tick, 77.0, 'div30')
    assert book.replay(DAY, data, t(DAY, '15:30'))[0]['exit_reason'] == 'eod'


def test_fallback_bid_closes_both_lots_and_does_not_arm_reentry(monkeypatch):
    monkeypatch.setattr(book, '_div30_bid', lambda *args: None)
    [trade] = book.replay(DAY, div_data(-1), t(DAY, '15:30'), div30=True)
    assert (trade['exit_ts'], trade['lotA_ts'], trade['exit_bid'], trade['exit_reason']) == (FILL, FILL, 100.0, 'div30')
    assert omega.after_exit('div30', -1, SECOND, set()) is None


def test_div30_does_not_apply_to_fresh_entry_after_snap():
    data = put_snap_day()
    next_mark, a, b = (t(DAY, hm) for hm in ('10:30', '11:00', '11:05'))
    data['mark_spot'] = {next_mark: 24000.0, a: 23980.0, b: 23975.0}
    data['alpha'].update({a: 50.0, b: 55.0})
    assert omega.div30_exit(data, next_mark, b, 1)
    assert [x['exit_reason'] for x in book.replay(DAY, data, t(DAY, '15:30'), snap=True, div30=True)] == ['snap_oi', 'eod']


@pytest.mark.parametrize('lots', [1, 2])
def test_live_routes_immediately_after_the_mark_becomes_eligible(monkeypatch, lots):
    data = div_data(-1)
    frame = data['frame']
    frame['tradingsymbol'] = frame.strike.astype(str) + frame.type
    state = dict(open_put(), qty=lots * omega.LOT)
    entry = json.dumps(dict(day=DAY, strike=24000, ask=101.0, div30_mark=SIGNAL.isoformat()))
    live = Live(monkeypatch, data, state, {'omega_entry': entry})
    live.run('10:35')
    assert not live.orders
    live.run('10:36')
    assert [(x['action'], x['qty'], x['rule']) for x in live.orders] == [('EXIT', lots * omega.LOT, 'omega_div30')]
    assert live.config['omega_reentry'] == ''


def test_tick_search_never_uses_stale_or_future_quote():
    ticks = object.__new__(tick_replay.DayTicks)
    stamps = [FILL + timedelta(seconds=i) for i in (4, 5, 7, 60)]
    ticks.cache = {'symbol': (stamps, [], [90.0, 0.0, 91.0, 105.0], [])}
    assert ticks.first_bid('symbol', stamps[1], stamps[1], stamps[3]) is None
    assert ticks.first_bid('symbol', stamps[1], stamps[3], stamps[3]) == (stamps[2], 91.0)


def test_v2_tab_has_independent_empty_ledger():
    with sqlite3.connect(':memory:') as conn:
        conn.row_factory = sqlite3.Row
        rows, trades, stats = book.tab_v2_data(conn)
        assert not rows and not trades and stats['label'] == omega.V2_LABEL
        assert {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {
            'nifty_omega_v2_daily', 'nifty_omega_v2_trades'}
