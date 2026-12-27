"""
live_routes.py — Flask blueprint `live_bp` mounted at /live (spec §11).

MULTI-USER (spec §2, §11): a generic N-user system. Users register and log in;
the session carries `user_id`. EVERY authenticated route derives
`user_id = current_user_id()` and `conn_id = svc.conn_id_for(user_id, broker)`
from the session — NEVER from a client-supplied value — and shows/mutates ONLY
that user's own rows. A user can never read or control another user's state.

HARD CONSTRAINT: routes never place or exit orders; broker reads are limited to
auth/funds refresh; no route imports a broker SDK. Going live is a config flag the always-on
`live_runner` observes — never the web layer.

Isolation: imports ONLY live.live_service, live.live_executor (pure 3-mode
machine + DB-only gate evaluation), live.auth_gate. NEVER imports
labs.services.* / labs.engine.* / a broker SDK.

Security: all POST routes are CSRF-protected and (except register/login) require
a session user_id (enforced by live.auth_gate.register_auth_gate in app.py).
TOTP secret / PIN / API secret / passcode are WRITE-ONLY — never echoed in any
GET or JSON response. GET cred routes show only `set` / `unset` status.
"""
import logging
import secrets
import hmac
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from flask import (
    Blueprint, render_template, request, redirect, url_for, session, jsonify,
)

from live import live_service as svc
from live import live_executor as ex
from live import crudem_contract as crude_contract
from live import control_plane as cp
from live import proposer_sizing as sizing
from live import strategy_slots as slots
from live import hand_close
from live.engine import proposer_engine as pe
from live.auth_gate import (
    current_user_id, login_throttled, record_attempt, issue_csrf, csrf_protect,
    registration_open, verify_invite_code,
)
from live.brokers.zerodha import build_login_url, exchange_request_token

log = logging.getLogger("live.routes")

live_bp = Blueprint("live", __name__, url_prefix="/live")


@live_bp.context_processor
def _nav_context():
    """Every Live page shows the same nav; Administration only for admins."""
    try:
        user_id = current_user_id()
        return {"is_admin": bool(user_id) and cp.is_admin(user_id)}
    except Exception:                                   # noqa: BLE001 - nav must never 500
        return {"is_admin": False}

SUPPORTED_BROKERS = {
    "zerodha": {
        "label": "Zerodha Kite Connect",
        "fields": [
            {"name": "api_key", "label": "API Key", "secret": False},
            {"name": "api_secret", "label": "API Secret", "secret": True},
        ],
    },
    "angel": {
        "label": "Angel One SmartAPI",
        "fields": [
            {"name": "api_key", "label": "API Key", "secret": False},
            {"name": "client_code", "label": "Client Code", "secret": False},
            {"name": "pin", "label": "PIN", "secret": True},
            {"name": "totp_secret", "label": "TOTP Secret", "secret": True},
        ],
    },
}

LOT_SIZES = {"NIFTY": 65, "BANKNIFTY": 30, "SENSEX": 20}

# No lot ceiling (operator, 2026-10-02). One order cannot exceed the exchange freeze
# quantity (SENSEX 1,000 / NIFTY 1,800 units): the bots size an entry down to it, and
# step down further when the broker refuses the size (live_executor size step-down).
FREEZE_QTY = ex.FREEZE_QTY


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _valid_date(value: str | None) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return value
    except ValueError:
        return None


def _status_trade_date() -> str:
    return _valid_date(request.args.get("trade_date")) or svc.today_ist_iso()


def _status_date_range() -> tuple[str, str]:
    """Inclusive IST date range for trade history: ?date_from=&date_to=
    (or legacy single ?trade_date=). Defaults to today/today."""
    single = _valid_date(request.args.get("trade_date"))
    date_from = _valid_date(request.args.get("date_from")) or single or svc.today_ist_iso()
    date_to = _valid_date(request.args.get("date_to")) or single or svc.today_ist_iso()
    if date_to < date_from:
        date_from, date_to = date_to, date_from
    return date_from, date_to


def _is_stale_iso(value: str | None, *, max_age_s: int) -> bool:
    if not value:
        return True
    try:
        stamp = datetime.fromisoformat(str(value))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - stamp).total_seconds() > max_age_s
    except Exception:
        return True


def _current_conn_id():
    """Derive this user's active conn_id from session user_id + selected broker.
    Returns (user_id, broker, conn_id) or (user_id, None, None) if no broker
    selected yet. NEVER trusts a client-supplied id."""
    user_id = current_user_id()
    broker = (svc.get_selected_broker(user_id) or "").lower() if user_id else None
    if broker not in SUPPORTED_BROKERS:
        broker = None
    if user_id and not broker:
        broker = svc.get_selected_broker(user_id)
        if broker:
            session["live_broker"] = broker
    if broker:
        session['live_broker'] = broker
    conn_id = svc.conn_id_for(user_id, broker) if (user_id and broker) else None
    return user_id, broker, conn_id


def _current_slot():
    """(user_id, broker, account conn_id, selected strategy slot id). The slot is the one picked on the status page
    (session['live_slot']) when it still belongs to this user's account, else the account's own first slot. Strategy
    settings, arming, kill and status act on the slot; broker routes (credentials, login, funds) on the account."""
    user_id, broker, conn_id = _current_conn_id()
    if not conn_id:
        return user_id, broker, None, None
    chosen = session.get("live_slot")
    ids = slots.list_slots(user_id, conn_id)
    return user_id, broker, conn_id, (chosen if chosen in ids else conn_id)


def _normalize_username(username: str) -> str:
    return (username or "").strip().lower()


def _account_ref_from_creds(broker: str, creds: dict) -> str | None:
    if broker == "angel":
        client_code = str(creds.get("client_code") or "").strip()
        return f"angel:{client_code}" if client_code else None
    if broker == "zerodha":
        user_id = str(creds.get("user_id") or "").strip()
        return f"zerodha:{user_id}" if user_id else None
    return None


def _adapter_for(broker: str, *, user_id: str, conn_id: str, creds: dict):
    """Build a broker adapter without importing SDKs outside live/brokers."""
    if broker == "angel":
        if svc.get_config(user_id, conn_id, "strategy_version") == "gold_cci_v2":
            from live.brokers.gold_angel import GoldAngelAdapter
            return GoldAngelAdapter(user_id=user_id, conn_id=conn_id, creds=creds)
        if crude_contract.selected(svc.get_config(user_id, conn_id, "strategy_version")):
            from live.brokers.crudem_angel import CrudemAngelAdapter
            return CrudemAngelAdapter(user_id=user_id, conn_id=conn_id, creds=creds)
        from live.brokers.angel import AngelAdapter
        return AngelAdapter(user_id=user_id, conn_id=conn_id, creds=creds)
    if broker == "zerodha":
        if svc.get_config(user_id, conn_id, "strategy_version") == "gold_cci_v2":
            from live.brokers.gold_zerodha import GoldZerodhaAdapter
            return GoldZerodhaAdapter(user_id=user_id, conn_id=conn_id, creds=creds)
        from live.brokers.zerodha import ZerodhaAdapter
        return ZerodhaAdapter(user_id=user_id, conn_id=conn_id, creds=creds)
    raise ValueError(f"unsupported broker: {broker}")


def _connection_status_for_refresh(broker: str, creds: dict, connected: bool) -> str:
    """Persist an honest broker status after an auth/funds refresh attempt."""
    if connected:
        return "connected"
    if broker == "zerodha":
        return "disconnected" if creds.get("access_token") else "configured"
    if broker == "angel":
        required = ("api_key", "client_code", "pin", "totp_secret")
        return "disconnected" if all(creds.get(k) for k in required) else "configured"
    return "disconnected"


def _refresh_broker_funds(user_id: str, broker: str, conn_id: str,
                          creds: dict | None = None) -> bool:
    """Connect once and persist a non-secret funds snapshot for /live/."""
    creds = creds if creds is not None else None
    try:
        creds = creds if creds is not None else svc.load_credentials(user_id, conn_id)
        adapter = _adapter_for(broker, user_id=user_id, conn_id=conn_id, creds=creds)
        adapter.connect()
        connected = bool(adapter.is_connected())
        funds = None
        funds_error = ""
        if connected:
            try:
                funds = adapter.available_funds()
                if funds is None:
                    funds_error = "funds_unavailable"
            except Exception as exc:
                funds_error = type(exc).__name__
        row = svc.get_connection(user_id, conn_id)
        svc.upsert_connection(
            user_id,
            conn_id,
            broker=broker,
            account_label=(row.get("account_label")
                           or creds.get("client_code")
                           or creds.get("user_id")
                           or creds.get("api_key")
                           or broker),
            account_ref=adapter.account_ref(),
            status=_connection_status_for_refresh(broker, creds, connected),
        )
        svc.update_connection_funds(user_id, conn_id, funds, funds_error)
        return connected
    except Exception as exc:
        try:
            if creds is None:
                creds = svc.load_credentials(user_id, conn_id)
        except Exception:
            creds = {}
        row = svc.get_connection(user_id, conn_id)
        if row:
            svc.upsert_connection(
                user_id,
                conn_id,
                broker=broker,
                account_label=row.get("account_label"),
                account_ref=row.get("account_ref"),
                status=_connection_status_for_refresh(broker, creds or {}, False),
            )
        svc.update_connection_funds(user_id, conn_id, None, type(exc).__name__)
        log.warning("funds refresh failed user=%s broker=%s err=%s",
                    user_id, broker, type(exc).__name__)
        return False


