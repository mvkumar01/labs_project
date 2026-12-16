"""Kept order tunnels: the next order reuses a connection that carried a whole broker answer within
WARM_MAX_IDLE_S; nothing is resent; the warmer pings only armed LIVE routes, without credentials."""
from types import SimpleNamespace

import pytest

from live.brokers import order_transport as ot

EP = "https://user:secret@proxy.example:443"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    ot._reset_pool()
    monkeypatch.setattr(ot.cp, "reserve", lambda *a, **k: ("rid", EP))
    finished = []
    monkeypatch.setattr(ot.cp, "finish_request", lambda rid, outcome: finished.append(outcome))
    yield finished
    ot._reset_pool()


class FakeSession:
    made = []

    def __init__(self):
        self.calls, self.closed, self.fail = [], False, False
        FakeSession.made.append(self)

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if self.fail:
            raise ConnectionError("reset by peer via https://user:secret@proxy.example")
        body = {"status": True, "data": {"orderid": "A1"}}
        return SimpleNamespace(status_code=200, json=lambda: body, content=b"{}", headers={})

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        return SimpleNamespace(status_code=200, content=b"{}", headers=self.ping_headers)

    ping_headers = {"Connection": "keep-alive"}

    def close(self):
        self.closed = True


@pytest.fixture
def sessions(monkeypatch):
    FakeSession.made = []
    monkeypatch.setattr(ot.requests, "Session", FakeSession)
    return FakeSession.made


def angel():
    return SimpleNamespace(broker_name="angel", user_id="u", conn_id="c:angel", _creds={},
                           _smart=SimpleNamespace(access_token="tok", requestHeaders=lambda: {}))


def test_the_next_order_reuses_the_kept_connection(sessions, clean):
    ot.send_order(angel(), "entry", {"q": 1}, "k1")
    assert ot.last_tunnel() == "new"
    ot.send_order(angel(), "exit", {"q": 1}, "k2")
    assert ot.last_tunnel() == "warm"
    assert len(sessions) == 1 and len(sessions[0].calls) == 2 and not sessions[0].closed
    assert clean == ["acknowledged", "acknowledged"]
    assert sessions[0].proxies == {"http": EP, "https": EP} and sessions[0].trust_env is False


def test_a_connection_idle_past_the_limit_is_closed_and_a_new_one_opened(sessions, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ot.time, "monotonic", lambda: clock[0])
    ot.send_order(angel(), "entry", {"q": 1}, "k1")
    clock[0] += ot.WARM_MAX_IDLE_S + 1
    ot.send_order(angel(), "exit", {"q": 1}, "k2")
    assert ot.last_tunnel() == "new"
    assert len(sessions) == 2 and sessions[0].closed


def test_a_failed_send_is_uncertain_never_resent_and_its_connection_dropped(sessions, clean):
    ot.send_order(angel(), "entry", {"q": 1}, "k1")
    sessions[0].fail = True
    with pytest.raises(ot.OrderTransportError) as err:
        ot.send_order(angel(), "exit", {"q": 1}, "k2")
    assert "secret" not in str(err.value) and err.value.__cause__ is None
    assert len(sessions[0].calls) == 2 and sessions[0].closed          # one try, then dropped
    assert clean[-1] == "uncertain"
    sessions[0].fail = False
    ot.send_order(angel(), "exit", {"q": 1}, "k3")
    assert ot.last_tunnel() == "new" and len(sessions) == 2


def test_the_warmer_pings_armed_routes_only_without_credentials(sessions, monkeypatch):
    armed = {("u", "c:angel"): (EP, "angel"), ("u", "d:angel"): None}
    monkeypatch.setattr(ot.cp, "order_endpoint", lambda u, c: armed[(u, c)])
    monkeypatch.setattr(ot.threading, "Thread", lambda **k: SimpleNamespace(start=lambda: None, is_alive=lambda: True))
    ot.keep_warm("u", "c:angel", now=0.0)
    ot.keep_warm("u", "d:angel", now=0.0)
    assert ot.warm_once(now=1.0) == 1
    (method, url, kw), = sessions[0].calls
    assert url == ot.PING_URL["angel"] and "headers" not in kw
    ot.send_order(angel(), "entry", {"q": 1}, "k1")          # the order rides the warmed tunnel
    assert ot.last_tunnel() == "warm" and len(sessions) == 1


def test_the_warmer_forgets_connections_the_runner_stopped_registering(sessions, monkeypatch):
    monkeypatch.setattr(ot.cp, "order_endpoint", lambda u, c: (EP, "angel"))
    monkeypatch.setattr(ot.threading, "Thread", lambda **k: SimpleNamespace(start=lambda: None, is_alive=lambda: True))
    ot.keep_warm("u", "c:angel", now=0.0)
    assert ot.warm_once(now=ot.WARM_TARGET_TTL_S + 1) == 0 and not sessions


def test_a_ping_answered_with_connection_close_is_not_kept(sessions, monkeypatch):
    monkeypatch.setattr(ot.cp, "order_endpoint", lambda u, c: (EP, "angel"))
    monkeypatch.setattr(ot.threading, "Thread", lambda **k: SimpleNamespace(start=lambda: None, is_alive=lambda: True))
    monkeypatch.setattr(FakeSession, "ping_headers", {"Connection": "close"})
    ot.keep_warm("u", "c:angel", now=0.0)
    ot.warm_once(now=1.0)
    assert sessions[0].closed
    ot.send_order(angel(), "entry", {"q": 1}, "k1")
    assert ot.last_tunnel() == "new"


def test_order_endpoint_needs_an_armed_live_connection():
    import inspect
    from live import control_plane as cp
    src = inspect.getsource(cp.order_endpoint)
    assert "LIVE_ARMED" in src and "is_armed" in src and "is_kill_switch_on" in src and "INSERT" not in src
