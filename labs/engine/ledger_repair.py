"""One-time repair of paper book-days that were stored unfinished (2026-12-14, Vipin: "yes, repair the older paper records").

Slow paper rounds left days marked live / open / unavailable after their session. The finished rows were replayed on a copy of
the database and are read from storage/ledger_repair.json: [{book, day, net, expect, before, after, tables: {table: rows}}].
apply() first copies the database, then replaces each day's rows in one transaction, and only where the day still has the
status and net result the replay started from; any other day is left as it is and listed. The file is renamed when done, so
the paper loop that calls this at its start does it once.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from config.labs_config import DB_PATH

PLAN = Path(DB_PATH).parent / "ledger_repair.json"


def _backup(conn: sqlite3.Connection, target: Path) -> None:
    out = sqlite3.connect(str(target))
    try:
        conn.backup(out)
        if out.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError(f"backup {target.name} failed its check")
    finally:
        out.close()


def _unchanged(conn: sqlite3.Connection, item: dict) -> bool:
    rows = conn.execute(f'SELECT status, {item["net"]} FROM "{item["book"]}_daily" WHERE trade_date=?',
                        (item["day"],)).fetchall()
    return (sorted({r[0] for r in rows}) == sorted(item["expect"])
            and abs(sum(float(r[1] or 0) for r in rows) - item["before"]) < 0.02)


def apply(plan: Path | None = None, conn: sqlite3.Connection | None = None, now: datetime | None = None) -> dict | None:
    """Carry out the plan file once; None when there is none."""
    plan = plan or PLAN
    if not plan.is_file():
        return None
    from storage.db import get_conn
    items = json.loads(plan.read_text(encoding="utf-8"))
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    own, conn = conn is None, conn or get_conn()
    skipped, done = [], 0
    try:
        backup = plan.with_name(f"labs_before_ledger_repair_{stamp}.db")
        _backup(conn, backup)
        conn.execute("BEGIN IMMEDIATE")
        try:
            for item in items:
                if not _unchanged(conn, item):
                    skipped.append(f'{item["book"]} {item["day"]}')
                    continue
                for table, rows in item["tables"].items():
                    conn.execute(f'DELETE FROM "{table}" WHERE trade_date=?', (item["day"],))
                    for row in rows:
                        names = list(row)
                        conn.execute(f'INSERT INTO "{table}" ({",".join(names)}) VALUES ({",".join("?" * len(names))})',
                                     [row[n] for n in names])
                done += 1
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        if own:
            conn.close()
    plan.replace(plan.with_name(f"ledger_repair_done_{stamp}.json"))
    return {"repaired": done, "skipped": skipped, "backup": backup.name}
