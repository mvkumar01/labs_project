"""When Angel cannot be reached directly (25 Dec 2026: it stopped accepting connections from
outside India), a connection's reads and logins go through its assigned order server; a request
Angel may have received is never sent twice; and nothing secret reaches the log."""
from __future__ import annotations

import logging
import types

import pytest
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from live import control_plane as cp
from live.brokers import angel

URL = "https://apiconnect.angelone.in/rest/auth/angelbroking/user/v1/loginByPassword"
READ = "https://apiconnect.angelone.in/rest/secure/angelbroking/order/v1/getPosition"
ENDPOINT = "http://user:s3cret@13.0.0.1:3128"
E = requests.exceptions


def refused():
    return E.ConnectionError(MaxRetryError(None, "/", NewConnectionError(None, "name resolution")))


class Net:
    """direct / routed: None answers, an exception is raised."""

    def __init__(self, direct=None, routed=None):
        self.direct, self.routed, self.calls = direct, routed, []
        module = types.SimpleNamespace(exceptions=E, Session=lambda: self)
        self.cookies = requests.cookies.RequestsCookieJar()
        self.shim = angel._KeepAliveRequests(module)

    def request(self, method, url, **kw):
        way = "routed" if kw.get("proxies") else "direct"
        self.calls.append(way)
        error = getattr(self, way)
        if error:
            raise error
        return way

    def ask(self, method="POST", url=URL, route=True):
        proxies = angel._ReadRoute(ENDPOINT) if route else {}
        return self.shim.request(method, url, timeout=7, proxies=proxies)


@pytest.mark.parametrize("error", [E.ConnectTimeout("x"), refused()])
def test_unreachable_directly_goes_through_the_server_and_stays_there(error):
    net = Net(direct=error)
    assert net.ask() == "routed" and net.ask("GET", READ) == "routed"
    assert net.calls == ["direct", "routed", "routed"]      # one lost attempt, not one a call


def test_direct_is_used_while_it_works():
    net = Net()
    assert net.ask() == "direct" and net.ask("GET", READ) == "direct"
    assert net.calls == ["direct", "direct"]


def test_returns_to_direct_when_the_server_is_down():
    net = Net(direct=E.ConnectTimeout("x"))
    net.ask()
    net.direct, net.routed = None, E.ProxyError("down")
    assert net.ask() == "direct" and net.ask() == "direct"
    assert net.calls[-3:] == ["routed", "direct", "direct"]


@pytest.mark.parametrize("routed_first", [False, True])
def test_a_request_angel_may_have_received_is_not_sent_again(routed_first):
    net = Net(direct=E.ReadTimeout("x"), routed=E.ReadTimeout("x"))
    net.shim._use_route = routed_first
    for method, url in (("POST", URL), ("GET", READ)):
        with pytest.raises(E.ReadTimeout):
            net.ask(method, url)
    assert len(net.calls) == 2


def test_both_ways_down_raises_and_the_server_address_is_not_in_the_error():
    net = Net(direct=E.ConnectTimeout("x"), routed=E.ProxyError(f"cannot connect to {ENDPOINT}"))
    with pytest.raises(E.ProxyError) as caught:
        net.ask()
    e = caught.value
    assert "s3cret" not in str(e) + repr(e) + repr(e.__context__) + repr(e.__cause__)
    assert net.calls == ["direct", "routed"]


def test_a_failed_direct_read_does_not_show_the_session_token():
    net = Net(direct=E.ReadTimeout("exceeded with url: /getProfile?%7B%22refreshToken%22:%20%22TOKEN%22%7D (timed out)"))
    with pytest.raises(E.ReadTimeout) as caught:
        net.ask("GET", READ)
    assert "TOKEN" not in str(caught.value) and "timed out" in str(caught.value)


def test_without_a_route_it_stays_direct_and_does_not_hold_up_the_runner(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(angel.time, "monotonic", lambda: now[0])
    net = Net(direct=E.ConnectTimeout("x"))
    for _ in range(3):
        with pytest.raises(E.ConnectTimeout):
            net.ask(route=False)
    assert net.calls == ["direct"]                          # the other two failed at once
    now[0] += net.shim.DIRECT_RETRY_S + 1
    net.direct = None
    assert net.ask(route=False) == "direct" and net.ask(route=False) == "direct"


def test_a_failed_login_leaves_no_login_details_in_the_log():
    seen = []
    logger = logging.Logger("sdk")
    handler = logging.Handler()
    handler.emit = lambda r: seen.append(r.getMessage())
    logger.addHandler(handler)
    logger.addFilter(angel._HideRequestDetails())
    logger.error(f"Error occurred while making a POST request to {URL}. Headers: {{'X-PrivateKey': 'KEY'}}, "
                 "Request: {'clientcode': 'CLIENT',\n 'password': 'PIN%d', 'totp': '123456'}, Response: timed out")
    logger.error("Error. URL: u, Headers: {'Authorization': 'Bearer TOKEN'}, Request: {}")
    logger.info("in pool")
    text = "\n".join(seen)
    assert not any(x in text for x in ("KEY", "CLIENT", "PIN", "123456", "TOKEN"))
    assert "loginByPassword" in text and "Response: timed out" in text and "in pool" in text


def test_route_lookup_failure_or_no_route_means_direct(monkeypatch):
    adapter = angel.AngelAdapter(user_id="u", conn_id="u:angel#2", creds={})
    monkeypatch.setattr(cp, "read_endpoint", lambda u, c: ENDPOINT)
    assert adapter._read_endpoint() == ENDPOINT
    monkeypatch.setattr(cp, "read_endpoint", lambda u, c: 1 / 0)
    assert adapter._read_endpoint() is None
    monkeypatch.undo()
    monkeypatch.setattr(cp, "resolve_route", lambda *a: (_ for _ in ()).throw(cp.ControlError("none")))
    assert cp.read_endpoint("u", "u:angel") is None
