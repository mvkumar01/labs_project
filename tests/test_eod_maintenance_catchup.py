from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace
import sqlite3

import pandas as pd
import pytest

import eod_maintenance as eod
from market_data.shared_store import load_options_frame

TODAY = "2026-10-29"


@pytest.fixture
def store(tmp_path, monkeypatch):
    live, archive = tmp_path / "live", tmp_path / "archive"
    live.mkdir()
    monkeypatch.setattr(eod, "SHARED_LIVE_DIR", live)
    monkeypatch.setattr(eod, "SHARED_ARCHIVE_DIR", archive)
    monkeypatch.setattr(eod, "DATA_DIR", tmp_path / "spot")
    monkeypatch.setattr(eod, "ARCHIVE_DIR", tmp_path / "spot_archive")
    (tmp_path / "spot").mkdir()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 29, 15, 40, tzinfo=tz)
    monkeypatch.setattr(eod, "datetime", Clock)
    monkeypatch.setattr(eod, "init_db", lambda: None)
    monkeypatch.setattr(eod, "write_daily_summaries", lambda day, conn: 0)
    monkeypatch.setattr(eod, "get_conn", lambda: Conn())
    return SimpleNamespace(live=live, archive=archive, root=tmp_path)


class Conn(nullcontext):
    def close(self):
        pass


def put(store, day, name="NIFTY", rows=3, ltp=100.0):
    path = store.live / day / f"{name}_options_1min.csv"
    path.parent.mkdir(exist_ok=True)
    pd.DataFrame({
        "timestamp": [f"{day} 09:{15 + i}:00" for i in range(rows)], "underlying": name, "strike": 25000,
        "option_type": ["CE", "PE", "CE"][:rows], "ltp": ltp, "oi": range(rows), "spot": 25010.5,
    }).to_csv(path, index=False)
    return path


def archived(store, day, name="NIFTY"):
    return store.archive / day / f"{name}_options_1min.parquet.zst"


def test_missed_day_is_archived_with_the_same_rows(store):
    names = ("BANKNIFTY", "NIFTY", "SENSEX")
    before = {}
    for name in names:
        put(store, "2026-10-28", name)
        before[name] = pd.read_csv(store.live / "2026-10-28" / f"{name}_options_1min.csv", parse_dates=["timestamp"])
    assert eod.run() == 0
    assert not list(store.live.rglob("*.csv"))
    for name in names:
        after = load_options_frame(name, "2026-10-28", live_root=store.live, archive_root=store.archive)
        pd.testing.assert_frame_equal(before[name], after, check_dtype=False)


def test_locked_database_does_not_stop_the_archiving(store, monkeypatch, capsys):
    def locked(day, conn):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(eod, "write_daily_summaries", locked)
    csv = put(store, TODAY)
    assert eod.run() == 1                      # the task still shows as failed
    assert archived(store, TODAY).is_file() and not csv.exists()
    assert "database is locked" in capsys.readouterr().out


def test_existing_archive_is_never_overwritten(store):
    path = archived(store, "2026-10-28")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"the full day")
    csv = put(store, "2026-10-28", rows=1)
    assert eod.archive_missed_shared_market(TODAY) == 0
    assert path.read_bytes() == b"the full day" and csv.exists()


def test_today_later_days_and_other_folders_are_left_alone(store):
    csvs = [put(store, day) for day in (TODAY, "2026-10-30", "notes")]
    assert eod.archive_missed_shared_market(TODAY) == 0
    assert all(csv.exists() for csv in csvs) and not store.archive.exists()


def test_a_bad_file_keeps_its_csv_and_the_rest_go_on(store, capsys):
    bad = put(store, "2026-10-26")
    bad.write_text("")
    put(store, "2026-10-27")
    assert eod.run() == 1
    assert bad.exists() and archived(store, "2026-10-27").is_file()
    assert "CSV kept" in capsys.readouterr().out


def test_row_count_mismatch_keeps_the_csv(store, monkeypatch):
    csv = put(store, "2026-10-28")
    monkeypatch.setattr(eod.pd, "read_parquet", lambda *a, **k: pd.DataFrame({"timestamp": [1]}))
    with pytest.raises(RuntimeError):
        eod.archive_missed_shared_market(TODAY)
    assert csv.exists() and not archived(store, "2026-10-28").exists()


def test_at_most_three_days_a_run_oldest_first(store):
    days = [f"2026-10-{d}" for d in (12, 13, 14, 15, 16)]
    for day in days:
        put(store, day)
    assert eod.run() == 0
    assert [archived(store, d).is_file() for d in days] == [True] * 3 + [False] * 2
    assert (store.live / days[4] / "NIFTY_options_1min.csv").exists()   # older than a week, still kept
    assert eod.run() == 0
    assert all(archived(store, d).is_file() for d in days)


def test_spot_files_are_not_purged_when_their_archive_failed(store, monkeypatch):
    old = store.root / "spot" / "2026-10-01_NIFTY_spot_1min.csv"
    old.write_text("x")

    def fail(day):
        raise OSError("disk full")
    monkeypatch.setattr(eod, "archive_today", fail)
    assert eod.run() == 1 and old.exists()
    monkeypatch.setattr(eod, "archive_today", lambda day: None)
    assert eod.run() == 0 and not old.exists()