# ══════════════════════════════════════════════════════════════════════════
# REGISTER / LOGIN / LOGOUT (multi-user identity, spec §10)
# ══════════════════════════════════════════════════════════════════════════
@live_bp.route("/register", methods=["GET", "POST"])
def register():
    svc.ensure_schema()
    # Self-service registration is gated by an invite code (env LIVE_INVITE_CODE).
    # Fails closed: with no code configured, registration is disabled entirely.
    open_reg = registration_open()
    if request.method == "GET":
        session.permanent = True        # the token's cookie survives the phone closing the browser (30 min)
        return render_template("live_register.html", csrf_token=issue_csrf(),
                               registration_open=open_reg,
                               error=request.args.get("error"))
    if not _csrf_ok():
        return render_template("live_register.html", csrf_token=issue_csrf(),
                               registration_open=open_reg,
                               error="Session expired, try again."), 400
    if not open_reg:
        return render_template("live_register.html", csrf_token=issue_csrf(),
                               registration_open=False,
                               error="Registration is closed. Ask the operator for access."), 403
    username = _normalize_username(request.form.get("username", ""))
    passcode = request.form.get("passcode", "")
    confirm_passcode = request.form.get("confirm_passcode", "")
    invite = request.form.get("invite_code", "")
    if login_throttled(username):
        return render_template("live_register.html", csrf_token=issue_csrf(),
                               registration_open=True,
                               error="Too many attempts. Wait a minute."), 429
    record_attempt(username)
    if not verify_invite_code(invite):  # never logs the code
        return render_template("live_register.html", csrf_token=issue_csrf(),
                               registration_open=True,
                               error="Invalid invite code."), 403
    if not username or not passcode:
        return render_template("live_register.html", csrf_token=issue_csrf(),
                               registration_open=True,
                               error="Username and passcode are required."), 400
    if passcode != confirm_passcode:
        return render_template("live_register.html", csrf_token=issue_csrf(),
                               registration_open=True,
                               error="Passcodes do not match."), 400
    try:
        user_id = svc.create_user(username, passcode)
    except ValueError:
        return render_template("live_register.html", csrf_token=issue_csrf(),
                               error="That username is taken."), 409
    session.clear()
    session["user_id"] = user_id
    session.permanent = True
    log.info("registered new user (username len=%d)", len(username))
    return redirect(url_for("live.connect"))


@live_bp.route("/login", methods=["GET", "POST"])
def login():
    svc.ensure_schema()
    if request.method == "GET":
        session.permanent = True        # the token's cookie survives the phone closing the browser (30 min)
        return render_template("live_login.html", csrf_token=issue_csrf(),
                               error=request.args.get("error"))
    if not _csrf_ok():
        return render_template("live_login.html", csrf_token=issue_csrf(),
                               error="Session expired, try again."), 400
    username = _normalize_username(request.form.get("username", ""))
    passcode = request.form.get("passcode", "")
    if login_throttled(username):
        return render_template("live_login.html", csrf_token=issue_csrf(),
                               error="Too many attempts. Wait a minute."), 429
    record_attempt(username)
    user_id = svc.verify_user(username, passcode)  # never logs the passcode
    if user_id:
        session.clear()
        session["user_id"] = user_id
        selected_broker = svc.get_selected_broker(user_id)
        if selected_broker:
            session["live_broker"] = selected_broker
        session.permanent = True
        return redirect(url_for("live.dashboard"))
    log.warning("failed /live/login attempt")
    return render_template("live_login.html", csrf_token=issue_csrf(),
                           error="Incorrect username or passcode."), 401


@live_bp.route("/logout", methods=["POST"])
@csrf_protect
def logout():
    session.clear()
    return redirect(url_for("live.login"))


def _csrf_ok() -> bool:
    """CSRF check usable inside the auth routes (which can't use the decorator
    because they run before a user_id exists)."""
    from live.auth_gate import check_csrf
    return check_csrf()


# ══════════════════════════════════════════════════════════════════════════
# DASHBOARD / STATUS PAGE (scoped to the session user)
# ══════════════════════════════════════════════════════════════════════════
@live_bp.route("/")
def dashboard():
    svc.ensure_schema()
    user_id, broker, _account, conn_id = _current_slot()
    connection = svc.get_connection(user_id, conn_id) if conn_id else {}
    if not connection:
        return redirect(url_for("live.connect"))
    return render_template(
        "live.html",
        is_admin=cp.is_admin(user_id),
        csrf_token=issue_csrf(),
        username=(svc.get_user(user_id) or {}).get("username", ""),
        mode=svc.get_mode(user_id, conn_id),
        kill_switch=svc.is_kill_switch_on(user_id, conn_id),
        connection=connection,
        configured=bool(connection),
        lots=svc.get_lots(user_id, conn_id),
        daily_loss_cap=svc.get_daily_loss_cap(user_id, conn_id),
        strategy_label=_strategy_label(user_id, conn_id),
        trade_date=svc.today_ist_iso(),
        slot_label=_slot_label(user_id, conn_id),
        add_presets={k: _short_label(v) for k, v in offered_presets(None).items()},
    )


# ══════════════════════════════════════════════════════════════════════════
# CONNECT — broker selector (this user)
# ══════════════════════════════════════════════════════════════════════════
@live_bp.route("/connect", methods=["GET", "POST"])
@csrf_protect
def connect():
    svc.ensure_schema()
    user_id = current_user_id()
    if request.method == "GET":
        selected = (
            session.get("live_broker")
            or svc.get_selected_broker(user_id)
            or "angel"
        )
        return render_template(
            "live_connect.html",
            csrf_token=issue_csrf(),
            brokers=SUPPORTED_BROKERS,
            selected=selected if selected in SUPPORTED_BROKERS else "angel",
        )
    broker = request.form.get("broker", "")
    if broker not in SUPPORTED_BROKERS:
        return redirect(url_for("live.connect"))
    return redirect(url_for("live.credentials", broker=broker))


# ══════════════════════════════════════════════════════════════════════════
# CREDENTIALS — per-broker write-only form (this user's conn)
# ══════════════════════════════════════════════════════════════════════════
@live_bp.route("/credentials/<broker>", methods=["GET", "POST"])
@csrf_protect
def credentials(broker):
    svc.ensure_schema()
    if broker not in SUPPORTED_BROKERS:
        return redirect(url_for("live.connect"))
    user_id = current_user_id()
    spec = SUPPORTED_BROKERS[broker]
    conn_id = svc.conn_id_for(user_id, broker)

    if request.method == "GET":
        # SAFE status only — never echo secret values.
        return render_template(
            "live_credentials.html",
            csrf_token=issue_csrf(),
            broker=broker,
            broker_label=spec["label"],
            fields=spec["fields"],
            cred_status=svc.credentials_status(user_id, conn_id),
        )

    # POST — collect, encrypt, persist. NEVER log/echo the form dict.
    try:
        existing = svc.load_credentials(user_id, conn_id)
    except Exception:
        existing = {}
    creds = dict(existing)
    for f in spec["fields"]:
        val = request.form.get(f["name"], "").strip()
        if val:
            creds[f["name"]] = val
    if not creds:
        return redirect(url_for("live.credentials", broker=broker))

    if broker == 'zerodha' and any(creds.get(k) != existing.get(k) for k in ('api_key','api_secret')):
        for key in ('access_token','public_token','request_token','user_id'):
            creds.pop(key, None)

    try:
        cp.save_connection_credentials(user_id,conn_id,broker,creds,existing)
    except cp.ControlError as exc:
        return redirect(url_for('live.credentials',broker=broker,error=str(exc)))
    log.info("stored credentials user=%s broker=%s (fields=%s)",
             user_id, broker, sorted(creds.keys()))  # field NAMES only
    if broker == "zerodha" and creds.get("api_key") and creds.get("api_secret"):
        return redirect(url_for("live.zerodha_login"))
    if broker == "angel":
        if not _refresh_broker_funds(user_id, broker, conn_id, creds):
            return redirect(url_for('live.credentials', broker=broker, error='Broker authentication failed; active broker unchanged'))
        try:
            cp.activate_broker(user_id, broker)
            session['live_broker'] = broker
        except cp.ControlError as exc:
            return redirect(url_for('live.credentials', broker=broker, error=str(exc)))
    return redirect(url_for("live.configure"))


