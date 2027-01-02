"""Import the June-November Nifty Omega V2 research replay into Paper Labs."""

import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FIRST = "2026-06-01"
LAST = "2026-11-27"
FORWARD_START = "2026-11-30"
SOURCE = "nifty_omega"
DESTINATION = "nifty_omega_v2"
# Each close belongs to the confirming signal minute and is booked at its end.
DIV30 = {
    "2026-11-13": ("NIFTY26N1725100PE", "14:56", 115.10, 25121.45, -45.72, 65),
    "2026-11-26": ("NIFTY26D0125950CE", "11:26", 183.80, 25896.50, 49.68, 130),
}
SNAP_DAY = "2026-11-19"


def rows(conn, table, clause="", params=()):
    cursor = conn.execute(f"SELECT * FROM {table} {clause} ORDER BY 1,2", params)
    return [dict(zip((c[0] for c in cursor.description), row)) for row in cursor]


def settle(row, fees):
    gross = (row["lotA_bid"] + row["exit_bid"] - 2 * row["entry_ask"]) * row["qty"] / 2
    row.update(gross_rs=gross, charges_rs=fees, net_rs=round(gross - fees, 2),
               option_pts=gross / row["qty"], spot_pnl_pts=(row["lotA_pts"] + row["lotB_pts"]) / 2)


def div30_trade(row, change):
    symbol, clock, close, spot, alpha, quantity = change
    when = f"{row['trade_date']}T{clock}"
    if row["tradingsymbol"] != symbol or row["status"] != "closed" or not row["entry_ts"] < when < row["exit_ts"]:
        raise ValueError(f"DIV-30 source mismatch on {row['trade_date']}")
    all_open = row["lotA_ts"] > when
    if row["qty"] / 2 * (2 if all_open else 1) != quantity:
        raise ValueError(f"DIV-30 open-lot mismatch on {row['trade_date']}")
    points = (spot - row["entry_spot"]) * (1 if row["side"] == "CALL" else -1)
    row.update(exit_ts=when, exit_reason="div30", exit_bid=close, exit_spot=spot, exit_alpha=alpha, lotB_pts=points)
    if all_open:
        row.update(lotA_ts=when, lotA_bid=close, lotA_pts=points)
    settle(row, row["charges_rs"])


def snap_trades(row, charges):
    if (row["tradingsymbol"], row["entry_ask"], row["exit_bid"]) != ("NIFTY26NOV25150PE", 145.90, 99.10):
        raise ValueError("November 19 Snap source mismatch")
    put = dict(row, exit_ts=f"{SNAP_DAY}T09:41", lotA_ts=f"{SNAP_DAY}T09:41",
               lotA_bid=120.70, exit_bid=120.70, exit_reason="snap_oi", exit_spot=25221.25, exit_alpha=-13.23)
    put["lotA_pts"] = put["lotB_pts"] = put["entry_spot"] - put["exit_spot"]
    call = dict(row, seq=2, side="CALL", strike=25250, tradingsymbol="NIFTY26NOV25250CE",
                entry_ts=f"{SNAP_DAY}T09:56", entry_spot=25264.40, entry_alpha=31.54, entry_ask=152.10,
                lotA_ts=f"{SNAP_DAY}T10:02", lotA_bid=170.75, lotA_pts=round(25296.65 - 25264.40, 2),
                exit_ts=f"{SNAP_DAY}T10:18", exit_bid=168.75, exit_spot=25295.75, exit_alpha=None,
                lotB_pts=round(25295.75 - 25264.40, 2), exit_reason="premium")
    for trade in (put, call):
        fees = sum(charges(trade["entry_ask"], trade[col], 65)["raw_total"] for col in ("lotA_bid", "exit_bid"))
        settle(trade, fees)
    return put, call


