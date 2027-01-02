"""The books archived on 27 Dec 2026 (21 in the morning, two CRUDEOILM books later): gone from the Overview, still readable, and no longer replayed."""
import ast
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from labs.services import live_archive as arch

ROOT = Path(__file__).resolve().parents[1]
LISTED = {
    "crypto_xs", "crypto_xs_c", "gold_cci", "dry_gold", "gold_cci_v2", "live_gold", "theta_straddle", "theta_iron_fly",
    "live_nifty", "nifty_expiry_sale_B50", "nifty_expiry_sale_B", "proposer_v3_dt35_clock", "live_proposer",
    "proposer_v6_dt25_f125", "proposer_v5_dt25", "proposer_v5", "proposer_v4", "proposer_v3_dt35", "proposer_v3",
    "proposer_px", "sensex_alpha", "crudeoilm_ma20", "crudeoilm_keltner",
}


@pytest.fixture
def client():
    from app import app
    return app.test_client()


def test_the_old_front_page_goes_to_alpha_labs(client):
    for url in ("/labs/", "/"):
        r = client.get(url)
        assert r.status_code == 302 and r.headers["Location"].endswith("/labs/live"), url
    assert client.get("/labs/", follow_redirects=True).status_code == 200


def _cards(skip):
    from labs.services.book_overview import build_overview
    return {c["key"] for c in build_overview(sqlite3.connect(":memory:"), today="2026-12-28", skip=skip)}


def test_exactly_the_listed_cards_leave_the_overview():
    before = _cards(lambda key, tab: key not in LISTED and (tab or key) in arch.ARCHIVE_TABS)
    after = _cards(arch.archived_card)
    assert before - after == LISTED & before and not after - before
    assert LISTED - before <= {"live_gold", "live_nifty", "live_proposer"}          # built only where live.db exists
    assert {"nifty_expiry_sale_A", "crypto_xs_combo", "crypto_xs_trend", "proposer_v6_dt25", "proposer_v6_dt25_ivh",
            "proposer_nifty_v5", "crudem_combo", "dry_crudem"} <= after


def test_archived_tabs_still_open(client):
    from labs.ui.routes import LIVE_TABS
    assert set(arch.ARCHIVE_TABS) <= set(LIVE_TABS)
    for tab in arch.ARCHIVE_TABS:
        assert client.get(f"/labs/live?tab={tab}").status_code == 200, tab
    page = client.get("/labs/live?tab=archive").get_data(as_text=True)
    assert "Sensex V5 2.5%" in page and arch.STOPPED_ON in page
    assert "CRUDEOILM EMA20" in page and page.count("Stopped 14 Oct 2026") == 2