@live_bp.route("/zerodha/login")
def zerodha_login():
    user_id = current_user_id()
    conn_id = svc.conn_id_for(user_id, "zerodha")
    try:
        creds = svc.load_credentials(user_id, conn_id)
    except Exception:
        creds = {}
    api_key = str(creds.get("api_key") or "").strip()
    if not api_key:
        return redirect(url_for("live.credentials", broker="zerodha"))
    session['kite_login_pending'] = _now_iso()
    session['kite_login_state'] = secrets.token_urlsafe(32)
    return redirect(build_login_url(api_key, session['kite_login_state']))


# ══════════════════════════════════════════════════════════════════════════
# ZERODHA OAUTH CALLBACK (host-pinned; stores encrypted token only, this user)
# ══════════════════════════════════════════════════════════════════════════
@live_bp.route("/zerodha/callback")
def zerodha_callback():
    user_id = current_user_id()
    request_token = request.args.get("request_token", "")
    pending = session.pop('kite_login_pending', None)
    expected_state = session.pop('kite_login_state', '')
    if not pending or not expected_state or not hmac.compare_digest(expected_state, request.args.get('state','')) or _is_stale_iso(pending, max_age_s=600):
        return redirect(url_for('live.credentials', broker='zerodha', error='Login expired; start Kite login again'))
    conn_id = svc.conn_id_for(user_id, "zerodha")
    if request_token:
        try:
            blob = svc.load_credentials(user_id, conn_id)
        except Exception:
            blob = {}
        api_key = str(blob.get("api_key") or "").strip()
        api_secret = str(blob.get("api_secret") or "").strip()
        previous_blob = dict(blob)
        try:
            if not api_key or not api_secret:
                raise ValueError('Missing credentials')
            fresh = exchange_request_token(api_key=api_key, api_secret=api_secret, request_token=request_token)
            if not fresh.get('access_token'):
                raise ValueError('Missing access token')
            blob.update(fresh)
        except Exception as exc:
            log.warning("zerodha token exchange failed user=%s err=%s", user_id, type(exc).__name__)
            return redirect(url_for('live.credentials', broker='zerodha', error='Kite login failed; active broker unchanged'))
        blob.pop('request_token', None)
        try:
            cp.save_connection_credentials(user_id,conn_id,'zerodha',blob,previous_blob)
        except cp.ControlError as exc:
            return redirect(url_for('live.credentials',broker='zerodha',error=str(exc)))
        if not _refresh_broker_funds(user_id, "zerodha", conn_id, blob):
            return redirect(url_for('live.credentials', broker='zerodha', error='Kite authentication failed; active broker unchanged'))
        try:
            cp.activate_broker(user_id,'zerodha')
            session['live_broker'] = 'zerodha'
        except cp.ControlError as exc:
            return redirect(url_for('live.credentials', broker='zerodha', error=str(exc)))
    return redirect(url_for("live.configure"))


@live_bp.route('/select_broker/<broker>', methods=['POST'])
@csrf_protect
def select_broker(broker):
    if broker not in SUPPORTED_BROKERS:
        return 'Unsupported broker', 400
    user_id = current_user_id()
    if not _refresh_broker_funds(user_id, broker, svc.conn_id_for(user_id, broker)):
        return redirect(url_for('live.credentials', broker=broker, error='Reconnect this broker before selecting it'))
    try:
        cp.activate_broker(user_id,broker)
    except cp.ControlError as exc:
        return redirect(url_for('live.credentials',broker=broker,error=str(exc)))
    session['live_broker']=broker
    return redirect(url_for('live.dashboard'))


# Selectable strategy presets -> (decision_engine, strategy_version). Available
# to every user from the configure screen. The runner gates on these two configs
# (decision_engine == "champion_replay" enables the champion replay; combined
# with the strategy version it enables the corresponding overlay).
STRATEGY_PRESETS = {
    "nifty_omega": ("nifty_omega", "nifty_omega"),
    # The bn_selective paper book on Bank Nifty monthly options (live/engine/bn_selective.py).
    "bn_selective": ("bn_selective", "bn_selective"),
    "gold_cci_v2": ("gold_cci", "gold_cci_v2"),
    "crudem_combo_v1": ("crudem_combo", "crudem_combo_v1"),
    "crudem_trailing_v1": ("crudem_combo", "crudem_trailing_v1"),
    "legacy_v211":   ("signal_engine",   "hybrid_alpha_v28"),
    "champion_v211": ("champion_replay", "v2.11"),
    "champion_v211b": ("champion_replay", "v2.11b"),
    "champion_v212": ("champion_replay", "v2.12"),
    "champion_v212_close_confirmed": (
        "champion_replay", "v2.12_closed_confirmed"
    ),
    "champion_v212_b10": ("champion_replay", "v2.12_b10"),
    "champion_v214": ("champion_replay", "v2.14"),
    # v2.14 with the Renko 30 overlay of paper book v2.14 C and no new position from 14:00.
    "champion_v214e": ("champion_replay", "v2.14e"),
    "champion_v213": ("champion_replay", "v2.13"),
    # SENSEX options, run by its own runner process (live/proposer_runner.py).
    "proposer_dt25": ("proposer", "proposer_dt25"),
    # The same Proposer with the 1-min price-action exit and a one-loss-per-day stop.
    "proposer_dt25_px": ("proposer", "proposer_dt25_px"),
    # The base Proposer taking only entries that go with the day (75 points beyond the 09:15 close),
    # premium floor at -20%.
    "proposer_dt25_v3": ("proposer", "proposer_dt25_v3"),
    # Sensex V4 / V5: v3 at a 3.5% day target with Sentinel's strike and the 270 s wait. One preset; its
    # loss floor (SENSEX_V45_FLOORS) picks the version: -20% of the premium is proposer_dt35_v3 (Sensex V4),
    # 150 SENSEX points against the entry is proposer_dt35_v5 (Sensex V5). The default is V4.
    "proposer_sensex_v45": ("proposer", "proposer_dt35_v3"),
    "nifty_scalper_v1": ("proposer", "proposer_nifty_scalper_v1"),
    "nifty_scalper_v3": ("proposer", "proposer_nifty_scalper_v3"),
    "nifty_scalper_v3_reverse": ("proposer", pe.STRATEGY_VERSION_NIFTY_SCALPER_V3_REVERSE),
    "nifty_scalper_v4": ("proposer", "proposer_nifty_scalper_v4"),
    "nifty_scalper_v5_guard": ("proposer", pe.STRATEGY_VERSION_NIFTY_SCALPER_V5_GUARD),
    # One index per connection (live/engine/oi_unwind_engine.py).
    "oi_unwind_nifty": ("proposer", pe.STRATEGY_VERSION_OI_UNWIND_NIFTY),
    "oi_unwind_sensex": ("proposer", pe.STRATEGY_VERSION_OI_UNWIND_SENSEX),
}
SENSEX_V45 = "proposer_sensex_v45"
SENSEX_V45_FLOORS = {
    "premium_20": ("proposer_dt35_v3", "Premium down 20% (Sensex V4)"),
    "spot_150": ("proposer_dt35_v5", "SENSEX 150 points against the entry (Sensex V5, no premium floor)"),
}
STRATEGY_LABELS = {
    "nifty_omega": "Nifty Omega V2",
    "bn_selective": ("Bank Nifty Selective (alpha crossing that lands at 60+; one trade a day; 200-point stop, "
                     "trail 50 after 100; ATM monthly option)"),
    "gold_cci_v2": "Gold CCI V2 (GOLD futures short; 3% daily net target; bullish entry filter)",
    "crudem_combo_v1": "CRUDEOILM Combo (six rules, long and short; stop at Angel One, flat 23:29)",
    "crudem_trailing_v1": "CRUDEOILM Combo trailing (EMA / ATR15 / BE 1.5R / 0.75R trail)",
    "legacy_v211":   "Alpha v2.11 (legacy)",
    "champion_v211": "Alpha v2.11",
    "champion_v211b": "Alpha 2.11 replay (B)",
    "champion_v212": "Alpha v2.12",
    "champion_v212_close_confirmed": "Alpha v2.12 (close-confirmed)",
    "champion_v212_b10": "Alpha v2.14 A (B10: 10-pt stop buffer)",
    "champion_v214": "Alpha v2.14 B (v2.11 replay (B) + B10)",
    "champion_v214e": "Alpha v2.14 E (v2.14 C: Renko 30 exit and re-entry; no new position from 14:00)",
    "champion_v213": "Alpha v2.13",
    "proposer_dt25": "SENSEX Proposer (2.5% day target)",
    "proposer_dt25_px": "SENSEX Proposer + Renko-50 exit, one loss per day",
    "proposer_dt25_v3": "SENSEX Proposer v3 (improved: trades only with the day's direction, stop at -20%)",
    "proposer_sensex_v45": "Sensex V4 / V5 (v3 with the day, Sentinel strike, 270 s wait; "
                           "loss floor and day target chosen below)",
    "nifty_scalper_v1": "Nifty Scalper V1 (Sensex V5 signals on NIFTY options; 1.5% day target)",
    "nifty_scalper_v3": "Nifty Scalper V3 (V1 with the predictor printing every 3 min; 1.5% day target)",
    "nifty_scalper_v3_reverse": "Nifty Scalper V3 Reverse (opposite option, original V3 1.5% day target and exits)",
    "nifty_scalper_v4": "Nifty Scalper V4 (V3 with no entry near a CPR level or after a doji / hammer candle; 1.5% day target)",
    "nifty_scalper_v5_guard": ("Nifty Scalper V5 guard (V4 entries; out only at the 2.5% day target or 40 NIFTY points "
                               "against; one loss a day; no entry once India VIX closes above 16)"),
    "oi_unwind_nifty": "OI Unwind NIFTY (5-min close through an unwinding wall; stop 30, next CPR; ATM next expiry)",
    "oi_unwind_sensex": "OI Unwind SENSEX (5-min close through an unwinding wall; stop 97.2, next CPR; ATM next expiry)",
}
NIFTY_SCALPER_PRESETS = ("nifty_scalper_v1", "nifty_scalper_v3", "nifty_scalper_v4")   # day target editable


