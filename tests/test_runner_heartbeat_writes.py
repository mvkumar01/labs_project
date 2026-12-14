"""Runner heartbeats: the decision gate still passes, with one live.db write where there were three every time."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from live import live_executor as ex
from live import live_runner as lr
from live import live_service as svc
from live import proposer_runner as pr
from live.engine import proposer_engine as pe
from storage import live_db
from storage.live_db import init_live_db

USER, CONN = "u1", "u1:angel"


@pytest.fixture
def writes(tmp_path, monkeypatch):
    monkeypatch.setattr(live_db, "LIVE_DB_PATH", tmp_path / "live.db")
    init_live_db()
    out, real = [], svc.set_config
    monkeypatch.setattr(svc, "set_config", lambda u, c, k, v, conn=None: (out.append(k), real(u, c, k, v, conn))[1])
    return out


@pytest.mark.parametrize("strategy, publish", [(pe.STRATEGY_VERSION_NIFTY_SCALPER_V5_GUARD, pr.publish_heartbeat),
                                               ("nifty_omega", lr.publish_runner_heartbeat)])
def test_a_fresh_heartbeat_is_not_rewritten(writes, strategy, publish):
    svc.set_config(USER, CONN, "strategy_version", strategy)
    writes.clear()
    assert publish(USER, CONN, "task-a")
    assert sorted(writes) == ["runner_decision_abi", "runner_decision_owner", "runner_owner"]
    assert ex.gate_runner_decision_abi(USER, CONN).passed
    writes.clear()
    assert publish(USER, CONN, "task-a") and writes == []
    old = (datetime.now(timezone.utc) - timedelta(seconds=lr._OWNER_REFRESH_S + 1)).isoformat()
    svc.set_config(USER, CONN, "runner_owner", f"task-a@{old}")
    writes.clear()
    assert publish(USER, CONN, "task-a") and writes == ["runner_owner"]
    assert ex.gate_runner_decision_abi(USER, CONN).passed
    assert not publish(USER, CONN, "task-b")                       # another process still cannot take it over
    stale = (datetime.now(timezone.utc) - timedelta(seconds=lr._OWNER_STALE_S + 1)).isoformat()
    svc.set_config(USER, CONN, "runner_owner", f"task-a@{stale}")
    assert publish(USER, CONN, "task-b")
    assert svc.get_config(USER, CONN, "runner_decision_owner") == "task-b"
    assert ex.gate_runner_decision_abi(USER, CONN).passed


def test_refresh_leaves_room_before_the_gates_age_limit():
    assert lr._OWNER_REFRESH_S + lr._HEARTBEAT_INTERVAL_S <= min(lr._OWNER_STALE_S, ex.RUNNER_HEARTBEAT_MAX_AGE_SECONDS) / 2