@pytest.mark.parametrize("key", ["crudeoilm_ma20", "crudeoilm_keltner"])
def test_the_crude_books_show_their_history(client, monkeypatch, tmp_path, key):
    from storage import db as database
    from labs.engine import paper_strategy_tracker
    from labs.engine.crudeoilm_ma20_tracker import _ensure_tables
    path = tmp_path / "labs.db"
    conn = sqlite3.connect(path)
    paper_strategy_tracker._ensure_tables(conn)                                    # the page reads the NIFTY book first
    _ensure_tables(conn, key)
    conn.execute(f"INSERT INTO {key}_daily VALUES ('2026-10-14','closed','CRUDEOILM26OCTFUT','2026-10-19',800,1,1,0,1,"
                 "1300,50,20,1230,10,'v',NULL,'2026-10-14 23:30')")
    conn.execute(f"INSERT INTO {key}_trades VALUES ('2026-10-14',1,'CRUDEOILM26OCTFUT','2026-10-14 10:15','2026-10-14 10:16',"
                 "'2026-10-14 12:00',9000,9130,8910,9135,90,1.4,130,10,1300,50,20,1230,'closed','target',100,90000,90000,'notional')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(database, "get_conn", lambda: sqlite3.connect(path))
    page = client.get(f"/labs/live?tab={key}").get_data(as_text=True)
    assert arch.ARCHIVE_TABS[key] in page and "1,230.00" in page and "CRUDEOILM26OCTFUT" in page
    assert "estimated slippage" in page and "crude-backfill\"" not in page and "Crude book unavailable" not in page


def test_every_stopped_name_is_one_the_loop_runs():
    tree = ast.parse((ROOT / "pa_paper_tracker_loop.py").read_text(encoding="utf-8"))
    names = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    other = {"crypto_xs_c", "nifty_expiry_sale_B", "nifty_expiry_sale_B50",          # parts of a shared runner
             "crudeoilm_ma20", "crudeoilm_keltner"}                                  # already out of the loop
    assert arch.STOPPED_BOOKS - other <= names
    assert "crypto_xs" not in arch.STOPPED_BOOKS                                   # Crypto taker + trend reads it


def test_the_expiry_sale_replays_only_the_books_asked_for(monkeypatch):
    from labs.engine import nifty_expiry_sale_tracker as sale
    day = "2026-12-29"
    import pandas as pd
    monkeypatch.setattr(sale, "_session_frame", lambda d: pd.DataFrame({"expiry": ["X"]}))
    monkeypatch.setattr(sale, "select_expiry_code", lambda *a: "X")
    monkeypatch.setattr(sale, "expiry_date_of", lambda c: datetime.fromisoformat(day).date())
    monkeypatch.setattr(sale, "build_panel", lambda f: None)
    monkeypatch.setattr(sale, "simulate", lambda p, d, book, final: {"status": "closed"})
    assert set(sale.simulate_day(day, books=("A",))["books"]) == {"A"}
    assert set(sale.simulate_day(day)["books"]) == {"A", "B", "B50"}


def test_the_crypto_twin_can_be_left_alone(monkeypatch):
    from labs.engine import crypto_xs_tracker as xs
    built = []
    monkeypatch.setattr(xs.data, "update", lambda *a, **k: {"through": "2026-12-25", "changed": True, "added_days": 1,
                                                            "funding_months": 0})
    monkeypatch.setattr(xs, "rebuild", lambda conn, store, get, book=xs.MAIN: built.append(book.prefix) or {})
    xs.refresh(connection=sqlite3.connect(":memory:"), twin=False)
    assert built == ["crypto_xs"]
    xs.refresh(connection=sqlite3.connect(":memory:"))
    assert built[1:] == ["crypto_xs", "crypto_xs_c"]


def test_gold_candles_keep_coming_without_a_replay(monkeypatch, tmp_path):
    """The real-money gold runner starts each day from these candles and expiries."""
    from labs.engine import gold_cci_tracker as gold
    from auth import session_manager
    path, asked = tmp_path / "labs.db", []

    class Kite:
        def instruments(self, exchange):
            return [{"name": "GOLD", "instrument_type": "FUT", "tradingsymbol": "GOLD27FEBFUT", "instrument_token": 7,
                     "expiry": "2027-02-05"}]

        def historical_data(self, token, frm, to, interval):
            asked.append(token)
            return [{"date": datetime(2026, 12, 28, 9, 0), "open": 1, "high": 2, "low": 1, "close": 2, "volume": 3}]

    monkeypatch.setattr(session_manager, "get_kite", lambda: Kite())
    monkeypatch.setattr(gold, "get_conn", lambda: sqlite3.connect(path))
    monkeypatch.setattr(gold, "seed_cache", lambda conn: 0)
    monkeypatch.setattr(gold, "_MASTER", {"date": None, "rows": []})
    monkeypatch.setattr(gold, "_candles_at", None)
    monkeypatch.setattr(gold.eng, "replay", lambda *a: pytest.fail("no replay for an archived book"))
    gold.store_candles(datetime(2026, 12, 28, 10, 0))
    n = len(asked)
    gold.store_candles(datetime(2026, 12, 28, 10, 3))
    assert n and len(asked) == n                                                    # not again within 5 minutes
    gold.store_candles(datetime(2026, 12, 28, 10, 5))
    assert len(asked) > n
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT ts FROM crude_minute_bars WHERE tradingsymbol='GOLD27FEBFUT'").fetchall() \
        == [("2026-12-28 09:00:00",)]
    assert conn.execute("SELECT expiry FROM gold_cci_contracts WHERE tradingsymbol='GOLD27FEBFUT'").fetchone() == ("2027-02-05",)
    assert conn.execute("SELECT COUNT(*) FROM gold_cci_daily").fetchone()[0] == 0


def test_the_dry_loop_uses_breakout_instead_of_archived_gold_cci():
    from live import mcx_dry_loop as loop
    src = (ROOT / "live" / "mcx_dry_loop.py").read_text(encoding="utf-8")
    assert '[("crudem", cr.Runner()), ("gold_breakout", gold_runner)]' in src
    assert 'gr.Runner()' not in src