# Presets offered on the configure page (Vipin, 2026-11-06: "it's pretty crowded"). Every other preset is archived:
# its code, engine version and KNOWN_VERSIONS entry stay, an account already on it keeps it (shown and saveable), and
# adding its key here brings it back.
# Nifty Scalper V4 archived 2026-12-06 (Vipin: "disable only Nifty Scalper V4 live"; V5 guard replaces it).
ACTIVE_PRESETS = ("nifty_omega", "bn_selective", "gold_cci_v2", "crudem_combo_v1", "crudem_trailing_v1", "champion_v214e", SENSEX_V45,
                  "nifty_scalper_v5_guard",
                  "nifty_scalper_v3_reverse", "oi_unwind_nifty", "oi_unwind_sensex")


def offered_presets(current: str | None) -> dict:
    """Configure-page choices: the active presets, plus the account's current one if it is archived."""
    return {k: v for k, v in STRATEGY_LABELS.items() if k in ACTIVE_PRESETS or k == current}


def _short_label(label: str) -> str:
    """"Nifty Scalper V4 (V3 with ...)" -> "Nifty Scalper V4"; a short qualifier such as "(legacy)" stays."""
    head, _, rest = label.partition(" (")
    return label if rest and len(rest) <= 16 else head


# Stored strategy version -> the name shown in the order and trade tables (Vipin, 2026-11-05).
STRATEGY_NAMES = {version: _short_label(STRATEGY_LABELS.get(preset, preset))
                  for preset, (_, version) in STRATEGY_PRESETS.items()}
STRATEGY_NAMES.update({"proposer_dt35_v3": "Sensex V4", "proposer_dt35_v5": "Sensex V5"})


def strategy_name(version) -> str:
    """Display name of a stored strategy version; the version itself when no preset names it."""
    return STRATEGY_NAMES.get(str(version or ""), str(version or ""))


def _day_target_status(user_id: str, conn_id: str) -> dict | None:
    """The Proposer day target as the runner sees it, for presets with a day-target choice: today's share and rupee
    target (on the latest entry's capital, as the engine measures it), today's realized gross and whether the day has
    banked. None for other strategies."""
    version = svc.get_config(user_id, conn_id, "strategy_version")
    if version not in pe.DAY_TARGET_VERSIONS:
        return None
    params = pe.params_for(version, pe.parse_day_target(svc.get_config(user_id, conn_id, "proposer_day_target_pct")))
    dry = svc.get_mode(user_id, conn_id) == "DRY_RUN"
    today = svc._parse_iso_to_ist_date(datetime.now(timezone.utc).isoformat())
    trades = svc.proposer_day_trades(user_id, conn_id, today, dry)
    st = svc.get_trade_state(user_id, conn_id)
    if (st.get("position") or "").upper() == "OPEN" and bool(int(st.get("virtual") or 0)) == dry:
        capital = float(st.get("entry_price") or 0) * int(st.get("qty") or 0)
    else:
        capital = float(trades[-1].get("entry_price") or 0) * int(trades[-1].get("qty") or 0) if trades else 0.0
    return {"strategy": strategy_name(version), "pct": round(params.daily_target_pct * 100, 4),
            "capital_rs": capital or None, "target_rs": params.daily_target_pct * capital if capital else None,
            "realized_rs": sum(float(t.get("gross_pnl") or 0) for t in trades), "trades": len(trades),
            "banked": any(t.get("reason") == "daily_target" for t in trades),
            "bank_regardless_of_book": params.bank_regardless_of_book, "mode": "DRY" if dry else "LIVE"}


def _named(rows: list, key: str) -> list:
    return [dict(r, strategy_name=strategy_name(r.get(key))) for r in rows]


# Day-target choices for Sensex V4 / V5 (percent; "other" = typed in). Stored per connection in
# proposer_day_target_pct; blank = the preset's 3.5%.
V45_DAY_TARGETS = {"3.5": "3.5% (Sensex preset)", "2.5": "2.5% (as Pramanaa's 2.5% accounts)",
                   "1.5": "1.5% (tested on NIFTY)"}
V45_DEFAULT_DAY_TARGET = "3.5"
# Nifty Scalper V4's choices (default 1.5%); the day banks whatever the book at each of them. Research 1 Jul - 30 Oct,
# 1-min simulator: 1.5% +10.90L, 2% +10.37L, 2.5% +14.82L, 3% +8.65L (alphaIMB v4_tail_risk.py round 4; Vipin, 2026-11-05).
V4_DAY_TARGETS = {"1.5": "1.5% + early exit 35 pts / 10 min (V4 preset; paper book Nifty Scalper V4)", "2": "2%",
                  "2.5": "2.5% + early exit 35 pts / 10 min (paper book Nifty Scalper V4 2.5%)", "3": "3%"}


def _v45_day_target(user_id: str, conn_id: str) -> str:
    """The connection's day target as a percent string ("3.5" when unset or unreadable)."""
    value = pe.parse_day_target(svc.get_config(user_id, conn_id, "proposer_day_target_pct"))
    default = ("1.5" if svc.get_config(user_id, conn_id, "strategy_version") in
               pe.NIFTY_SCALPER_VERSIONS else V45_DEFAULT_DAY_TARGET)
    return f"{value * 100:g}" if value else default


def _v45_floor(version: str | None) -> str:
    return next((k for k, (v, _) in SENSEX_V45_FLOORS.items() if v == version), "premium_20")


def _scalper_label(preset: str, user_id: str, conn_id: str) -> str:
    """A Nifty Scalper preset's label with the day target (and V4's early exit) the runner actually trades with: the
    preset text says 1.5%, but the connection may have chosen another target (Vipin, 2026-11-09)."""
    version = svc.get_config(user_id, conn_id, "strategy_version")
    p = pe.params_for(version, pe.parse_day_target(svc.get_config(user_id, conn_id, "proposer_day_target_pct")))
    rule = f"{p.daily_target_pct * 100:g}% day target"
    if p.early_adverse_pts > 0:
        rule += (f"; early exit {p.early_adverse_pts:g} pts against within "
                 f"{p.early_adverse_secs / 60:g} min")
    return STRATEGY_LABELS[preset].replace("1.5% day target", rule)


def _strategy_label(user_id: str, conn_id: str) -> str:
    preset = _current_strategy_preset(user_id, conn_id)
    if preset in NIFTY_SCALPER_PRESETS:
        return _scalper_label(preset, user_id, conn_id)
    if preset != SENSEX_V45:
        return STRATEGY_LABELS[preset]
    floor = SENSEX_V45_FLOORS[_v45_floor(svc.get_config(user_id, conn_id, "strategy_version"))][1]
    return f"Sensex V4 / V5 - loss floor: {floor}; day target {_v45_day_target(user_id, conn_id)}%"


