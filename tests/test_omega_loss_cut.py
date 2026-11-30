"""Omega 3 · early loss cut (Vipin 2026-11-29): Omega 3 plus one exit on the first trade - after 30 min, NIFTY 20+
against the signal-mark spot while alpha moved 10+ further the trade's way."""
import sqlite3

from labs.engine import nifty_omega_book as ob, nna_twins_tracker as twins, omega_loss_cut as lc, tick_replay
from live.engine import nifty_omega as omega
from tests.test_nifty_omega_refinements import DAY, session, t

END = t(DAY, '15:30')


def put_day(alpha_later=-55.0, drift=0.5, quotes=None):
    """PUT signal on 10:00 (alpha -40, EMA bearish); spot rises `drift` a minute (against a PUT): E = 24022.5 at
    10:00, 24042.5 at 10:40 (20 against). Alpha -40 on every later mark up to 10:35, `alpha_later` from 10:40."""
    marks = {t(DAY, '10:00'): -40.0}
    for hm in ('10:05', '10:10', '10:15', '10:20', '10:25', '10:30', '10:35'):
        marks[t(DAY, hm)] = -40.0
    for h in range(10, 16):
        for m in range(0, 60, 5):
            k = t(DAY, f'{h:02d}:{m:02d}')
            if k >= t(DAY, '10:40') and k <= t(DAY, '15:25'):
                marks[k] = alpha_later
    return session(DAY, marks, drift=drift, ema=-1.0, quotes=quotes)


def test_cut_fires_on_the_first_mark_with_both_conditions():
    data = put_day()
    signal = omega.first_signal(data, DAY, END)
    assert signal[:2] == (t(DAY, '10:00'), -1)
    assert lc.mark_spot(data, t(DAY, '10:00')) == 24022.5
    assert lc.cut_minute(data, signal, END) == t(DAY, '10:40')
    assert lc.cut_minute(data, signal, t(DAY, '10:35')) is None          # nothing after asof is looked at


def test_the_cut_replaces_only_the_first_trade_and_sells_at_the_next_minute_bid():
    data = put_day()
    base = ob.replay(DAY, data, END)
    trades, cut = lc.replay(DAY, data, END)
    assert cut == t(DAY, '10:40') and len(trades) == len(base) == 1
    tr = trades[0]
    assert tr['exit_reason'] == 'loss_cut' and tr['exit_ts'] == t(DAY, '10:41') and tr['lotA_ts'] == t(DAY, '10:41')
    assert tr['entry_ts'] == base[0]['entry_ts'] and tr['entry_ask'] == base[0]['entry_ask']
    assert base[0]['exit_reason'] == 'eod'
    assert tr['exit_bid'] == 100.0 and tr['gross_rs'] == (100.0 + 100.0 - 2*101.0)*omega.LOT


def test_no_cut_without_the_alpha_divergence_or_without_spot_against():
    for data in (put_day(alpha_later=-45.0), put_day(drift=0.0)):   # alpha only +5 our way / spot flat
        trades, cut = lc.replay(DAY, data, END)
        assert cut is None and trades == ob.replay(DAY, data, END)


def test_never_before_30_minutes_in_the_trade():
    data = put_day(drift=3.0)                       # 20 against already by 10:07; alpha diverges from 10:05
    for hm in ('10:05', '10:10', '10:15', '10:20', '10:25', '10:30', '10:35'):
        data['alpha'][t(DAY, hm)] = -55.0
    signal = omega.first_signal(data, DAY, END)
    assert lc.cut_minute(data, signal, END) == t(DAY, '10:30')


def test_alpha_beyond_200_is_ignored():
    data = put_day(alpha_later=-250.0)
    trades, cut = lc.replay(DAY, data, END)
    assert cut is None


def test_a_target_before_the_cut_wins():
    q = {(t(DAY, hm), 24000, 'pe'): (125.0, 126.0) for hm in ('10:10', '10:11')}
    data = put_day(quotes=q)
    base = ob.replay(DAY, data, END)
    trades, cut = lc.replay(DAY, data, END)
    assert base[0]['exit_reason'] == 'premium' and cut is None and trades == base


def test_partial_target_then_cut_takes_the_held_lot():
    q = {(t(DAY, hm), 24000, 'pe'): (114.0, 115.0) for hm in ('10:10', '10:11')}    # lot 1 (+12.5) only
    data = put_day(quotes=q)
    trades, cut = lc.replay(DAY, data, END)
    tr = trades[0]
    assert cut == t(DAY, '10:40') and tr['lotA_ts'] == t(DAY, '10:11') and tr['lotA_bid'] == 114.0
    assert tr['exit_ts'] == t(DAY, '10:41') and tr['exit_reason'] == 'loss_cut'


def test_versions_and_backfill_label():
    assert lc.book('2026-11-30').version == f'{lc.RULE}|{omega.ABI}'
    for day in ('2026-11-13', '2026-10-01', '2026-11-23'):        # backfill: today's rules on every date
        assert lc.book(day).version == f'{lc.RULE}|{omega.ABI}+backfill'


