"""The sole HTTP transport for live order mutations. Never retries a submission.

Warm tunnels: each order used to open a new connection to the order proxy, a CONNECT tunnel and a
new TLS session with the broker -- about six PythonAnywhere (US) to Mumbai round trips, so Angel's
order send took ~1.7 s (15 Dec 2026: 1.73 s entry, 1.65 s exit). A connection that carried a full
broker answer is now kept for the next order on the same route and broker, used only while it was
active within WARM_MAX_IDLE_S. A runner keeps it active with keep_warm(): a background thread sends
a no-token profile read through it (no credentials, no order, no route quota) every WARM_EVERY_S
while the runner keeps registering an armed LIVE connection. Nothing is ever resent: a send that
fails on a kept connection is "uncertain" exactly like one on a new connection."""

import contextlib
import logging
import threading
import time
from http.cookiejar import DefaultCookiePolicy
from urllib.parse import quote

import requests

from live import control_plane as cp
from live import strategy_slots as slots
from storage.live_db import get_live_conn


log = logging.getLogger("live.order_transport")

WARM_MAX_IDLE_S = 75.0      # reuse a kept connection only this long after its last answer (Angel holds >= 90 s)
WARM_EVERY_S = 45.0         # keep_warm ping period
WARM_TARGET_TTL_S = 120.0   # a connection the runner stopped registering is no longer kept warm
POOL_MAX = 2                # kept connections per (route, broker)
ORDER_HOST = {"angel": "apiconnect.angelone.in", "zerodha": "api.kite.trade"}
# Answer with keep-alive and no credentials. Unknown Angel paths hit its firewall page with
# "Connection: close", which would drop the very tunnel the ping is meant to keep.
PING_URL = {
    "angel": "https://apiconnect.angelone.in/rest/secure/angelbroking/user/v1/getProfile",
    "zerodha": "https://api.kite.trade/",
}

_pool_lock = threading.Lock()
_pool: dict = {}            # (endpoint, broker) -> [(session, monotonic time of its last answer)]
_targets: dict = {}         # (user_id, conn_id) -> monotonic time the runner last registered it
_warmer = None
_last = threading.local()


class OrderTransportError(RuntimeError):
    pass


def _close(session):
    try:
        session.close()
    except Exception:
        pass


def _new_session(endpoint):
    session = requests.Session()
    session.trust_env = False
    session.proxies = {"http": endpoint, "https": endpoint}
    cookies = getattr(session, "cookies", None)
    if cookies is not None:             # every order carries only its own headers
        cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    return session


def _checkout(endpoint, broker, now=None):
    """(session, warm): the most recent kept connection still inside WARM_MAX_IDLE_S, else a new one."""
    now = time.monotonic() if now is None else now
    stale, warm = [], None
    with _pool_lock:
        free = _pool.get((endpoint, broker), [])
        while free:
            session, used = free.pop()
            if now - used <= WARM_MAX_IDLE_S:
                warm = session
                break
            stale.append(session)
    for session in stale:
        _close(session)
    return (warm, True) if warm is not None else (_new_session(endpoint), False)


def _checkin(endpoint, broker, session, now=None):
    now = time.monotonic() if now is None else now
    with _pool_lock:
        free = _pool.setdefault((endpoint, broker), [])
        free.append((session, now))
        extra = free[:-POOL_MAX]
        del free[:-POOL_MAX]
    for old, _ in extra:
        _close(old)


def _drain(response):
    """Read the whole body so the connection can carry the next request."""
    try:
        response.content
    except Exception:
        pass


def _reset_pool():
    """Close every kept connection (tests, shutdown)."""
    with _pool_lock:
        sessions = [x for free in _pool.values() for x, _ in free]
        _pool.clear()
        _targets.clear()
    for session in sessions:
        _close(session)


def last_tunnel():
    """'warm' or 'new': the connection this thread's last order send went out on."""
    return getattr(_last, "tunnel", None)


def clear_last_tunnel():
    _last.tunnel = None


def keep_warm(user_id, conn_id, now=None):
    """A runner calls this each cycle for a connection that may send orders soon. Cheap: it only
    records the connection; the warmer thread decides (armed LIVE, verified route) and pings."""
    global _warmer
    with _pool_lock:
        _targets[(user_id, conn_id)] = time.monotonic() if now is None else now
        if _warmer is None or not _warmer.is_alive():
            _warmer = threading.Thread(target=_warm_loop, daemon=True, name="order-tunnel-warmer")
            _warmer.start()