def insert_history(conn, table, expected):
    columns = list(expected[0])
    if set(columns) != {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
        raise ValueError(f"Destination schema differs for {table}")
    prior = rows(conn, table, "WHERE trade_date BETWEEN ? AND ?", (FIRST, LAST))
    if table.endswith("_daily") and prior:
        # Ignore the original import timestamp when verifying an idempotent retry.
        for old, new in zip(prior, expected):
            new["updated_at"] = old["updated_at"]
    if prior and prior != expected:
        raise ValueError(f"Conflicting historical rows in {table}")
    if not prior:
        conn.executemany(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                         ([row[column] for column in columns] for row in expected))
    if rows(conn, table, "WHERE trade_date BETWEEN ? AND ?", (FIRST, LAST)) != expected:
        raise ValueError(f"Verification failed for {table}")


def backfill(conn, version, stamp, charges):
    conn.execute("BEGIN IMMEDIATE")
    try:
        history = "WHERE trade_date BETWEEN ? AND ?"
        window = (FIRST, LAST)
        control_daily = rows(conn, SOURCE + "_daily", history, window)
        control_trades = rows(conn, SOURCE + "_trades", history, window)
        daily = [dict(row) for row in control_daily]
        trades = [dict(row) for row in control_trades]
        forward = {suffix: rows(conn, DESTINATION + "_" + suffix, "WHERE trade_date>=?", (FORWARD_START,))
                   for suffix in ("daily", "trades")}
        counts = Counter(t["trade_date"] for t in trades)
        if (len(daily), len(trades), round(sum(t["net_rs"] for t in trades), 2)) != (123, 82, 134905.50):
            raise ValueError("Source coverage or P&L differs from the audited Omega paper ledger")
        if any(row["n_trades"] != counts[row["trade_date"]] for row in daily) or any(t["status"] != "closed" for t in trades):
            raise ValueError("Incomplete source trades in the backfill window")
        original = {t["trade_date"]: t for t in trades}
        for day, change in DIV30.items():
            div30_trade(original[day], change)
        snap_put, snap_call = snap_trades(original[SNAP_DAY], charges)
        trades = [t for t in trades if t["trade_date"] != SNAP_DAY] + [snap_put, snap_call]
        trades.sort(key=lambda t: (t["trade_date"], t["seq"]))
        rows_by_day = {d["trade_date"]: d for d in daily}
        for day in (*DIV30, SNAP_DAY):
            affected = [trade for trade in trades if trade["trade_date"] == day]
            row = rows_by_day[day]
            row["n_trades"] = len(affected)
            for field in ("spot_pnl_pts", "gross_rs", "charges_rs", "net_rs"):
                row[field] = round(sum(t[field] for t in affected), 2)
        for row in daily:
            if row["status"] == "live":
                if original[row["trade_date"]]["exit_reason"] not in ("target", "premium"):
                    raise ValueError("Source day marked live lacks a terminal target exit")
                row["status"] = "traded"
            row.update(strategy_version=version + "+backfill-1m-close", updated_at=stamp)
        insert_history(conn, DESTINATION + "_daily", daily)
        insert_history(conn, DESTINATION + "_trades", trades)
        if (rows(conn, SOURCE + "_daily", history, window) != control_daily
                or rows(conn, SOURCE + "_trades", history, window) != control_trades
                or any(rows(conn, DESTINATION + "_" + suffix, "WHERE trade_date>=?", (FORWARD_START,)) != value
                       for suffix, value in forward.items())):
            raise ValueError("Control or forward records changed")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return dict(status="complete", sessions=len(daily), trades=len(trades),
                trade_days=sum(row["n_trades"] > 0 for row in daily),
                unavailable=sum(row["status"] == "unavailable" for row in daily),
                winners=sum((row["net_rs"] or 0) > 0 for row in daily),
                net=round(sum(t["net_rs"] for t in trades), 2),
                changed_days={day: rows_by_day[day]["net_rs"] for day in (*DIV30, SNAP_DAY)},
                untouched=True)


def main():
    from datetime import datetime, timedelta, timezone

    sys.path.insert(0, str(ROOT))
    from config.labs_config import DB_PATH
    from labs.engine.charges import round_trip_charges
    from live.engine.nifty_omega import V2_ABI, V2_KEY, V2_START

    if (V2_KEY, V2_START) != (DESTINATION, FORWARD_START):
        raise RuntimeError("Unexpected deployed Omega V2 configuration")
    path = ROOT / "logs/omega_v2_history_result.json"
    if path.exists():
        return
    try:
        with sqlite3.connect(str(DB_PATH), timeout=30) as conn:
            ist = timezone(timedelta(hours=5, minutes=30))
            result = backfill(conn, V2_ABI, datetime.now(ist).isoformat(timespec="seconds"), round_trip_charges)
    except Exception as error:
        result = dict(status="failed", error=f"{type(error).__name__}: {error}")
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(result), encoding="utf-8")
    temp.replace(path)
    print(json.dumps(result), flush=True)
    if result["status"] != "complete":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