def test_backfill_uses_todays_rules_and_stores_omega_base(monkeypatch):
    class Keep(sqlite3.Connection):
        def close(self):
            pass
    conn = sqlite3.connect(':memory:', factory=Keep)
    data = put_day()
    seen = []
    real = ob.replay
    monkeypatch.setattr(ob, 'replay', lambda *a, **k: seen.append((k.get('snap'), k.get('late'))) or real(*a, **k))
    monkeypatch.setattr(lc.omega, 'snapshots', lambda day, asof: dict(data, expiry='26N24', range_lo=23650,
                        range_hi=24350, prev_close=24000.0, prev_close_date='2026-11-17', prev_close_source='t',
                        baseline_date='2026-11-17'))
    monkeypatch.setattr(lc, 'get_conn', lambda: conn)
    r = lc._record(DAY, END)
    assert seen and all(x == (True, True) for x in seen)
    base = conn.execute('SELECT omega_net, rules FROM omega_loss_cut_base WHERE trade_date=?', (DAY,)).fetchone()
    assert base[1] == omega.ABI and abs(base[0] - r['omega_net']) < 0.01
    rows, _, stats = lc.tab_data(conn)
    assert rows[0]['omega_net'] == base[0] and stats['cuts'] == 1


def _save(conn, key, trades):
    inp = dict(expiry='26N24', range_lo=23650, range_hi=24350, marks=[t(DAY, '10:00')], alpha=[-40.0],
               spot=[24022.5], session_done=True)
    tw = twins.Twin(key, key, 2, 12.5, -20.0, False, 'test', {})
    twins._ensure_tables(conn, key)
    twins._save(conn, DAY, tw, dict(inp=inp, trades=trades, prev_close=24000.0, prev_close_date='2026-11-17',
                                     prev_close_source='test', baseline_date='2026-11-17', vix_open=None,
                                     vix_source=None, replay=tick_replay.ONE_MINUTE))


def test_tab_shows_omega_net_and_the_cut():
    conn = sqlite3.connect(':memory:')
    data = put_day()
    _save(conn, omega.KEY, ob.replay(DAY, data, END))
    _save(conn, lc.KEY, lc.replay(DAY, data, END)[0])
    rows, trades, stats = lc.tab_data(conn)
    r = rows[0]
    assert r['cut_at'] == '10:41' and r['omega_net'] is not None
    assert abs(r['vs_omega'] - (r['net_rs'] - r['omega_net'])) < 0.01
    assert stats['cuts'] == 1 and stats['label'] == lc.LABEL


def test_report_template_and_paper_loop():
    import jinja2
    from labs.services import strategy_report as sr
    assert sr.BACKFILL_BEFORE[lc.KEY] == lc.START and sr.SOURCES[lc.KEY].table == 'omega_loss_cut_trades'
    assert lc.run_paper_day('2026-11-27') is None
    src = open('pa_paper_tracker_loop.py', encoding='utf-8').read()
    assert src.index('("nifty_omega", run_omega_day)') < src.index('("omega_loss_cut", run_omega_loss_cut_day)')
    env = jinja2.Environment(loader=jinja2.FileSystemLoader('templates'))
    html = env.get_template('_omega_loss_cut.html').render(
        nna_tw_stats=dict(label=lc.LABEL, backfill_before=lc.START, trades=2, unseen_trades=1, net_rs=900.0,
                          unseen_net=-100.0, cuts=1, cut_effect=2522.0),
        nna_tw_rows=[dict(trade_date='2026-11-26', status='traded', n_trades=1, net_rs=-4088.5, omega_net=-6610.53,
                          vs_omega=2522.03, cut_at='11:21')],
        nna_tw_trades=[dict(trade_date='2026-11-26', tradingsymbol='X', entry_ts='t', lotA_ts=None, exit_ts=None,
                            exit_reason='loss_cut', net_rs=1.0)])
    assert 'early loss cut' in html and '11:21' in html and '+2522.03' in html and 'loss_cut' in html
    assert html.count('<span class="muted">backfill</span>') == 2


def test_tab_renders_through_the_route(monkeypatch):
    from flask import Flask
    from labs.engine import paper_strategy_tracker
    from labs.ui.routes import labs_bp
    app = Flask(__name__, template_folder='../templates')
    app.register_blueprint(labs_bp)
    conn = sqlite3.connect(':memory:')
    data = put_day()
    _save(conn, omega.KEY, ob.replay(DAY, data, END))
    _save(conn, lc.KEY, lc.replay(DAY, data, END)[0])
    conn.row_factory = sqlite3.Row
    paper_strategy_tracker._ensure_tables(conn)
    monkeypatch.setattr('storage.db.get_conn', lambda: conn)
    html = app.test_client().get(f'/labs/live?tab={lc.KEY}').get_data(as_text=True)
    assert lc.LABEL in html and DAY in html and '10:41' in html and 'loss_cut' in html