def _current_strategy_preset(user_id: str, conn_id: str) -> str:
    de = svc.get_config(user_id, conn_id, "decision_engine")
    sv = svc.get_config(user_id, conn_id, "strategy_version")
    if de == "nifty_omega" and sv == "nifty_omega":
        return "nifty_omega"
    if de == "bn_selective" and sv == "bn_selective":
        return "bn_selective"
    if de == "gold_cci" and sv == "gold_cci_v2":
        return "gold_cci_v2"
    if de == "crudem_combo" and crude_contract.selected(sv):
        return sv
    if de == "proposer":
        if sv in {v for v, _ in SENSEX_V45_FLOORS.values()}:
            return SENSEX_V45
        return next((k for k, pair in STRATEGY_PRESETS.items() if pair == (de, sv)), "proposer_dt25")
    if de == "champion_replay" and sv == "v2.11b":
        return "champion_v211b"
    if de == "champion_replay" and sv == "v2.13":
        return "champion_v213"
    if de == "champion_replay" and sv == "v2.12_b10":
        return "champion_v212_b10"
    if de == "champion_replay" and sv == "v2.14":
        return "champion_v214"
    if de == "champion_replay" and sv == "v2.14e":
        return "champion_v214e"
    if de == "champion_replay" and sv == "v2.12_closed_confirmed":
        return "champion_v212_close_confirmed"
    if de == "champion_replay" and sv == "v2.12":
        return "champion_v212"
    if de == "champion_replay":
        return "champion_v211"
    return "legacy_v211"


# ══════════════════════════════════════════════════════════════════════════
# CONFIGURE — lots + decision strategy + daily-loss (this user's conn)
# ══════════════════════════════════════════════════════════════════════════
def _preselected_preset(user_id: str, conn_id: str) -> str:
    """The preset the configure page shows: a new strategy's choice from the status page, else the saved one."""
    chosen = request.args.get("preset")
    if (chosen and svc.get_config(user_id, conn_id, UNCONFIGURED_KEY) == "1"
            and chosen in offered_presets(None)):
        return chosen
    return _current_strategy_preset(user_id, conn_id)


def _render_configure(user_id: str, conn_id: str, *, error: str | None = None):
    return render_template(
        "live_configure.html",
        csrf_token=issue_csrf(),
        lots=svc.get_lots(user_id, conn_id),
        freeze_qty=FREEZE_QTY,
        daily_loss_cap=svc.get_daily_loss_cap(user_id, conn_id),
        lot_sizes=LOT_SIZES,
        mode=svc.get_mode(user_id, conn_id),
        kill_switch=svc.is_kill_switch_on(user_id, conn_id),
        strategy=_preselected_preset(user_id, conn_id),
        strategy_presets=offered_presets(_current_strategy_preset(user_id, conn_id)),
        v45_preset=SENSEX_V45,
        v45_floors={k: label for k, (_, label) in SENSEX_V45_FLOORS.items()},
        v45_floor=_v45_floor(svc.get_config(user_id, conn_id, "strategy_version")),
        v45_day_targets=V45_DAY_TARGETS,
        v4_day_targets=V4_DAY_TARGETS,
        v45_day_target=_v45_day_target(user_id, conn_id),
        v45_day_target_bounds=(pe.DAY_TARGET_MIN_PCT, pe.DAY_TARGET_MAX_PCT),
        proposer_presets=[k for k, pair in STRATEGY_PRESETS.items() if pair[0] == "proposer"],
        proposer_sizing_modes=sizing.MODES,
        proposer_sizing_mode=svc.get_config(user_id, conn_id, "proposer_sizing_mode") or sizing.FIXED,
        error=error,
        slot_name=(_slot_displays(user_id, slots.base_conn(conn_id))[conn_id]
                   if slots.has_named_slots(user_id, conn_id) else None),
        slot_label=_slot_label(user_id, conn_id),
    )


@live_bp.route("/configure", methods=["GET", "POST"])
@csrf_protect
def configure():
    svc.ensure_schema()
    user_id, broker, _account, conn_id = _current_slot()
    if not conn_id:
        return redirect(url_for("live.connect"))

    if request.method == "POST":
        strat = (request.form.get("strategy") or "").strip()
        target = STRATEGY_PRESETS.get(strat)
        if target is not None and strat not in offered_presets(_current_strategy_preset(user_id, conn_id)):
            return _render_configure(user_id, conn_id, error=(
                f"{STRATEGY_LABELS.get(strat, strat)} is archived. Nothing was changed."))
        broker_clear = False
        current_preset = _current_strategy_preset(user_id, conn_id)
        gold_config = (strat == "gold_cci_v2" or crude_contract.selected(strat)
                       or current_preset == "gold_cci_v2" or crude_contract.selected(current_preset))
        several = slots.has_named_slots(user_id, conn_id)
        if several and (strat == "gold_cci_v2" or _current_strategy_preset(user_id, conn_id) == "gold_cci_v2"):
            return _render_configure(user_id, conn_id, error=(
                "Gold runs one strategy per account. Remove the other strategies first."))
        if several and crude_contract.selected(strat) and any(
                sid != conn_id and crude_contract.selected(svc.get_config(user_id, sid, "strategy_version"))
                for sid in slots.list_slots(user_id, conn_id)):
            return _render_configure(user_id, conn_id, error="CRUDEOILM Combo is already a strategy on this account.")
        if several:
            gold_config = False            # the strategy's own idle check below replaces the broker-wide one
        if crude_contract.selected(strat) and broker != "angel":
            return _render_configure(user_id, conn_id, error="CRUDEOILM Combo requires an Angel One connection with MCX enabled.")
        if strat == "gold_cci_v2" and broker not in ("zerodha", "angel"):
            return _render_configure(user_id, conn_id, error="Gold CCI V2 requires an Angel One or Zerodha connection with MCX enabled.")
        if strat == SENSEX_V45:
            floor = (request.form.get("loss_floor") or "").strip()
            if floor not in SENSEX_V45_FLOORS:
                floor = _v45_floor(svc.get_config(user_id, conn_id, "strategy_version"))
            target = ("proposer", SENSEX_V45_FLOORS[floor][0])
        day_target = None
        if strat in (SENSEX_V45, *NIFTY_SCALPER_PRESETS):
            choice = (request.form.get("day_target") or "").strip()
            if choice == "other":
                typed = request.form.get("day_target_custom")
                parsed = pe.parse_day_target(typed)
                if parsed is None:
                    return _render_configure(user_id, conn_id, error=(
                        f"Day target {str(typed or '').strip() or '(blank)'} is not a percent between "
                        f"{pe.DAY_TARGET_MIN_PCT:g} and {pe.DAY_TARGET_MAX_PCT:g}. Nothing was changed."))
                day_target = f"{parsed * 100:g}"
            elif choice in V45_DAY_TARGETS or choice in V4_DAY_TARGETS:
                day_target = choice
            else:
                day_target = ("1.5" if strat in NIFTY_SCALPER_PRESETS and
                              strat != _current_strategy_preset(user_id, conn_id)
                              else _v45_day_target(user_id, conn_id))
        strategy_changed = target is not None and (
            strat != _current_strategy_preset(user_id, conn_id)
            or target[1] != svc.get_config(user_id, conn_id, "strategy_version")
            or (day_target is not None and day_target != _v45_day_target(user_id, conn_id))
        )
        current_sizing = svc.get_config(user_id, conn_id, "proposer_sizing_mode") or sizing.FIXED
        sizing_mode = current_sizing
        is_proposer = target is not None and target[0] == "proposer"
        if is_proposer:
            sizing_mode = request.form.get("proposer_sizing_mode", current_sizing)
            if sizing_mode not in sizing.MODES:
                return _render_configure(user_id, conn_id, error="Select Fixed or Dynamic lot sizing. Nothing was changed.")
        sizing_changed = is_proposer and sizing_mode != current_sizing
        from live.configuration_reconcile import configuration_revision
        before_refresh = None
        if (strategy_changed or sizing_changed) and slots.has_named_slots(user_id, conn_id):
            # Several strategies on the account: the broker book holds the others' positions, so it is never flat
            # for this one. Change a strategy only while it is disarmed, flat and has no working order.
            try:
                with cp.transaction() as c:
                    cp.require_idle(c, user_id, conn_id)
            except cp.ControlError as exc:
                return _render_configure(user_id, conn_id, error=str(exc))
        elif strategy_changed or sizing_changed or gold_config:
            from live.configuration_reconcile import local_exposure_pending, confirm_broker_clear
            with cp.transaction() as c:
                pending_exposure = local_exposure_pending(c, user_id, conn_id)
                before_refresh = configuration_revision(c, user_id, conn_id)
            # A saved broker connection is checked even when the local book says flat.
            # An unconfigured account can still select its initial strategy.
            credentials = svc.load_credentials(user_id, conn_id)
            if pending_exposure or credentials:
                try:
                    adapter = _adapter_for(broker, user_id=user_id, conn_id=conn_id, creds=credentials)
                    connection = svc.get_connection(user_id, conn_id)
                    broker_clear = confirm_broker_clear(adapter, connection.get("account_ref"))
                except Exception:
                    return _render_configure(user_id, conn_id, error=(
                        "Could not refresh the broker position and order book. Reconnect the broker and save again."))
                if not broker_clear:
                    return _render_configure(user_id, conn_id, error=(
                        "The broker currently reports an open position or working order. Configuration was not changed."))
            if gold_config:
                try:
                    with cp.transaction() as c:
                        cp.require_idle(c, user_id, conn_id, broker_clear=broker_clear)
                except cp.ControlError as exc:
                    return _render_configure(user_id, conn_id, error=str(exc))
        # The selected runner publishes its contract after this strategy is saved.
        # The executor checks its version and fresh ownership before placing orders;
        # a previous strategy's heartbeat must not prevent saving the new selection.

        try:
            lots = int(request.form.get("lots", "1"))
        except ValueError:
            lots = 1
        lots = max(1, lots)
        if strat == "nifty_omega":
            lots = 2

        try:
            cap = float(request.form.get("daily_loss_cap", "3000"))
        except ValueError:
            cap = 3000.0
        with cp.transaction() as c:
            if broker_clear and configuration_revision(c, user_id, conn_id) != before_refresh:
                return _render_configure(user_id, conn_id, error=(
                    "Account state changed during the broker refresh. Save again to use its latest state."))
            from live.configuration_reconcile import TransactionConnection
            c = TransactionConnection(c)
            svc.set_config(user_id, conn_id, "lots", lots, c)
            svc.set_config(user_id, conn_id, "daily_loss_cap", abs(cap), c)
            if sizing_changed:
                svc.set_config(user_id, conn_id, "proposer_sizing_mode", sizing_mode, c)
            if broker_clear:
                from live.configuration_reconcile import clear_stale_state
                clear_stale_state(c, user_id, conn_id)
            # Only a known preset changes the strategy; mirrors and settings commit together.
            if target is not None:
                svc.set_config(user_id, conn_id, UNCONFIGURED_KEY, "", c)
            if strategy_changed:
                decision_engine, strat_version = target
                svc.set_config(user_id, conn_id, "decision_engine", decision_engine, c)
                svc.set_config(user_id, conn_id, "strategy_version", strat_version, c)
                if day_target is not None:
                    svc.set_config(user_id, conn_id, "proposer_day_target_pct", day_target, c)
                svc.clear_v212_latches(user_id, conn_id, c)

        return redirect(url_for("live.dashboard"))

    return _render_configure(user_id, conn_id)