def warm_once(now=None):
    """One ping through each registered armed connection's route. Never raises, never logs a
    requests exception (it can carry the authenticated proxy URL)."""
    now = time.monotonic() if now is None else now
    with _pool_lock:
        for key in [k for k, at in _targets.items() if now - at > WARM_TARGET_TTL_S]:
            del _targets[key]
        targets = list(_targets)
    routes = set()
    for user_id, conn_id in targets:
        try:
            route = cp.order_endpoint(user_id, conn_id)
        except Exception:
            route = None
        if route and route[1] in PING_URL:
            routes.add(route)
    pinged = 0
    for endpoint, broker in routes:
        session, warm = _checkout(endpoint, broker)
        keep, started = False, time.monotonic()
        try:
            response = session.get(PING_URL[broker], timeout=(5, 5), allow_redirects=False)
            _drain(response)
            keep = str((getattr(response, "headers", None) or {}).get("Connection", "")).lower() != "close"
        except Exception:
            pass
        finally:
            if keep:
                _checkin(endpoint, broker, session)
            else:
                _close(session)
        pinged += 1
        log.debug("order tunnel ping %s %s %.2fs kept=%s", broker, "warm" if warm else "new",
                  time.monotonic() - started, keep)
    return pinged


def _warm_loop():
    while True:
        try:
            warm_once()
        except Exception:
            pass
        time.sleep(WARM_EVERY_S)


def _broker_reason(broker, data) -> str:
    """The broker's own rejection code and message, flattened and truncated.

    Only fields of the broker's response body are read (never request headers or
    the proxy endpoint), so nothing secret can leak into logs or alerts.
    """
    if not isinstance(data, dict):
        return "no reason given"
    code = data.get("error_type") if broker == "zerodha" else data.get("errorcode")
    message = data.get("message")
    parts = [str(p).strip() for p in (code, message) if p not in (None, "")]
    text = " ".join(" / ".join(parts).split())
    return text[:160] or "no reason given"


def send_order(adapter, operation, params, intent_key):
    broker = adapter.broker_name
    if broker not in ("angel", "zerodha"):
        raise cp.ControlError("Unsupported order broker")
    params = dict(params)
    if operation in ("modify", "cancel"):
        order_id = str(params.get("order_id") or params.get("orderid") or "")
        with contextlib.closing(get_live_conn()) as c:
            if not c.execute(
                "SELECT 1 FROM live_orders WHERE user_id=? AND " + slots.family_sql() + " AND broker_order_id=? AND dry_run=0",
                (adapter.user_id, *slots.family_args(adapter.conn_id), order_id),
            ).fetchone():
                raise cp.ControlError("Order does not belong to this connection")
    if broker == "zerodha":
        token = adapter._kite.access_token
        key = adapter._creds["api_key"]
        headers = {"X-Kite-Version": "3", "Authorization": f"token {key}:{token}"}
        variety = params.pop("variety", "regular")
        if variety != "regular":
            raise cp.ControlError("Unsupported order variety")
        url = "https://api.kite.trade/orders/regular"
        method = "POST"
        if operation in ("modify", "cancel"):
            url += "/" + quote(str(params.pop("order_id")), safe="")
            method = "PUT" if operation == "modify" else "DELETE"
        payload = {"data": params}
    else:
        headers = dict(adapter._smart.requestHeaders())
        headers["Authorization"] = "Bearer " + adapter._smart.access_token
        path = {
            "entry": "placeOrder",
            "exit": "placeOrder",
            "modify": "modifyOrder",
            "cancel": "cancelOrder",
        }.get(operation)
        if not path:
            raise cp.ControlError("Unsupported order operation")
        url = "https://apiconnect.angelone.in/rest/secure/angelbroking/order/v1/" + path
        method = "POST"
        payload = {"json": params}
    request_id, endpoint = cp.reserve(
        adapter.user_id,
        adapter.conn_id,
        operation,
        intent_key,
        broker=broker,
        identity=adapter._creds,
    )
    outcome = "uncertain"
    session, warm = _checkout(endpoint, broker)
    _last.tunnel = "warm" if warm else "new"
    keep = False
    try:
        response = session.request(
            method,
            url,
            headers=headers,
            timeout=(5, 15),
            allow_redirects=False,
            **payload,
        )
        _drain(response)
        keep = True     # a whole answer came back on this connection: fit for the next order
        if response.status_code == 429:
            outcome = "rejected"
            raise OrderTransportError(
                "Broker throttled the order; no automatic retry"
            )
        data = response.json()
        if response.status_code >= 500 or 300 <= response.status_code < 400:
            raise OrderTransportError(
                "Order outcome uncertain; reconcile broker order book"
            )
        accepted = (
            (data.get("status") == "success")
            if broker == "zerodha"
            else (data.get("status") is True)
        )
        if not accepted or response.status_code >= 400:
            outcome = "rejected"
            raise OrderTransportError(
                f"Broker rejected the order ({_broker_reason(broker, data)}); "
                "inspect broker order book"
            )
        result = data.get("data") or {}
        order_id = (
            result.get("order_id") if broker == "zerodha" else result.get("orderid")
        )
        if not order_id:
            raise OrderTransportError(
                "Order acknowledgement missing; reconcile broker order book"
            )
        outcome = "acknowledged"
        return str(order_id) if broker == "zerodha" else data
    except OrderTransportError:
        raise
    except Exception:
        # Never expose requests exceptions: they can embed authenticated proxy URLs.
        raise OrderTransportError(
            "Order outcome uncertain; reconcile broker order book before retrying"
        ) from None
    finally:
        if keep:
            _checkin(endpoint, broker, session)
        else:
            _close(session)
        cp.finish_request(request_id, outcome)


