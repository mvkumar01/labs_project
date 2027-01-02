"""Crypto taker flow + long-or-cash trend with the 1.5 size ceiling: rule, ledger, tab and wiring, on made-up panels.
Parity with the research on real panels is checked outside the suite (alphaIMB research/experiments/
2027-01-02_flow_btc_improve/parity_labs.py): 91 of 91 days 1 Jun - 30 Aug 2026 within 6e-16 a day, weights within 2e-14."""
from __future__ import annotations

import ast
import json
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from labs.engine import crypto_flowcash_engine as engine
from labs.engine import crypto_flowcash_tracker as book

ROOT = Path(__file__).resolve().parents[1]
DAYS, START = 130, "2026-07-01"
COINS = ["BTCUSDT", "ETHUSDT"] + [f"ZZ{i:02d}USDT" for i in range(18)]


@pytest.fixture(scope="module")
def panels():
    idx = pd.date_range("2026-03-01 01:00", periods=DAYS * 24 + 1, freq="h", tz="UTC")
    rng = np.random.default_rng(3)
    drift = np.linspace(-0.0002, 0.0002, len(COINS)); drift[:2] = 0.0003
    close = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.006, (len(idx), len(COINS))) + drift, axis=0)), idx, COINS)
    volume = pd.DataFrame(rng.uniform(5e5, 1.5e6, close.shape) * np.linspace(3, 1, len(COINS)), idx, COINS)
    taker = volume * rng.uniform(0.42, 0.58, close.shape)
    funding = pd.DataFrame(np.nan, idx, COINS)
    funding.loc[idx.hour % 8 == 0] = 0.0001
    return close, volume, taker, funding


def _everything(panels, until=None):
    close, volume, taker, funding = (p if until is None else p.loc[:until] for p in panels)
    allowed = pd.DataFrame(True, close.index[close.index.hour == 0], close.columns)
    d = engine.to_daily(close, volume, taker, allowed)
    flow, eligible = engine.flow_weights(d)
    trend = engine.trend_weights(d["c"])
    paid = engine.funding_marks(funding, flow.index, close.columns)
    return d, flow, eligible, trend, paid, engine.pair(flow, trend, d["px"], paid)


def test_positions_never_use_anything_after_the_trade_hour(panels):
    full = _everything(panels)[-1]["weights"]
    for day in (full.index[75], full.index[110]):
        early = _everything(panels, day + pd.Timedelta(hours=1))[-1]["weights"]
        assert early.index[-1] == day
        pd.testing.assert_frame_equal(early.iloc[-5:], full.loc[early.index[-5:]], check_exact=False, rtol=0, atol=1e-12, check_freq=False)


def test_flow_half_is_balanced_capped_and_seven_days_deep(panels):
    _, flow, eligible, *_ = _everything(panels)
    live = flow.iloc[-20:]
    assert live.sum(axis=1).abs().max() < 0.01                                # as much long as short, but for what the coin cap trims
    assert live.abs().max().max() <= engine.COIN_CAP + 1e-12
    assert eligible.iloc[:29].to_numpy().sum() == 0                           # 30 days of volume and 35 of listing first


def test_a_silent_coin_is_not_picked(panels):
    close, volume, taker, funding = (p.copy() for p in panels)
    day = close.index[close.index.hour == 0][100]
    volume.loc[day - pd.Timedelta(hours=4):day, "ZZ03USDT"] = 0.0
    eligible = _everything((close, volume, taker, funding))[2]
    assert not eligible.at[day, "ZZ03USDT"] and eligible.at[day - pd.Timedelta(days=2), "ZZ03USDT"]


def test_the_shortlist_never_changes_a_pick(panels, monkeypatch):
    close, volume, taker, _ = panels
    monkeypatch.setattr(engine, "TOP", 12)
    allowed = pd.DataFrame(True, close.index[close.index.hour == 0], close.columns)
    names = engine.shortlist(volume, allowed)
    assert 12 <= len(names) < len(COINS)
    full, _ = engine.flow_weights(engine.to_daily(close, volume, taker, allowed))
    short, _ = engine.flow_weights(engine.to_daily(close[names], volume[names], taker[names], allowed[names]))
    pd.testing.assert_frame_equal(full[names], short, check_exact=False, rtol=0, atol=1e-14)
    assert (full.drop(columns=names) == 0).all().all() and short.abs().to_numpy().sum() > 0


