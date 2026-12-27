"""June-onward historical replay for the separate CRUDEOILM rank-180 paper book."""
from __future__ import annotations

from datetime import date, datetime, timedelta

from labs.engine import crudeoilm_ma20_backfill as seed
from labs.engine import crudeoilm_ma20_tracker as base
from labs.engine import crudeoilm_keltner_tracker as keltner
from storage.db import get_conn


DEFAULT_START = "2026-06-01"


def run_backfill(*, start_date: str = DEFAULT_START, end_date: str | None = None,
                 limit: int = 20, rebuild: bool = False, kite=None) -> dict:
    seeded = seed.seed_history()
    if end_date is None:
        now = datetime.now(base.IST)
        end = now.date() if now.time() >= base.FINAL_AFTER else now.date() - timedelta(days=1)
        end_date = end.isoformat()
    start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    sessions = [start + timedelta(days=k) for k in range((end - start).days + 1)]
    sessions = [d.isoformat() for d in sessions if d.weekday() < 5]
    conn = get_conn()
    base._ensure_tables(conn, keltner.PREFIX)
    try:
        frozen = {row[0] for row in conn.execute(
            f"SELECT trade_date FROM {keltner.PREFIX}_daily "
            "WHERE status IN ('final','no_session') AND trade_date>=? AND trade_date<=?",
            (start_date, end_date))}
    finally:
        conn.close()
    pending = sessions if rebuild else [s for s in sessions if s not in frozen]
    done, errors = [], {}
    for session in pending[:max(1, int(limit))]:
        try:
            result = keltner.run_day(session, kite=kite, rebuild=rebuild)
            done.append({"date": session, "status": result.get("status"),
                         "trades": result.get("n_trades", 0),
                         "net_rs": result.get("net_rs", 0)})
        except Exception as exc:
            errors[session] = f"{type(exc).__name__}: {exc}"
    return {"seeded": seeded, "done": done, "errors": errors,
            "remaining": max(0, len(pending) - min(len(pending), max(1, int(limit))))}
