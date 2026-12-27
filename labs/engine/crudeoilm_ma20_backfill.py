"""Seed frozen CRUDEOILM candles and backfill the rank-1 paper book."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from labs.engine.crudeoilm_ma20_tracker import FINAL_AFTER, IST, _ensure_tables, run_day
from storage.db import get_conn


DEFAULT_START = "2026-06-01"
BASE_DIR = Path(__file__).resolve().parents[2]
SEEDS = (
    ("CRUDEOILM26SEPFUT", BASE_DIR / "data" / "crudeoilm_sep2026_seed.parquet"),
    ("CRUDEOILM26OCTFUT", BASE_DIR / "data" / "crudeoilm_oct2026_seed.parquet"),
)


def seed_history() -> dict:
    """Import the local frozen Tester candles once, never touching data/live."""
    conn = get_conn()
    _ensure_tables(conn)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS crudeoilm_ma20_seed "
        "(tradingsymbol TEXT PRIMARY KEY, rows_imported INTEGER NOT NULL, "
        "source_file TEXT NOT NULL, imported_at TEXT NOT NULL)"
    )
    imported = {}
    try:
        for symbol, path in SEEDS:
            if conn.execute("SELECT 1 FROM crudeoilm_ma20_seed WHERE tradingsymbol=?",
                            (symbol,)).fetchone():
                continue
            if not path.is_file():
                raise FileNotFoundError(f"Historical CRUDEOILM seed missing: {path}")
            frame = pd.read_parquet(path)
            timestamps = pd.to_datetime(frame["ts"])
            if timestamps.dt.tz is not None:
                timestamps = timestamps.dt.tz_convert(IST).dt.tz_localize(None)
            frame = frame.assign(ts=timestamps.dt.strftime("%Y-%m-%d %H:%M:%S"))
            rows = [
                (symbol, row.ts, float(row.open), float(row.high), float(row.low),
                 float(row.close), float(row.volume))
                for row in frame.itertuples(index=False)
            ]
            conn.executemany(
                "INSERT INTO crude_minute_bars "
                "(tradingsymbol,ts,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(tradingsymbol,ts) DO NOTHING",
                rows,
            )
            # Kite cannot request expired September minute history. The export's
            # saved coverage is authoritative for sessions through the 2026-09-21
            # roll. October data after the roll is fetched live from Kite.
            first, last = date(2026, 4, 1), date(2026, 9, 21)
            stamp = datetime.now(IST).isoformat(timespec="seconds")
            coverage = [
                (symbol, (first + timedelta(days=n)).isoformat(), stamp)
                for n in range((last - first).days + 1)
                if (first + timedelta(days=n)).weekday() < 5
            ]
            conn.executemany(
                "INSERT OR IGNORE INTO crude_minute_coverage "
                "(tradingsymbol,trade_date,fetched_at) VALUES (?,?,?)",
                coverage,
            )
            conn.execute(
                "INSERT INTO crudeoilm_ma20_seed "
                "(tradingsymbol,rows_imported,source_file,imported_at) VALUES (?,?,?,?)",
                (symbol, len(rows), path.name, stamp),
            )
            conn.commit()
            imported[symbol] = len(rows)
    finally:
        conn.close()
    return imported


def _default_end_date() -> str:
    now = datetime.now(IST)
    session = now.date()
    if now.time() < FINAL_AFTER:
        session -= timedelta(days=1)
    return session.isoformat()


def run_backfill(*, start_date: str = DEFAULT_START, end_date: str | None = None,
                 limit: int = 20, rebuild: bool = False, kite=None) -> dict:
    seeded = seed_history()
    end_date = end_date or _default_end_date()
    start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    sessions = [start + timedelta(days=k) for k in range((end - start).days + 1)]
    sessions = [d.isoformat() for d in sessions if d.weekday() < 5]
    conn = get_conn()
    _ensure_tables(conn)
    try:
        frozen = {row[0] for row in conn.execute(
            "SELECT trade_date FROM crudeoilm_ma20_daily "
            "WHERE status IN ('final','no_session') AND trade_date>=? AND trade_date<=?",
            (start_date, end_date))}
    finally:
        conn.close()
    pending = sessions if rebuild else [s for s in sessions if s not in frozen]
    done, errors = [], {}
    for session in pending[:max(1, int(limit))]:
        try:
            result = run_day(session, kite=kite, rebuild=rebuild)
            done.append({"date": session, "status": result.get("status"),
                         "trades": result.get("n_trades", 0),
                         "net_rs": result.get("net_rs", 0)})
        except Exception as exc:  # one bad session must not block the rest
            errors[session] = f"{type(exc).__name__}: {exc}"
    return {"seeded": seeded, "done": done, "errors": errors,
            "remaining": max(0, len(pending) - min(len(pending), max(1, int(limit))))}


if __name__ == "__main__":
    import json
    import sys
    start = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_START
    print(json.dumps(run_backfill(start_date=start, limit=100_000), indent=2))
