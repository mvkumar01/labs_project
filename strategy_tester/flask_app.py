"""Flask integration for the Labs site (labs_project on PythonAnywhere).

Usage (from the WSGI file, after the Labs app is imported):

    from strategy_tester.flask_app import install
    install(application)

install() registers the Strategy Tester API under /labs/strategy-tester/ and makes
/labs/backtest render the Strategy Tester page. It does not modify any Labs files.
"""
from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections import deque
from pathlib import Path

from flask import Blueprint, Response, current_app, json, jsonify, render_template, request
from itsdangerous import BadData, URLSafeTimedSerializer

from . import result_archive, service

log = logging.getLogger("strategy-tester")
BASE = "/labs/strategy-tester"
PKG = Path(__file__).resolve().parent

bp = Blueprint("strategy_tester", __name__, url_prefix=BASE,
               template_folder=str(PKG / "templates"),
               static_folder=str(PKG / "static"), static_url_path="/static")


def _clean(o):
    """JSON-safe: NaN/inf -> null (browsers reject NaN in JSON)."""
    if isinstance(o, float):
        return None if math.isnan(o) or math.isinf(o) else o
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


def _json(payload, status: int = 200) -> Response:
    payload = _clean(payload)
    if status == 200 and isinstance(payload, dict) and payload.get("results") and request.method == "POST":
        try:
            payload["run"] = result_archive.save(payload)
        except (OSError, ValueError, result_archive.sqlite3.Error):
            log.exception("Could not archive completed assessment")
            payload["archive_unavailable"] = True
    return Response(json.dumps(payload, default=str), status=status, mimetype="application/json")


@bp.get("/api/runs/<run_id>")
def saved_result(run_id):
    raw = result_archive.read(run_id) if len(run_id) == 32 else None
    if raw is None:
        return _json({"detail": "This result link is unavailable."}, 404)
    return Response(raw, mimetype="application/json", headers={"Cache-Control": "private, no-store",
                    "X-Robots-Tag": "noindex"})


# Per-visitor limit on the endpoints that download data and run backtests (the page is public, PA web workers are
# few and shared with the labs site, and a Claude key would make every query cost money).
RATE_LIMIT = int(os.environ.get("ST_RATE_LIMIT", "20"))          # requests ...
RATE_WINDOW_S = float(os.environ.get("ST_RATE_WINDOW_S", "300"))  # ... per this many seconds, per client
_hits: dict[str, deque] = {}
_hits_lock = threading.Lock()


def _client_id() -> str:
    fwd = request.headers.get("X-Forwarded-For", "")
    return (fwd.split(",")[0].strip() if fwd else "") or request.remote_addr or "?"


def _rate_limited() -> bool:
    now, key = time.time(), _client_id()
    with _hits_lock:
        q = _hits.setdefault(key, deque())
        while q and now - q[0] > RATE_WINDOW_S:
            q.popleft()
        if len(q) >= RATE_LIMIT:
            return True
        q.append(now)
        if len(_hits) > 5000:                      # forget idle clients
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > RATE_WINDOW_S]:
                _hits.pop(k, None)
    return False


def _guard(fn, *args):
    try:
        return _json(fn(*args))
    except service.ServiceError as e:
        return _json({"detail": e.message}, e.status)
    except Exception:  # never surface a raw 500 page to the UI
        log.exception("strategy tester request failed")
        return _json({"detail": "The backtest could not complete. Try again or shorten the date range."}, 500)


@bp.get("/api/status")
def api_status():
    return _guard(service.status)


@bp.get("/api/strategies")
def api_strategies():
    return _guard(service.strategies)


@bp.post("/api/query")
def api_query():
    if _rate_limited():
        return _json({"detail": "Too many requests - wait a few minutes and try again."}, 429)
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return _json({"detail": "Expected a JSON object."}, 400)
    if body.get("preview") is True:
        return _guard(_preview, body.get("prompt", ""))
    if "confirmation" in body:
        return _guard(_confirmed_query, body["confirmation"])
    return _guard(_query_with_detail_links, body.get("prompt", ""))


def _preview_signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="strategy-tester-preview-v1")


def _preview(prompt: str) -> dict:
    spec = service.prepare(prompt)
    confirmation = _preview_signer().dumps({"prompt": prompt, "spec": spec})
    return {"intent": "preview", "spec": spec, "confirmation": confirmation}


def _confirmed_query(confirmation: str) -> dict:
    try:
        if not isinstance(confirmation, str) or len(confirmation) > 15_000:
            raise BadData("Invalid confirmation")
        approved = _preview_signer().loads(confirmation, max_age=900)
    except BadData as exc:
        raise service.ServiceError(409, "This preview expired. Submit the prompt to review it again.") from exc
    return _query_with_detail_links(approved["prompt"], approved["spec"])


def _detail_signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="strategy-tester-comparison-v1")


def _query_with_detail_links(prompt: str, spec: dict | None = None) -> dict:
    result = service.query(prompt, spec) if spec is not None else service.query(prompt)
    if result.get("intent") == "compare":
        for row in result["results"]:
            row["detail_token"] = _detail_signer().dumps(row.pop("detail_context"))
    return result


def _backtest_detail(body: dict) -> dict:
    if not isinstance(body, dict):
        raise service.ServiceError(400, "Expected a JSON object.")
    if "detail_token" not in body:
        return service.detail(body)
    try:
        token = body["detail_token"]
        if not isinstance(token, str) or len(token) > 15_000:
            raise BadData("Invalid detail token")
        context = _detail_signer().loads(token)
    except BadData as exc:
        raise service.ServiceError(409, "This comparison link is invalid. Run the comparison again.") from exc
    return service.detail({}, verified_context=context)


@bp.post("/api/backtest")
def api_backtest():
    if _rate_limited():
        return _json({"detail": "Too many requests - wait a few minutes and try again."}, 429)
    return _guard(_backtest_detail, request.get_json(silent=True) or {})


def _asset_version() -> int:
    """Cache-buster: changes whenever the frontend files change."""
    return int(max((PKG / "static" / f).stat().st_mtime for f in ("st.js", "st.css")))


def page():
    return render_template("strategy_tester/page.html", base=BASE, version=_asset_version())


@bp.get("/")
def page_direct():
    return page()


def install(app, replace_endpoint: str = "labs.backtest_page") -> None:
    """Register the blueprint and serve the Strategy Tester at the Labs backtest URL."""
    app.register_blueprint(bp)
    if replace_endpoint in app.view_functions:
        app.view_functions[replace_endpoint] = page
    log.info("Strategy Tester installed at %s and %s", BASE, replace_endpoint)