def test_trend_is_long_or_cash_and_halved_below_the_slow_average():
    days = pd.date_range("2026-01-01", periods=260, freq="D", tz="UTC")
    fall_then_bounce = np.concatenate([np.linspace(200, 100, 230), np.linspace(101, 125, 30)])
    c = pd.DataFrame({"BTCUSDT": np.linspace(100, 200, 260) * (1 + 0.03 * (np.arange(260) % 2)), "ETHUSDT": fall_then_bounce}, days)
    w = engine.trend_weights(c)
    vol = c.pct_change().rolling(30).std().iloc[-1] * 365 ** 0.5
    assert w["BTCUSDT"].iloc[-1] == pytest.approx(0.5 * min(0.30 / vol["BTCUSDT"], 1))
    assert w["ETHUSDT"].iloc[-1] == pytest.approx(0.5 * 0.5 * min(0.30 / vol["ETHUSDT"], 1))      # above 50, below 200
    assert w["ETHUSDT"].iloc[150] == 0 and (w >= 0).all().all()                                   # falling: cash, never short


def test_the_ceiling_cuts_every_position_alike_and_does_not_feed_back(panels, monkeypatch):
    _, flow, _, trend, paid, free = _everything(panels)
    px = _everything(panels)[0]["px"]
    monkeypatch.setattr(engine, "SIZE_CEILING", 0.3)
    cut = engine.pair(flow, trend, px, paid)
    size = cut["weights"].abs().sum(axis=1)
    assert size.max() == pytest.approx(0.3) and (cut["shrink"] < 1).sum() > 5
    pd.testing.assert_series_equal(cut["k_pair"], free["k_pair"])
    pd.testing.assert_series_equal(cut["size_before"], free["size_before"])
    i = int(np.argmax(cut["shrink"].to_numpy() < 1))
    assert cut["weights"].iloc[i].to_numpy() == pytest.approx((free["weights"].iloc[i] * cut["shrink"].iloc[i] / free["shrink"].iloc[i]).to_numpy())
    assert (cut["flow_part"] + cut["trend_part"] - cut["weights"]).abs().max().max() < 1e-12


def test_ledger_is_price_less_funding_less_cost_from_cash(panels):
    d, _, _, _, paid, p = _everything(panels)
    w = p["weights"].iloc[90:]
    led = engine.ledger(w, d["px"].iloc[90:], paid.iloc[90:])
    f, W = led["frame"], w.to_numpy()
    move = (d["px"].iloc[91].to_numpy() / d["px"].iloc[90].to_numpy()) - 1
    assert f["cost"].iloc[0] == pytest.approx(np.abs(W[0]).sum() * 10 / 1e4)                       # the whole opening trade is paid for
    assert f["gross"].iloc[0] == pytest.approx((W[0] * move).sum())
    assert f["funding"].iloc[0] == pytest.approx(-W[0].sum() * 0.0003)                             # three settlements a day
    assert f["cost"].iloc[1] == pytest.approx(np.abs(W[1] - W[0] * (1 + move)).sum() * 10 / 1e4)
    assert not f["complete"].iloc[-1] and f["complete"].iloc[:-1].all()


