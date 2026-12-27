"""Fresh-data paper ledger and date-matched dashboard comparison for CRUDEOILM trail."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from labs.engine import crudem_combo_tracker as combo
from labs.engine import crudem_trailing_engine as engine


PAPER_START = "2026-12-22"  # first session excluded from the completed research sample
STRATEGY_VERSION = "crudem_ema_atr15_be15_trail075_v1"
BOOK = combo.PaperBook("crudem_trailing", PAPER_START, STRATEGY_VERSION, engine.replay)


def run_day(trade_date=None, **kwargs):
    return combo.run_day(trade_date, book=BOOK, **kwargs)


def run_backfill(**kwargs):
    return combo.run_backfill(book=BOOK, **kwargs)


def run_live(now=None):
    """Catch up missed fresh sessions, then update today's completed bars."""
    now = now or datetime.now(combo.IST)
    today = combo.mcx._to_ist_naive(now).date()
    missed = run_backfill(end_date=(today - timedelta(days=1)).isoformat(), limit=2)
    result = combo.run_live(now, book=BOOK)
    if missed["done"] or missed["errors"] or missed["remaining"]:
        result["catchup"] = missed
    return result


def tab_data(conn, date_clause="", date_params=()):
    return combo.tab_data(conn, date_clause, date_params, book=BOOK)


def _drawdown(values):
    equity = peak = drawdown = 0.0
    for value in values:
        equity += float(value or 0)
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return round(drawdown, 2)


def _metrics(rows, trades):
    count = len(trades)
    wins = sum(float(t["net_rs"] or 0) > 0 for t in trades)
    return {"net_rs": round(sum(float(r["net_rs"] or 0) for r in rows), 2),
            "daily_dd": _drawdown(r["net_rs"] for r in rows),
            "trade_dd": _drawdown(t["net_rs"] for t in trades),
            "closed_trades": count, "wins": wins,
            "win_pct": round(100 * wins / count, 2) if count else None,
            "open_trades": sum(int(r["open_trades"] or 0) for r in rows)}


def comparison_data(conn: sqlite3.Connection, date_clause: str = "", date_params=()) -> dict:
    """Compare closed trades on identical sessions and completed-candle cutoffs.

    A live day whose two ledgers differ in coverage is omitted until the runner
    has refreshed both. Totals and drawdown are computed over the complete
    matching period, independently of the detail tab's display limits.
    """
    # Keep daily and trade rows in one snapshot while the paper task is writing.
    own_snapshot = not conn.in_transaction
    if own_snapshot:
        conn.execute("BEGIN")
    try:
        return _comparison_data(conn, date_clause, date_params)
    finally:
        if own_snapshot:
            conn.rollback()


def _comparison_data(conn, date_clause, date_params):
    def read(prefix, suffix, columns, order):
        cursor = conn.execute(f"SELECT {columns} FROM {prefix}_{suffix} WHERE trade_date >= ? {date_clause} {order}",
                              (PAPER_START, *date_params))
        keys = [c[0] for c in cursor.description]
        return [dict(zip(keys, r)) for r in cursor.fetchall()]

    data = {"paper_start": PAPER_START, "days": 0, "rows": [], "latest": None, "pending": [],
            "original": _metrics([], []), "trailing": _metrics([], [])}
    try:
        columns = "trade_date,status,tradingsymbol,valid_bars,through_ts,n_trades,open_trades,wins,net_rs"
        original = read("crudem_combo", "daily", columns, "ORDER BY trade_date")
        trailing = read("crudem_trailing", "daily", columns, "ORDER BY trade_date")
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return data
    original_by_date = {r["trade_date"]: r for r in original}
    trailing_by_date = {r["trade_date"]: r for r in trailing}
    paired = []
    for trade_date in sorted(original_by_date.keys() | trailing_by_date.keys()):
        a, b = original_by_date.get(trade_date), trailing_by_date.get(trade_date)
        if a and b and a["status"] == b["status"] == "no_session":
            continue
        if (a and b and a["status"] == b["status"] and a["status"] in ("live", "final")
                and a["through_ts"] and a["through_ts"] == b["through_ts"]
                and a["tradingsymbol"] == b["tradingsymbol"] and a["valid_bars"] == b["valid_bars"]):
            paired.append({"trade_date": trade_date, "status": a["status"], "through_ts": a["through_ts"],
                           "original": a, "trailing": b,
                           "delta_rs": round(float(b["net_rs"] or 0) - float(a["net_rs"] or 0), 2)})
        else:
            data["pending"].append(trade_date)
    dates = {r["trade_date"] for r in paired}
    for key, prefix in (("original", "crudem_combo"), ("trailing", "crudem_trailing")):
        trades = read(prefix, "trades", "trade_date,exit_ts,seq,net_rs,status", "ORDER BY exit_ts,seq")
        data[key] = _metrics([r[key] for r in paired],
                             [t for t in trades if t["trade_date"] in dates and t["status"] == "closed"])
    data.update(days=len(paired), rows=list(reversed(paired)), latest=paired[-1] if paired else None)
    return data