# ══════════════════════════════════════════════════════════════════════════
# MODE CONTROLS (config mutations only — runner observes; never places here)
# ══════════════════════════════════════════════════════════════════════════
def _require_conn():
    """Resolve (user_id, strategy slot id) for a mutating control; (user_id, None) if the
    user hasn't selected/connected a broker yet."""
    user_id, broker, _account, conn_id = _current_slot()
    return user_id, conn_id


@live_bp.route("/arm_dry_run", methods=["POST"])
@csrf_protect
def arm_dry_run():
    user_id, conn_id = _require_conn()
    if not conn_id:
        return jsonify({"ok": False, "error": "no_connection"}), 409
    if svc.get_config(user_id, conn_id, UNCONFIGURED_KEY) == "1":
        return jsonify({"ok": False, "error": "Choose and save this strategy on the Configure page first"}), 409
    try:
        mode = ex.arm_dry_run(user_id, conn_id)
        return jsonify({"ok": True, "mode": mode.value})
    except ex.InvalidTransition as e:
        return jsonify({"ok": False, "error": str(e),
                        "mode": svc.get_mode(user_id, conn_id)}), 409


@live_bp.route("/arm", methods=["POST"])
@csrf_protect
def arm():
    """Arm LIVE for THIS user's conn. Evaluate all gates against DB/config (NO
    broker call: the web process holds no broker session). If all DB-checkable
    gates pass, transition DRY_RUN -> LIVE_ARMED. The runner re-checks all gates
    with a live adapter immediately before any real order."""
    user_id, conn_id = _require_conn()
    if not conn_id:
        return jsonify({"ok": False, "error": "no_connection"}), 409
    body, code = _arm_live(user_id, conn_id, refresh=True)
    return jsonify(body), code


def _arm_live(user_id: str, conn_id: str, *, refresh: bool):
    """DRY_RUN -> LIVE_ARMED for one strategy after its readiness and gate checks: (json body, status code).
    `refresh` reads the broker funds first (the group arm reads them once for all strategies)."""
    if svc.get_config(user_id, conn_id, UNCONFIGURED_KEY) == "1":
        return {"ok": False, "error": "Choose and save this strategy on the Configure page first"}, 409
    broker = session.get("live_broker")
    if broker and refresh:
        _refresh_broker_funds(user_id, broker, slots.base_conn(conn_id))
    conn_row = svc.get_connection(user_id, conn_id)

    class _DbAdapter:
        """Lightweight stand-in exposing account_ref/is_connected from the DB
        row so gate evaluation needs no broker SDK in the web process."""
        def account_ref(self):
            return (conn_row.get("account_ref")
                    or conn_row.get("account_label", ""))

        def is_connected(self):
            return conn_row.get("status") == "connected"

    gates = ex.evaluate_all(_DbAdapter(), user_id, conn_id)
    from labs.ui.live_admin_routes import readiness
    ready = readiness(user_id, conn_id)
    if not ready['ready']:
        return {'ok': False, 'failed_gates': [{'name': c['name'], 'detail': c['detail']}
                                              for c in ready['checks'] if not c['passed']]}, 409
    # mode_armed is False until we transition; require the OTHER gates first.
    non_mode = [g for g in gates if g.name != "mode_armed"]
    if not ex.all_passed(non_mode):
        failed = [{"name": g.name, "detail": g.detail}
                  for g in non_mode if not g.passed]
        return {"ok": False, "failed_gates": failed,
                "mode": svc.get_mode(user_id, conn_id),
                "broker": broker,
                "connection_status": (conn_row or {}).get("status"),
                "relogin_url": (
                    url_for("live.zerodha_login")
                    if broker == "zerodha" else None
                )}, 409
    try:
        mode = ex.arm_live(user_id, conn_id)
        return {"ok": True, "mode": mode.value}, 200
    except ex.InvalidTransition as e:
        return {"ok": False, "error": str(e),
                "mode": svc.get_mode(user_id, conn_id)}, 409


@live_bp.route("/disarm", methods=["POST"])
@csrf_protect
def disarm():
    user_id, conn_id = _require_conn()
    if not conn_id:
        return jsonify({"ok": False, "error": "no_connection"}), 409
    mode = ex.disarm(user_id, conn_id)
    return jsonify({"ok": True, "mode": mode.value})


@live_bp.route("/kill", methods=["POST"])
@csrf_protect
def kill():
    user_id, conn_id = _require_conn()
    if not conn_id:
        return jsonify({"ok": False, "error": "no_connection"}), 409
    svc.set_config(user_id, conn_id, "kill_switch", 1)
    svc.set_config(user_id, conn_id, "armed", 0)
    return jsonify({"ok": True, "kill_switch": 1})


@live_bp.route("/resume", methods=["POST"])
@csrf_protect
def resume():
    user_id, conn_id = _require_conn()
    if not conn_id:
        return jsonify({"ok": False, "error": "no_connection"}), 409
    svc.set_config(user_id, conn_id, "kill_switch", 0)
    return jsonify({"ok": True, "kill_switch": 0})


@live_bp.route("/refresh_funds", methods=["POST"])
@csrf_protect
def refresh_funds():
    user_id, broker, conn_id = _current_conn_id()
    if not conn_id or not broker:
        return jsonify({"ok": False, "error": "no_connection"}), 409
    ok = _refresh_broker_funds(user_id, broker, conn_id)
    connection = svc.get_connection(user_id, conn_id) or {}
    return jsonify({
        "ok": ok,
        "broker": connection.get("broker"),
        "account_label": connection.get("account_label"),
        "funds_available": connection.get("funds_available"),
        "funds_updated_at": connection.get("funds_updated_at"),
        "funds_error": connection.get("funds_error"),
        "connection_status": connection.get("status"),
    })


# ══════════════════════════════════════════════════════════════════════════
# STRATEGY SLOTS — several strategies on one broker account (live/strategy_slots.py)
# ══════════════════════════════════════════════════════════════════════════
UNCONFIGURED_KEY = "slot_unconfigured"      # a newly added strategy: no preset saved yet, cannot be armed


