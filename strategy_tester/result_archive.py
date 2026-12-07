"""Immutable, unlisted snapshots of completed beta assessments."""
import gzip
import hashlib
import json
import os
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
import secrets
import sqlite3


@lru_cache(maxsize=1)
def engine_version():
    root = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for path in sorted([*root.glob("*.py"), *root.glob("intraday/*.py")]):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def database():
    return Path(os.environ.get("ST_RESULT_DB", str(Path.home() / ".strategy-tester" / "results.sqlite3")))


def save(payload):
    path = database()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    meta = {"id": secrets.token_urlsafe(24), "created_utc": datetime.now(timezone.utc).isoformat(),
            "engine_sha256": engine_version(), "schema": 1}
    data = gzip.compress(json.dumps({**payload, "run": meta}, allow_nan=False, default=str,
                                    separators=(",", ":")).encode(), compresslevel=3)
    conn = sqlite3.connect(path, timeout=2)
    try:
        # Bound total archive size and keep earlier links stable when storage fills.
        conn.execute("PRAGMA max_page_count=65536")
        with conn:
            conn.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, result BLOB NOT NULL)")
            conn.execute("INSERT INTO runs VALUES (?,?)", (meta["id"], data))
    finally:
        conn.close()
    return meta


def read(run_id):
    path = database()
    if not path.is_file():
        return None
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT result FROM runs WHERE id=?", (run_id,)).fetchone()
        return gzip.decompress(row[0]) if row else None
    finally:
        conn.close()
