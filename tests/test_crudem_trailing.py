from datetime import datetime
from pathlib import Path
import sqlite3

import jinja2
import pandas as pd

from labs.engine import crudem_combo_tracker as combo
from labs.engine import crudem_trailing_engine as engine
from labs.engine import crudem_trailing_tracker as tracker
from live.engine import crudem_combo_engine as c8
from live.engine import crudem_trailing_engine as shared


def test_trailing_is_effective_only_on_the_next_bar_and_preserves_original_target():
    frame = pd.DataFrame({"ts": pd.date_range("2026-12-22 09:00", periods=3, freq="min"),
                          "open": [100., 100., 110.], "high": [100., 120., 111.],
                          "low": [100., 96., 108.], "close": [100., 115., 109.]})
    open_grid = c8.build_bars(frame, datetime(2026, 12, 22, 9, 2))
    held = engine.simulate(open_grid, 0, 1, 10., 3.)
    assert held["status"] == "open" and held["stop"] == 112.5 and held["target"] == 130.
    result = engine.simulate(c8.build_bars(frame), 0, 1, 10., 3.)
    assert result["exit_idx"] == 2 and result["exit"] == 110. and result["reason"] == "stop"


def test_variant_uses_separate_ledger_and_only_compares_matching_sessions(monkeypatch):
    fixture = Path(__file__).parent / "fixtures/crudem_continuous_1min_to_20261006.parquet"
    frame = pd.read_parquet(fixture)
    monkeypatch.setattr(combo, "PAPER_START", "2026-10-05")
    monkeypatch.setattr(tracker, "PAPER_START", "2026-10-05")
    monkeypatch.setattr(combo, "session_frame", lambda *args, **kwargs: (frame, [
        {"contract": "CRUDEOILM26OCTFUT", "first": "2026-10-05", "last": "2026-10-06"}]))
    book = combo.PaperBook("crudem_trailing", "2026-10-05", tracker.STRATEGY_VERSION, engine.replay)
    conn = sqlite3.connect(":memory:")
    kwargs = dict(kite=object(), now=datetime(2026, 10, 7, 9), connection=conn)
    assert combo.run_day("2026-10-06", **kwargs)["status"] == "final"
    before = conn.execute("SELECT * FROM crudem_combo_trades ORDER BY seq").fetchall()
    assert combo.run_day("2026-10-06", book=book, **kwargs)["status"] == "final"
    assert conn.execute("SELECT * FROM crudem_combo_trades ORDER BY seq").fetchall() == before
    assert combo.run_day("2026-10-06", book=book, **kwargs)["skipped"]
    assert conn.execute("SELECT strategy_version FROM crudem_trailing_daily").fetchone()[0] == tracker.STRATEGY_VERSION
    data = tracker.comparison_data(conn)
    assert data["days"] == 1 and data["original"]["closed_trades"] == len(before)
    tpl = jinja2.Environment(loader=jinja2.FileSystemLoader(str(Path(__file__).parents[1] / "templates"))).get_template(
        "_crudem_trailing_comparison.html")
    html = tpl.render(crudem_comparison=data, active_live_tab="crudem_combo", url_for=lambda *a, **kw: "#")
    assert "Net win rate" in html and "Max daily drawdown" in html and "1 matched session" in html
    conn.execute("UPDATE crudem_trailing_daily SET through_ts='2026-10-06 23:28:00'")
    conn.commit()
    data = tracker.comparison_data(conn)
    assert data["days"] == 0 and data["pending"] == ["2026-10-06"]
    conn.close()


def test_fresh_start_rejects_research_days():
    assert tracker.run_day("2026-12-21", now=datetime(2026, 12, 22, 10))["status"] == "before_start"


def test_live_pending_signal_uses_the_variant_member_tape_and_initial_atr():
    frame = pd.read_parquet(Path(__file__).parent / "fixtures/crudem_continuous_1min_to_20261006.parquet")
    out = shared.replay(frame, "2026-06-01", end="2026-10-06")
    trade = next(t for t in out["trades"] if t["cid"] in shared.MEMBER_IDS)
    cutoff = trade["entry_ts"].to_pydatetime()
    fire = next(f for f in shared.pending_fires(frame, cutoff) if f["cid"] == trade["cid"])
    assert fire["signal_ts"] == trade["signal_ts"]
    dist, _, target = shared.levels(c8.MEMBER_BY_CID[trade["cid"]], trade["entry_price"], atr15=fire["atr15"])
    assert abs(dist - trade["stop_dist"]) < 1e-7
    assert abs(target - trade["target_price"]) < 1e-7