def _slot_label(user_id: str, conn_id: str) -> str:
    """The strategy's name on the status page ("Not set up" for a new strategy with no preset saved yet)."""
    if svc.get_config(user_id, conn_id, UNCONFIGURED_KEY) == "1":
        return "Not set up"
    return _short_label(_strategy_label(user_id, conn_id))


def _slot_displays(user_id: str, account: str) -> dict:
    """{slot id: the name shown on the page}: the strategy's own name; a new one is "New strategy (not set up)";
    two strategies with the same name get " (2)", " (3)"."""
    out, seen = {}, {}
    for sid in slots.list_slots(user_id, account):
        label = _slot_label(user_id, sid)
        label = "New strategy (not set up)" if label == "Not set up" else label
        seen[label] = seen.get(label, 0) + 1
        out[sid] = label if seen[label] == 1 else f"{label} ({seen[label]})"
    return out


def _hand_close_status(user_id: str, conn_id: str, state: dict) -> dict:
    out = hand_close.status(user_id, conn_id, state)
    if not out["note"] and svc.get_config_int(user_id, conn_id, "reconcile_blocked") == 1:
        out["note"] = svc.get_config(user_id, conn_id, "reconcile_message") or "Blocked until the broker and the bot agree."
    return out


def _slots_status(user_id: str, account: str, selected: str) -> list:
    out = []
    shown = _slot_displays(user_id, account)
    day = svc.today_ist_iso()
    for sid in slots.list_slots(user_id, account):
        st = svc.get_trade_state(user_id, sid)
        is_open = (st.get("position") or "").upper() == "OPEN"
        pnl = svc.get_day_pnl(user_id, sid, day)
        out.append({
            "id": sid, "name": slots.slot_name(sid) or "main", "display": shown[sid], "selected": sid == selected,
            "strategy": _slot_label(user_id, sid), "mode": svc.get_mode(user_id, sid),
            "kill_switch": svc.get_config_int(user_id, sid, "kill_switch") == 1,
            "priority": slots.priority(user_id, sid), "capital_pct": slots.capital_pct(user_id, sid),
            "lots": svc.get_lots(user_id, sid), "daily_loss_cap": svc.get_daily_loss_cap(user_id, sid),
            "open": is_open, "symbol": st.get("symbol") if is_open else None,
            "qty": int(st.get("qty") or 0) if is_open else 0, "side": st.get("side") if is_open else None,
            "dry": bool(int(st.get("virtual") or 0)) if is_open else None,
            "today_pnl_live": float(pnl.get("realized_pnl") or 0), "today_pnl_dry": float(pnl.get("realized_pnl_dry") or 0),
            "can_exit": is_open and slots.manual_exit_supported(user_id, sid),
            "exit_pending": is_open and slots.manual_exit_requested(user_id, sid, st),
            "hand_close": _hand_close_status(user_id, sid, st),
        })
    return out


def _account_status(user_id: str, account: str) -> dict:
    try:
        cap = float(svc.get_config(user_id, account, slots.ACCOUNT_LOSS_KEY) or 0)
    except (TypeError, ValueError):
        cap = 0.0
    return {"loss_cap": abs(cap) or None, "kill_switch": svc.get_config_int(user_id, account, slots.ACCOUNT_KILL_KEY) == 1,
            "loss_cap_hit": not slots.account_loss_ok(user_id, account),
            "several": slots.has_named_slots(user_id, account)}


def _slot_arg(user_id: str, account: str):
    """The slot a slot route acts on: the posted one if it belongs to this user's account, else the selected one.
    Never trusts an id from another account."""
    sid = (request.form.get("slot") or (request.get_json(silent=True) or {}).get("slot") or "").strip()
    if sid:
        return sid if sid in slots.list_slots(user_id, account) else None
    return _current_slot()[3]


def _slot_error(msg: str, code: int = 409):
    return jsonify({"ok": False, "error": msg}), code


@live_bp.route("/slots/select", methods=["POST"])
@csrf_protect
def slot_select():
    user_id, broker, account, _ = _current_slot()
    if not account:
        return _slot_error("no_connection")
    sid = _slot_arg(user_id, account)
    if not sid:
        return _slot_error("Unknown strategy")
    session["live_slot"] = sid
    return jsonify({"ok": True, "slot": sid})


@live_bp.route("/slots/add", methods=["POST"])
@csrf_protect
def slot_add():
    user_id, broker, account, _ = _current_slot()
    if not account:
        return _slot_error("no_connection")
    if svc.get_config(user_id, account, "decision_engine") == "gold_cci":
        return _slot_error("Gold runs one strategy per account; switch that account to another strategy first")
    body = request.get_json(silent=True) or {}
    preset = (request.form.get("preset") or body.get("preset") or "").strip()
    name = (request.form.get("name") or body.get("name") or "").strip().lower()
    if preset:
        # Added by choosing the strategy: its slot is named after the preset (preset, preset_2, ...).
        if preset not in offered_presets(None):
            return _slot_error("Unknown strategy")
        existing = slots.list_slots(user_id, account)
        base_name = preset.lower()[:28]
        name = next(n for n in [base_name] + [f"{base_name}_{i}" for i in range(2, 100)]
                    if slots.slot_id(account, n) not in existing)
    try:
        if slots.slot_id(account, name) in slots.list_slots(user_id, account):
            return _slot_error("A strategy with that name is already on this account")
        sid = slots.add_slot(user_id, account, name)
    except slots.SlotError as exc:
        return _slot_error(str(exc))
    svc.set_config(user_id, sid, "mode", "DISARMED")
    svc.set_config(user_id, sid, UNCONFIGURED_KEY, "1")
    session["live_slot"] = sid
    return jsonify({"ok": True, "slot": sid,
                    "configure": url_for("live.configure", preset=preset) if preset else url_for("live.configure")})


@live_bp.route("/slots/remove", methods=["POST"])
@csrf_protect
def slot_remove():
    user_id, broker, account, _ = _current_slot()
    sid = _slot_arg(user_id, account) if account else None
    if not sid:
        return _slot_error("Unknown strategy")
    try:
        slots.remove_slot(user_id, sid)
    except slots.SlotError as exc:
        return _slot_error(str(exc))
    if session.get("live_slot") == sid:
        session.pop("live_slot", None)
    return jsonify({"ok": True})


@live_bp.route("/slots/settings", methods=["POST"])
@csrf_protect
def slot_settings():
    """Account settings: each strategy's priority and capital %, and the account loss cap. Body (JSON):
    {"slots": {slot_id: {"priority": int, "capital_pct": number|null}}, "account_loss_cap": number|null}."""
    user_id, broker, account, _ = _current_slot()
    if not account:
        return _slot_error("no_connection")
    body = request.get_json(silent=True) or {}
    ids = slots.list_slots(user_id, account)
    given = body.get("slots") or {}
    if any(k not in ids for k in given):
        return _slot_error("Unknown strategy")
    pcts, prios = {}, {}
    try:
        for sid, row in given.items():
            pct = row.get("capital_pct")
            pcts[sid] = None if pct in (None, "") else float(pct)
            prio = int(row.get("priority") or 0)
            if prio < 1:
                raise ValueError
            prios[sid] = prio
        cap = body.get("account_loss_cap")
        cap = None if cap in (None, "") else abs(float(cap))
    except (TypeError, ValueError):
        return _slot_error("Priority is a whole number from 1; capital % and the loss cap are numbers")
    order = {sid: prios.get(sid, slots.priority(user_id, sid)) for sid in ids}
    if len(set(order.values())) != len(order):
        return _slot_error("Give each strategy a different priority (1 = first)")
    try:
        slots.validate_pcts(user_id, account, {k: (v or 0) for k, v in pcts.items()})
    except slots.SlotError as exc:
        return _slot_error(str(exc))
    for sid in given:
        svc.set_config(user_id, sid, slots.PRIORITY_KEY, prios[sid])
        svc.set_config(user_id, sid, slots.PCT_KEY, "" if pcts[sid] is None else f"{pcts[sid]:g}")
    if "account_loss_cap" in body:
        svc.set_config(user_id, account, slots.ACCOUNT_LOSS_KEY, "" if cap is None else f"{cap:g}")
    return jsonify({"ok": True})