def verify_route(actor, route_id, revision):
    """One explicit admin probe; consumes route quota and sends no broker credentials."""
    import json
    import time
    import uuid
    from live import live_service as svc

    with cp.transaction() as c:
        cp.require_admin(actor, c)
        row = c.execute(
            "SELECT * FROM proxy_routes WHERE route_id=?", (route_id,)
        ).fetchone()
        if not row or row["revision"] != int(revision) or not row["enabled"]:
            raise cp.ControlError("Route changed or disabled; reload")
        counts = cp.usage(c, route_id)
        if (
            counts["second"] >= row["per_second"]
            or counts["minute"] >= row["per_minute"]
            or counts["day"] >= row["daily_quota"] - row["exit_reserve"]
            or counts["month"] >= row["monthly_quota"] - row["exit_reserve"]
        ):
            raise cp.ControlError("Route probe budget exhausted")
        endpoint = cp.validate_endpoint(
            svc._fernet().decrypt(row["endpoint_enc"]).decode()
        )
        rid = uuid.uuid4().hex
        c.execute(
            "INSERT INTO live_order_requests VALUES(?,?,?,?,?,?,?,?,?)",
            (
                rid,
                route_id,
                row["revision"],
                actor,
                "",
                "probe",
                rid,
                time.time(),
                "reserved",
            ),
        )
    observed = None
    try:
        with requests.Session() as session:
            session.trust_env = False
            session.proxies = {"http": endpoint, "https": endpoint}
            response = session.get(
                "https://api.ipify.org?format=json",
                timeout=(5, 10),
                allow_redirects=False,
            )
            response.raise_for_status()
            observed = response.json()["ip"]
        if observed not in json.loads(row["expected_ips"]):
            raise cp.ControlError("Observed IP does not match the route expected IPs")
    except Exception:
        with cp.transaction() as c:
            c.execute(
                "UPDATE proxy_routes SET verified_at=NULL,observed_ip=NULL WHERE route_id=? AND revision=?",
                (route_id, revision),
            )
            cp.audit(c, actor, "egress_failed", route_id, {"revision": revision})
        raise cp.ControlError(
            "Egress verification failed; check proxy credentials and expected IPs"
        ) from None
    finally:
        cp.finish_request(rid, "probe")
    with cp.transaction() as c:
        c.execute(
            "UPDATE proxy_routes SET verified_at=?,observed_ip=? WHERE route_id=? AND revision=?",
            (time.time(), observed, route_id, revision),
        )
        cp.audit(
            c,
            actor,
            "egress_verified",
            route_id,
            {"revision": revision, "observed_ip": observed},
        )