@pytest.fixture
def store(panels, tmp_path, monkeypatch):
    where = tmp_path / "panels"
    for name, frame in zip(("close", "quote_volume", "taker_buy", "funding"), panels):
        book.data.save_panel(name, frame, where)
    last = (panels[0].index[-1] - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    book.data.save_manifest({"through": last, "funding_through": last, "late": {}, "intervals": {}, "symbols": COINS}, where)
    monkeypatch.setattr(book, "FORWARD_FROM", START)
    monkeypatch.setattr(book, "SEED", tmp_path / "none.json")
    monkeypatch.setattr(book, "REFERENCE", tmp_path / "ref.csv")
    monkeypatch.setattr(book, "PREMIUM_STORE", tmp_path / "premium")
    return where


def _conn(tmp_path):
    return sqlite3.connect(tmp_path / "labs.db")


def test_only_forward_days_are_kept_and_they_start_at_100000(store, tmp_path):
    conn = _conn(tmp_path)
    res = book.rebuild(conn, store, offline=True)
    rows = conn.execute(f"SELECT decision_date, complete, net, equity, exposure, cost FROM {book.KEY}_daily ORDER BY 1").fetchall()
    assert rows[0][0] == START and res["forward_days"] == len(rows) - 1
    assert rows[0][3] == pytest.approx(100_000 * (1 + rows[0][2]), abs=0.01)
    assert rows[0][5] == pytest.approx(rows[0][4] * 10 / 1e4)
    assert rows[-1][1] == 0 and rows[-1][2] is None                                                # today's hold is still open
    for table in ("daily", "positions", "parity"):                                                  # no warm-up result anywhere
        assert conn.execute(f"SELECT COUNT(*) FROM {book.KEY}_{table} WHERE decision_date<?", (START,)).fetchone()[0] == 0
    assert conn.execute(f"SELECT COUNT(DISTINCT decision_date) FROM {book.KEY}_positions").fetchone()[0] == book.POSITION_DAYS


def test_a_run_before_the_start_keeps_nothing(store, tmp_path, monkeypatch):
    monkeypatch.setattr(book, "FORWARD_FROM", "2027-01-03")
    conn = _conn(tmp_path)
    assert book.rebuild(conn, store, offline=True)["forward_days"] == 0
    got = book.tab_data(conn)
    assert got["rows"] == [] and got["positions"] == [] and got["stats"]["equity"] == 100_000


def test_parity_says_so_when_a_day_differs(store, tmp_path):
    conn = _conn(tmp_path)
    out = book.compute(store, offline=True)
    net = engine.ledger(out["weights"], out["px"], out["paid"])["frame"]["net"]
    days = [d.strftime("%Y-%m-%d") for d in net.index[95:100]]
    book.REFERENCE.write_text("decision_date,net\n" + "".join(f"{d},{net[d]:.17g}\n" for d in days), encoding="utf-8")
    book.rebuild(conn, store, offline=True)
    assert book.parity(conn)["ok"] and book.parity(conn)["match"] == 5
    book.REFERENCE.write_text("decision_date,net\n" + "".join(f"{d},{net[d] + (i == 2) * 1e-4:.17g}\n" for i, d in enumerate(days)), encoding="utf-8")
    book.rebuild(conn, store, offline=True)
    assert not book.parity(conn)["ok"] and book.parity(conn)["match"] == 4


def test_funding_is_estimated_after_the_last_published_month(store, tmp_path):
    manifest = book.data.load_manifest(store)
    manifest["funding_through"] = "2026-06-30"
    book.data.save_manifest(manifest, store)
    funding = book.data.load_panel("funding", store)
    funding.loc["2026-07-01":] = np.nan
    book.data.save_panel("funding", funding, store)
    premium = pd.DataFrame(0.0004, funding.index, COINS)
    book.PREMIUM_STORE.mkdir(parents=True)
    book.data.save_panel("premium", premium, book.PREMIUM_STORE)
    conn = _conn(tmp_path)
    book.rebuild(conn, store, offline=True)
    sources = {r[0] for r in conn.execute(f"SELECT funding_source FROM {book.KEY}_daily")}
    assert sources == {"estimated"}
    assert conn.execute(f"SELECT SUM(ABS(funding)) FROM {book.KEY}_daily").fetchone()[0] > 0


def test_refresh_rebuilds_only_when_the_panels_move(store, tmp_path, monkeypatch):
    calls, real = [], book.rebuild
    monkeypatch.setattr(book, "rebuild", lambda c, *a, **k: calls.append(1) or real(c, *a, offline=True))
    conn = _conn(tmp_path)
    book.refresh(store=store, connection=conn)
    assert book.refresh(store=store, connection=conn) == {"unchanged": True} and len(calls) == 1
    manifest = book.data.load_manifest(store)
    manifest["late"] = {"2026-07-05": ["ZZ01USDT"]}                    # a late file waits for the next day's rebuild
    book.data.save_manifest(manifest, store)
    assert book.refresh(store=store, connection=conn) == {"unchanged": True}
    manifest["through"] = "2026-07-09"
    book.data.save_manifest(manifest, store)
    book.refresh(store=store, connection=conn)
    assert len(calls) == 2


def test_the_tab_opens_empty_and_with_days(store, tmp_path, monkeypatch):
    from flask import Flask

    from labs.services import book_overview_more as more
    from labs.ui.routes import labs_bp
    from storage import db as database
    path = tmp_path / "labs.db"
    monkeypatch.setattr(database, "get_conn", lambda: sqlite3.connect(path))
    from labs.engine import paper_strategy_tracker
    conn = sqlite3.connect(path)
    paper_strategy_tracker._ensure_tables(conn)
    app = Flask(__name__, template_folder=str(ROOT / "templates"), static_folder=str(ROOT / "static"))
    app.register_blueprint(labs_bp)
    page = lambda: app.test_client().get("/labs/live?tab=crypto_xs_flowcash")                     # noqa: E731
    first = page()
    assert first.status_code == 200 and "Crypto flow + cash trend (paper)" in first.get_data(as_text=True)
    book._ensure_tables(conn)
    assert "No forward days yet" in page().get_data(as_text=True)
    book.rebuild(conn, store, offline=True)
    html = page().get_data(as_text=True)
    assert START in html and "Money in positions" in html and "not a proven edge" in html and "Book unavailable" not in html
    card = more._crypto(conn, "2026-07-05", "crypto_xs_flowcash")
    assert card["label"] == "Crypto flow + cash trend" and card["capital"] == pytest.approx(100_000, abs=1) and "On test from" in card["note"]


def test_registered_everywhere_and_the_older_books_still_are():
    from labs.services.book_overview_more import MORE_BOOKS
    from labs.services.live_archive import ARCHIVE_TABS, STOPPED_BOOKS
    from labs.services.strategy_report import SOURCES
    from labs.ui.routes import LIVE_TABS
    for key in ("crypto_xs", "crypto_xs_trend", "crypto_xs_combo", "crypto_xs_flowcash"):
        assert key in LIVE_TABS and key in MORE_BOOKS and SOURCES[key].table == f"{key}_daily" and key not in STOPPED_BOOKS
    assert "crypto_xs_flowcash" not in ARCHIVE_TABS
    loop = (ROOT / "pa_paper_tracker_loop.py").read_text(encoding="utf-8")
    for call in ("run_crypto_xs_live(now)", "run_crypto_trend_live(now)", "run_crypto_flowcash_live(now)"):
        assert loop.count(call) == 1


def test_committed_seed_and_reference():
    seed = json.loads(book.SEED.read_text(encoding="utf-8"))
    assert set(seed["sleeve_returns"]) == {"flow", "trend", "pair"} and set(seed["midnight_close"]) == set(engine.TREND_COINS)
    assert max(d for s in seed["sleeve_returns"].values() for d in s) == "2026-04-30"
    ref = book._reference()
    assert len(ref) == 91 and min(ref) == book.PARITY_FROM and max(ref) == book.PARITY_TO


def test_never_touches_an_exchange_order_api():
    for name in ("crypto_flowcash_engine", "crypto_flowcash_tracker"):
        tree = ast.parse((ROOT / "labs" / "engine" / f"{name}.py").read_text(encoding="utf-8"))
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert names <= {"__future__", "csv", "json", "sqlite3", "threading", "datetime", "pathlib", "numpy", "pandas", "labs.engine",
                         "storage.db", "labs.engine.crypto_xs_tracker", "pyarrow.parquet", "fastparquet"}, names