@live_bp.route("/slots/bulk", methods=["POST"])
@csrf_protect
def slot_bulk():
    """Arm (dry run or live) or disarm the ticked strategies together. Body: {"action": "dry"|"live"|"disarm",
    "slots": [slot ids]}. Each strategy goes through the same transitions and checks as its own buttons (live =
    dry run first, then the live readiness checks); one failing does not stop the others. Broker funds are read
    once for the group."""
    user_id, broker, account, _ = _current_slot()
    if not account:
        return _slot_error("no_connection")
    body = request.get_json(silent=True) or {}
    action, ids = body.get("action"), body.get("slots") or []
    known = slots.list_slots(user_id, account)
    if action not in ("dry", "live", "disarm") or not ids or any(sid not in known for sid in ids):
        return _slot_error("Choose dry, live or disarm and at least one strategy of this account")
    if action == "live" and broker:
        _refresh_broker_funds(user_id, broker, account)
    shown = _slot_displays(user_id, account)
    results = []
    for sid in [s for s in known if s in ids]:
        row = {"slot": sid, "strategy": shown[sid]}
        try:
            if action == "disarm":
                row.update(ok=True, mode=ex.disarm(user_id, sid).value)
            elif svc.get_config(user_id, sid, UNCONFIGURED_KEY) == "1":
                row.update(ok=False, error="not set up: choose it on the Configure page first")
            else:
                if svc.get_mode(user_id, sid) == "DISARMED":
                    ex.arm_dry_run(user_id, sid)
                if action == "dry" or svc.get_mode(user_id, sid) == "LIVE_ARMED":
                    row.update(ok=True, mode=svc.get_mode(user_id, sid))
                else:
                    res, _code = _arm_live(user_id, sid, refresh=False)
                    row.update(ok=bool(res.get("ok")), mode=svc.get_mode(user_id, sid))
                    if not res.get("ok"):
                        row["error"] = res.get("error") or "; ".join(
                            f"{g['name']}: {g['detail']}" for g in res.get("failed_gates") or [])
        except ex.InvalidTransition as exc:
            row.update(ok=False, error=str(exc), mode=svc.get_mode(user_id, sid))
        results.append(row)
    return jsonify({"ok": all(r["ok"] for r in results), "results": results})


@live_bp.route("/slots/exit", methods=["POST"])
@csrf_protect
def slot_exit():
    """Close one strategy's open position (its own quantity only) at its runner's next cycle."""
    user_id, broker, account, _ = _current_slot()
    sid = _slot_arg(user_id, account) if account else None
    if not sid:
        return _slot_error("Unknown strategy")
    try:
        symbol = slots.request_manual_exit(user_id, sid)
    except slots.SlotError as exc:
        return _slot_error(str(exc))
    return jsonify({"ok": True, "symbol": symbol})


@live_bp.route("/slots/trade_again", methods=["POST"])
@csrf_protect
def slot_trade_again():
    """Allow new entries again on a day this strategy's position was closed by hand (live/hand_close.py)."""
    user_id, broker, account, _ = _current_slot()
    sid = _slot_arg(user_id, account) if account else None
    if not sid:
        return _slot_error("Unknown strategy")
    hand_close.resume(user_id, sid)
    return jsonify({"ok": True})


@live_bp.route("/slots/exit_price", methods=["POST"])
@csrf_protect
def slot_exit_price():
    """The exit price of a position closed by hand on an earlier day, read by the person from the broker's records."""
    user_id, broker, account, _ = _current_slot()
    sid = _slot_arg(user_id, account) if account else None
    if not sid:
        return _slot_error("Unknown strategy")
    body = request.get_json(silent=True) or {}
    try:
        hand_close.give_price(user_id, sid, str(body.get("id") or ""), body.get("price"), body.get("when"))
    except slots.SlotError as exc:
        return _slot_error(str(exc))
    return jsonify({"ok": True})


@live_bp.route("/slots/exit_all", methods=["POST"])
@csrf_protect
def slot_exit_all():
    """Close every strategy's open position on this account (each its own quantity)."""
    user_id, broker, account, _ = _current_slot()
    if not account:
        return _slot_error("no_connection")
    asked, skipped = [], []
    for sid in slots.list_slots(user_id, account):
        if (svc.get_trade_state(user_id, sid).get("position") or "").upper() != "OPEN":
            continue
        try:
            asked.append(slots.request_manual_exit(user_id, sid))
        except slots.SlotError as exc:
            skipped.append(f"{_slot_displays(user_id, account)[sid]}: {exc}")
    return jsonify({"ok": True, "asked": asked, "skipped": skipped})


@live_bp.route("/slots/account_kill", methods=["POST"])
@csrf_protect
def slot_account_kill():
    user_id, broker, account, _ = _current_slot()
    if not account:
        return _slot_error("no_connection")
    svc.set_config(user_id, account, slots.ACCOUNT_KILL_KEY, 1)
    return jsonify({"ok": True, "account_kill_switch": 1})


@live_bp.route("/slots/account_resume", methods=["POST"])
@csrf_protect
def slot_account_resume():
    user_id, broker, account, _ = _current_slot()
    if not account:
        return _slot_error("no_connection")
    svc.set_config(user_id, account, slots.ACCOUNT_KILL_KEY, 0)
    return jsonify({"ok": True, "account_kill_switch": 0})


@live_bp.route("/slots/check", methods=["POST"])
@csrf_protect
def slot_check():
    """Broker net quantity per contract against the sum the strategies hold (read only)."""
    user_id, broker, account, _ = _current_slot()
    if not account or not broker:
        return _slot_error("no_connection")
    try:
        adapter = _adapter_for(broker, user_id=user_id, conn_id=account, creds=svc.load_credentials(user_id, account))
        adapter.connect()
        mismatches = slots.account_mismatches(adapter, user_id, account)
    except Exception as exc:
        return _slot_error(f"Broker position read failed: {type(exc).__name__}", 502)
    return jsonify({"ok": True, "mismatches": mismatches})


# ══════════════════════════════════════════════════════════════════════════
# STATUS — JSON for live.js polling (scoped to session user; never echoes secrets)
# ══════════════════════════════════════════════════════════════════════════
@live_bp.route("/status")
def status():
    svc.ensure_schema()
    user_id, broker, account, conn_id = _current_slot()
    if not conn_id:
        return jsonify({"mode": "DISARMED", "connected": False})
    reconcile_blocked = svc.get_config_int(user_id, conn_id, "reconcile_blocked") == 1
    date_from, date_to = _status_date_range()
    day = svc.get_day_pnl(user_id, conn_id)
    # Trade history covers the whole account: every strategy slot's trades, each named in the Strategy column.
    trades = svc.trade_history(user_id, account, limit=100,
                               date_from=date_from, date_to=date_to, whole_account=True)
    open_mtm = svc.open_position_mtm(user_id, conn_id)
    connection = svc.get_connection(user_id, conn_id) or {}
    if (
        broker
        and connection.get("status") == "connected"
        and _is_stale_iso(connection.get("funds_updated_at"), max_age_s=60)
    ):
        _refresh_broker_funds(user_id, broker, account)
        connection = svc.get_connection(user_id, conn_id) or {}
    return jsonify({
        "slot": conn_id,
        "slots": _slots_status(user_id, account, conn_id),
        "account": _account_status(user_id, account),
        "mode": svc.get_mode(user_id, conn_id),
        "kill_switch": 1 if svc.is_kill_switch_on(user_id, conn_id) else 0,
        "lots": svc.get_lots(user_id, conn_id),
        "bot_variant": svc.get_config(user_id, conn_id, "bot_variant"),
        "daily_loss_cap": svc.get_daily_loss_cap(user_id, conn_id),
        # Realized buckets are SEPARATE: today_pnl == LIVE money only.
        "today_pnl": float(day.get("realized_pnl") or 0.0),
        "today_pnl_live": float(day.get("realized_pnl") or 0.0),
        "today_pnl_dry": float(day.get("realized_pnl_dry") or 0.0),
        "reconcile_ok": (not reconcile_blocked),
        "reconcile_warning": svc.get_config(user_id, conn_id, "reconcile_message"),
        "broker": connection.get("broker"),
        "account_label": connection.get("account_label"),
        "connection_status": connection.get("status"),
        "funds_available": connection.get("funds_available"),
        "funds_updated_at": connection.get("funds_updated_at"),
        "funds_error": connection.get("funds_error"),
        "last_orders": _named(svc.recent_orders(user_id, account, limit=20, whole_account=True), "strategy_version"),
        "day_target": _day_target_status(user_id, conn_id),
        "trade_date": trades.get("trade_date"),
        "date_from": trades["date_from"],
        "date_to": trades["date_to"],
        "trade_pnl": trades["trade_pnl"],
        "trade_count": trades["trade_count"],
        "live_pnl": trades["live_pnl"],
        "live_count": trades["live_count"],
        "dry_pnl": trades["dry_pnl"],
        "dry_count": trades["dry_count"],
        "trades": _named(trades["trades"], "strategy"),
        "by_strategy": trades["by_strategy"],
        "strategy": _current_strategy_preset(user_id, conn_id),
        "open_mtm": open_mtm,
    })


from labs.ui.live_admin_routes import register_routes
register_routes(live_bp)

from labs.ui.overview_preferences import register_routes as register_overview_preferences
register_overview_preferences(live_bp)
