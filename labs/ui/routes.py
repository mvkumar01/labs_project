"""
Flask Blueprint for all /labs routes.
"""
import json
from datetime import datetime

from flask import Blueprint, render_template, request, redirect, url_for, jsonify, send_file

from config.labs_config import UNDERLYINGS, STRATEGY_TYPES, EXPIRY_MODES, STRIKE_MODES
from labs.services.bot_service import (
    list_bots, get_bot, create_bot, update_bot, update_status, clone_bot, delete_bot,
    save_legs, get_legs, LEG_CODES,
)
from labs.services.metrics_service import (
    get_all_bots_summary, get_trade_log, get_signal_log,
    get_equity_curve, get_performance_stats, get_open_position,
)
from labs.engine.backtest import get_backtest_bots, scan_data_ranges, run_backtest
from labs.services.calibration_service import (
    SYMBOLS as CALIBRATION_SYMBOLS,
    INTERVALS as CALIBRATION_INTERVALS,
    artifact_path,
    calibration_context,
    candidate_action,
    recalculate,
    shadow_test,
)

labs_bp = Blueprint("labs", __name__, url_prefix="/labs")
from labs.services.display_format import planning_capital
labs_bp.add_app_template_filter(planning_capital, "planning_capital")

_FORM_DEFAULTS = dict(
    underlyings=list(UNDERLYINGS.keys()),
    strategy_types=STRATEGY_TYPES,
    expiry_modes=EXPIRY_MODES,
    strike_modes=STRIKE_MODES,
    leg_codes=LEG_CODES,
)


def _live_date_range() -> tuple[str | None, str | None]:
    """Return a validated inclusive date range from the live dashboard query."""
    values = []
    for key in ("date_from", "date_to"):
        raw = (request.args.get(key) or "").strip()
        try:
            values.append(datetime.strptime(raw, "%Y-%m-%d").date().isoformat())
        except ValueError:
            values.append(None)
    date_from, date_to = values
    if date_from and date_to and date_to < date_from:
        date_from, date_to = date_to, date_from
    return date_from, date_to


def _live_date_clause(
    date_from: str | None, date_to: str | None, *, column: str = "trade_date"
) -> tuple[str, list[str]]:
    clauses = []
    params = []
    if date_from:
        clauses.append(f"{column} >= ?")
        params.append(date_from)
    if date_to:
        clauses.append(f"{column} <= ?")
        params.append(date_to)
    return (" AND " + " AND ".join(clauses) if clauses else ""), params


def _attach_daily_trade_sides(conn, rows: list[dict], trades_table: str) -> None:
    """Annotate daily rows with the distinct option sides traded that day."""
    if not rows:
        return
    dates = [row["trade_date"] for row in rows]
    placeholders = ",".join("?" for _ in dates)
    side_rows = conn.execute(
        f"SELECT trade_date, UPPER(side) AS side FROM {trades_table} "
        f"WHERE trade_date IN ({placeholders}) ORDER BY trade_date, seq",
        dates,
    ).fetchall()
    sides_by_date: dict[str, list[str]] = {}
    for trade_date, side in side_rows:
        sides = sides_by_date.setdefault(trade_date, [])
        if side and side not in sides:
            sides.append(side)
    for row in rows:
        row["trade_sides"] = " / ".join(sides_by_date.get(row["trade_date"], []))


# ── Dashboard ────────────────────────────────────────────────────────────────

@labs_bp.route("/")
def dashboard():
    """The old bot dashboard is gone (27 Dec 2026): the labs front page is the Alpha Labs page."""
    return redirect(url_for("labs.live_strategy"))


@labs_bp.route("/backtest")
def backtest_page():
    return render_template(
        "backtest.html",
        bots=get_backtest_bots(),
        underlyings=list(UNDERLYINGS.keys()),
    )


# ── OI Market Read Calibration Center ────────────────────────────────────────

@labs_bp.route("/calibration")
def calibration_page():
    symbol = (request.args.get("symbol") or "NIFTY").upper()
    try:
        interval = int(request.args.get("interval") or 5)
        context = calibration_context(symbol, interval)
    except (ValueError, FileNotFoundError) as exc:
        return str(exc), 400
    return render_template(
        "calibration.html", **context,
        calibration_symbols=CALIBRATION_SYMBOLS,
        calibration_intervals=CALIBRATION_INTERVALS,
        message=request.args.get("message"),
        error=request.args.get("error"),
    )


@labs_bp.route("/calibration/recalculate", methods=["POST"])
def calibration_recalculate():
    symbol = (request.form.get("symbol") or "NIFTY").upper()
    interval = int(request.form.get("interval") or 5)
    thresholds = {
        key.removeprefix("threshold_"): value
        for key, value in request.form.items()
        if key.startswith("threshold_")
    }
    try:
        candidate = recalculate(symbol, interval, thresholds)
        message = f"{candidate['candidate_version']} recalculated: {candidate['recommendation']}"
        return redirect(url_for("labs.calibration_page", symbol=symbol, interval=interval, message=message))
    except Exception as exc:
        return redirect(url_for("labs.calibration_page", symbol=symbol, interval=interval, error=str(exc)))


@labs_bp.route("/calibration/action", methods=["POST"])
def calibration_action():
    symbol = (request.form.get("symbol") or "NIFTY").upper()
    interval = int(request.form.get("interval") or 5)
    action = request.form.get("action") or ""
    try:
        candidate = shadow_test(symbol, interval) if action == "shadow" else candidate_action(symbol, interval, action)
        message = f"{action.replace('_', ' ').title()}: {candidate.get('status', candidate.get('shadow_status'))}"
        return redirect(url_for("labs.calibration_page", symbol=symbol, interval=interval, message=message))
    except Exception as exc:
        return redirect(url_for("labs.calibration_page", symbol=symbol, interval=interval, error=str(exc)))


@labs_bp.route("/calibration/download/<artifact>")
def calibration_download(artifact):
    symbol = (request.args.get("symbol") or "NIFTY").upper()
    interval = int(request.args.get("interval") or 5)
    try:
        path = artifact_path(symbol, interval, artifact)
    except (ValueError, FileNotFoundError) as exc:
        return str(exc), 404
    if not path.is_file():
        return "Artifact not found", 404
    return send_file(path, as_attachment=artifact != "markdown", download_name=path.name)


@labs_bp.route("/api/calibration")
def api_calibration():
    symbol = (request.args.get("symbol") or "NIFTY").upper()
    interval = int(request.args.get("interval") or 5)
    try:
        return jsonify(calibration_context(symbol, interval))
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


# ── Create ───────────────────────────────────────────────────────────────────

@labs_bp.route("/new", methods=["GET", "POST"])
def new_bot():
    if request.method == "POST":
        data  = _form_to_dict(request.form)
        bot   = create_bot(data)
        legs  = _parse_legs(request.form)
        if legs:
            save_legs(bot["bot_id"], legs)
        return redirect(url_for("labs.bot_detail", bot_id=bot["bot_id"]))

    return render_template("bot_form.html", bot=None, legs={},
                           action_url=url_for("labs.new_bot"),
                           title="Create Bot", **_FORM_DEFAULTS)


# ── Detail ───────────────────────────────────────────────────────────────────

@labs_bp.route("/<bot_id>")
def bot_detail(bot_id):
    bot = get_bot(bot_id)
    if bot is None:
        return "Bot not found", 404
    stats = get_performance_stats(bot_id)
    pos   = get_open_position(bot_id)
    legs  = {lg["leg_code"]: lg for lg in get_legs(bot_id)}
    return render_template("bot_detail.html", bot=bot, stats=stats, position=pos, legs=legs)


# ── Edit ─────────────────────────────────────────────────────────────────────

@labs_bp.route("/<bot_id>/edit", methods=["GET", "POST"])
def edit_bot(bot_id):
    # Always re-read bot status from SQLite for edit/save permission checks.
    bot = get_bot(bot_id)
    if bot is None:
        return "Bot not found", 404
    if bot["status"] == "active":
        return "Pause the bot before editing.", 400

    if request.method == "POST":
        data = _form_to_dict(request.form)
        update_bot(bot_id, data)
        legs = _parse_legs(request.form)
        save_legs(bot_id, legs)
        return redirect(url_for("labs.bot_detail", bot_id=bot_id))

    legs = {lg["leg_code"]: lg for lg in get_legs(bot_id)}
    return render_template("bot_form.html", bot=bot, legs=legs,
                           action_url=url_for("labs.edit_bot", bot_id=bot_id),
                           title=f"Edit — {bot['name']}", **_FORM_DEFAULTS)


# ── Clone / status / archive ─────────────────────────────────────────────────

@labs_bp.route("/<bot_id>/clone", methods=["POST"])
def clone(bot_id):
    new_name = request.form.get("new_name") or None
    new_bot  = clone_bot(bot_id, new_name=new_name)
    return redirect(url_for("labs.edit_bot", bot_id=new_bot["bot_id"]))


@labs_bp.route("/<bot_id>/status", methods=["POST"])
def toggle_status(bot_id):
    bot = get_bot(bot_id)
    if bot is None:
        return "Not found", 404
    if bot["status"] == "archived":
        return "Archived bots cannot change status.", 400
    new_status = "active" if bot["status"] == "paused" else "paused"
    update_status(bot_id, new_status)
    return redirect(url_for("labs.bot_detail", bot_id=bot_id))


@labs_bp.route("/<bot_id>/archive", methods=["POST"])
def archive(bot_id):
    update_status(bot_id, "archived")
    return redirect(url_for("labs.dashboard"))


@labs_bp.route("/<bot_id>/delete", methods=["POST"])
def delete(bot_id):
    bot = get_bot(bot_id)
    if bot is None:
        return "Not found", 404
    if bot["status"] == "active":
        return "Pause the bot before deleting.", 400
    delete_bot(bot_id)
    return redirect(url_for("labs.dashboard"))


# ── JSON APIs ────────────────────────────────────────────────────────────────

@labs_bp.route("/api/summary")
def api_summary():
    return jsonify(get_all_bots_summary())

@labs_bp.route("/api/<bot_id>/trades")
def api_trades(bot_id):
    return jsonify(get_trade_log(bot_id, limit=int(request.args.get("limit", 200))))

@labs_bp.route("/api/<bot_id>/signals")
def api_signals(bot_id):
    return jsonify(get_signal_log(bot_id, limit=int(request.args.get("limit", 200))))

@labs_bp.route("/api/<bot_id>/equity")
def api_equity(bot_id):
    return jsonify(get_equity_curve(bot_id))

@labs_bp.route("/api/<bot_id>/stats")
def api_stats(bot_id):
    return jsonify(get_performance_stats(bot_id))

@labs_bp.route("/api/<bot_id>/legs")
def api_legs(bot_id):
    return jsonify(get_legs(bot_id))


@labs_bp.route("/api/backtest/data-ranges")
def api_backtest_data_ranges():
    return jsonify(scan_data_ranges())


@labs_bp.route("/api/backtest/run", methods=["POST"])
def api_backtest_run():
    data = request.get_json(silent=True) or {}
    required = ["bot_id", "underlying", "start_date", "end_date"]
    missing = [key for key in required if not data.get(key)]
    if missing:
        return jsonify({"ok": False, "error": f"Missing fields: {', '.join(missing)}"}), 400
    try:
        result = run_backtest(
            data["bot_id"],
            data["underlying"],
            data["start_date"],
            data["end_date"],
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Backtest failed: {exc}"}), 500
    status = 200 if result.get("ok") else 400
    return jsonify(result), status


# ── Helpers ───────────────────────────────────────────────────────────────────

def _form_to_dict(form) -> dict:
    d = {}
    for key in form.keys():
        if key.startswith("leg_"):
            continue                   # legs handled separately
        vals = form.getlist(key)
        d[key] = vals[0] if len(vals) == 1 else vals
    # Keep old-style rule fields as JSON for backward compat
    d["entry_rules_json"] = json.dumps(form.getlist("entry_rules"))
    d["exit_rules_json"]  = json.dumps(form.getlist("exit_rules"))
    return d


def _parse_legs(form) -> list[dict]:
    """Extract per-leg config from form fields."""
    legs = []
    for code in LEG_CODES:
        if not form.get(f"leg_{code}_enabled"):
            continue
        legs.append({
            "leg_code":                code,
            "entry_logic":             form.get(f"leg_{code}_entry_logic", "AND"),
            "entry_conditions_json":   form.get(f"leg_{code}_entry_conditions", "[]"),
            "entry_gates_json":        form.get(f"leg_{code}_entry_gates", "[]"),
            "exit_conditions_json":    form.get(f"leg_{code}_exit_conditions", "[]"),
            "stoploss_conditions_json": form.get(f"leg_{code}_stoploss_conditions", "[]"),
        })
    return legs


# ── Live (persistent paper strategy tracker) ─────────────────────────────────
# Tabs shown on /labs/live, in display order. "overview" is the card dashboard.
from labs.services.live_archive import ARCHIVE_TABS, archived_card, stopped_on, stopped_tab

LIVE_TABS = {
    "overview": "Overview",
    "archive": "Archive",
    "nifty": "Alpha v2.11",
    "alpha_v211b": "Alpha 2.11 replay (B)",
    "alpha_v212": "Alpha v2.12",
    "alpha_v212b10": "Alpha v2.14 A",
    "alpha_v214": "Alpha v2.14 B",
    "alpha_v214c": "Alpha v2.14 C",
    "alpha_v214d": "Alpha v2.14 D",
    "alpha_v214e": "Alpha v2.14 E",
    "alpha_cpr": "Alpha CPR",
    "theta_straddle": "09:20 Theta Straddle",
    "theta_iron_fly": "09:20 Iron Fly",
    "crude_macd_st": "Crude MACD/ST",
    "btc_rsi_roc": "BTC RSI/ROC short",
    "baskets": "v2.11 Baskets",
    "sensex_alpha": "Sensex_alpha",
    "proposer_px": "Sensex Proposer + Renko",
    "proposer_v3": "Sensex Proposer v3",
    "proposer_v3_dt35": "Sensex V3 3.5%",
    "proposer_v4": "Sensex V4",
    "proposer_v5": "Sensex V5",
    "bn_alpha": "BANKNIFTY Alpha",
    "bn_selective": "Bank Nifty Selective",
    "bn_alpha_guard": "Bank Nifty Alpha Guard",
    "bn_selective_guard": "Bank Nifty Selective Guard",
    "sx_pc400": "SENSEX Alpha PC400",
    "sx_open1400": "SENSEX Alpha OPEN1400",
    "nna_v1": "Nifty New Alpha V1",
    "nifty_omega": "Nifty Omega",
    "nifty_omega_v2": "Nifty Omega V2",
    "omega_chop_half": "Omega 3 · half after chop",
    "omega_fade_streak": "Omega 3 · fade 2-day streak",
    "omega_loss_cut": "Omega 3 · early loss cut",
    "nna_c1": "NNA V1 · win rate",
    "nna_c2": "NNA V1 · balanced",
    "nna_c3": "NNA V1 · points",
    "oi_unwind_nifty": "OI Unwind NIFTY",
    "oi_unwind_sensex": "OI Unwind SENSEX",
    "proposer_v5_dt25": "Sensex V5 2.5%",
    "proposer_v6_dt25": "Sensex 2.5% V6",
    "proposer_v6_dt25_f125": "Sensex 2.5% V6 · floor 125",
    "proposer_v6_dt25_ivh": "Sensex 2.5% V6 · IV half",
    "proposer_nifty_v5": "Nifty Scalper V1",
    "proposer_nifty_v3": "Nifty Scalper V3",
    "proposer_nifty_v3_reverse": "Nifty Scalper V3 Reverse",
    "proposer_nifty_v3_pclock": "Nifty Scalper V3 (Pramanaa timing)",
    "proposer_nifty_v4": "Nifty Scalper V4",
    "proposer_nifty_v4_dt25": "Nifty Scalper V4 2.5%",
    "proposer_nifty_scalper_v5": "Nifty Scalper V5",
    "proposer_nifty_scalper_v5_guard": "Nifty Scalper V5 guard",
    "proposer_nifty_scalper_v5_guard_sd": "Nifty Scalper V5 guard · stand-down",
    "proposer_nifty_v4_fc": "Nifty Scalper V4 1.5% · fixed clock",
    "proposer_nifty_v4_dt25_fc": "Nifty Scalper V4 2.5% · fixed clock",
    "proposer_v3_dt35_clock": "Sensex V3 3.5% · Pramanaa timing",
    "nifty_expiry_sale": "NIFTY Expiry Straddle Sale",
    "expiry_strangle": "Expiry strangle · NIFTY + SENSEX",
    "expiry_strangle_n2": "NIFTY 2-day strangle · 3σ / 3.5σ",
    "pm_low": "Portfolio Low · 2.5σ strangle",
    "pm_low275": "Portfolio Low · 2.75σ strangle",
    "pm_mid": "Portfolio Mid · ATM straddle",
    "pm_high": "Portfolio High · iron condor",
    "nifty_tuesday_put": "NIFTY Tuesday Put",
    "infy_tcs_pair": "INFY / TCS pair",
    "risk_core": "Risk core · trend × vol",
    "crypto_xs": "Crypto taker imbalance",
    "crypto_xs_c": "Crypto taker · crypto only",
    "crypto_xs_trend": "Crypto trend · BTC/ETH",
    "crypto_xs_combo": "Crypto taker + trend",
    "crypto_xs_flowcash": "Crypto flow + cash trend",
    "crudem_combo": "CRUDEOILM Combo (6 rules)",
    "crudem_trailing": "CRUDEOILM Combo · trailing (simulated)",
    "gold_cci": "GOLD CCI short",
    "gold_cci_v2": "Gold CCI V2 · 3%",
    "gold_breakout": "Gold breakout · three simulated versions",
    "crudeoilm_ma20": "CRUDEOILM EMA20",
    "crudeoilm_keltner": "CRUDEOILM Keltner/Star",
}

# These multi-version/portfolio tabs render their own performance tables.
CUSTOM_REPORT_TABS = {"gold_breakout", "pm_low", "pm_low275", "pm_mid", "pm_high"}


@labs_bp.route("/live")
def live_strategy():
    """Daily PAPER performance of Alpha champion books. Read-only,
    no login — populated EOD by pa_paper_tracker.py. Net PnL includes charges."""
    from storage.db import get_conn
    from labs.engine.paper_strategy_tracker import CONTRACT_VARIANTS, PRIMARY_VARIANT
    date_from, date_to = _live_date_range()
    date_clause, date_params = _live_date_clause(date_from, date_to)
    active_live_tab = request.args.get("tab", "overview")
    if active_live_tab not in LIVE_TABS:
        active_live_tab = "overview"
    rows, trades, stats = [], [], {}
    tier_side_pnl = []
    comparison_variant_totals = {}
    comparison_by_date = {}
    sensex_rows, sensex_trades, sensex_stats = [], [], {}
    overlay_rows, overlay_trades, overlay_stats = [], [], {}
    theta_rows, theta_trades, theta_stats = [], [], {}
    crude_rows, crude_trades, crude_stats = [], [], {}
    btc_rows, btc_trades, btc_stats = [], [], {}
    crudem_combo_rows, crudem_combo_trades, crudem_combo_stats = [], [], {}
    crudem_comparison = {}
    crudem_trailing_rows, crudem_trailing_trades, crudem_trailing_stats = [], [], {}
    gold_cci_rows, gold_cci_trades, gold_cci_stats = [], [], {}
    gold_breakout_data = {}
    gold_cci_v2_rows = []
    proposer_px_rows, proposer_px_trades, proposer_px_stats = [], [], {}
    proposer_v3_rows, proposer_v3_trades, proposer_v3_stats = [], [], {}
    proposer_v3_dt35_rows, proposer_v3_dt35_trades, proposer_v3_dt35_stats = [], [], {}
    proposer_v4_rows, proposer_v4_trades, proposer_v4_stats = [], [], {}
    proposer_v5_rows, proposer_v5_trades, proposer_v5_stats = [], [], {}
    bn_alpha_rows, bn_alpha_trades, bn_alpha_stats = [], [], {}
    bn_selective_rows, bn_selective_trades, bn_selective_stats = [], [], {}
    bn_guard_rows, bn_guard_trades, bn_guard_stats = [], [], {}
    sx_rows, sx_trades, sx_stats = [], [], {}
    nna_rows, nna_trades, nna_stats = [], [], {}
    nna_tw_rows, nna_tw_trades, nna_tw_stats = [], [], {}
    oiu_rows, oiu_trades, oiu_stats = [], [], {}
    proposer_v5_dt25_rows, proposer_v5_dt25_trades, proposer_v5_dt25_stats = [], [], {}
    proposer_v6_dt25_rows, proposer_v6_dt25_trades, proposer_v6_dt25_stats = [], [], {}
    proposer_v6_dt25_f125_rows, proposer_v6_dt25_f125_trades, proposer_v6_dt25_f125_stats = [], [], {}
    proposer_v6_dt25_ivh_rows, proposer_v6_dt25_ivh_trades, proposer_v6_dt25_ivh_stats = [], [], {}
    proposer_nifty_v5_rows, proposer_nifty_v5_trades, proposer_nifty_v5_stats = [], [], {}
    proposer_nifty_v3_rows, proposer_nifty_v3_trades, proposer_nifty_v3_stats = [], [], {}
    proposer_nifty_v3_reverse_rows, proposer_nifty_v3_reverse_trades, proposer_nifty_v3_reverse_stats = [], [], {}
    proposer_nifty_v3_pclock_rows, proposer_nifty_v3_pclock_trades, proposer_nifty_v3_pclock_stats = [], [], {}
    proposer_nifty_v4_rows, proposer_nifty_v4_trades, proposer_nifty_v4_stats = [], [], {}
    proposer_nifty_v4_dt25_rows, proposer_nifty_v4_dt25_trades, proposer_nifty_v4_dt25_stats = [], [], {}
    proposer_nifty_scalper_v5_rows, proposer_nifty_scalper_v5_trades, proposer_nifty_scalper_v5_stats = [], [], {}
    proposer_nifty_scalper_v5_guard_rows, proposer_nifty_scalper_v5_guard_trades, proposer_nifty_scalper_v5_guard_stats = [], [], {}
    proposer_nifty_scalper_v5_guard_sd_rows, proposer_nifty_scalper_v5_guard_sd_trades, proposer_nifty_scalper_v5_guard_sd_stats = [], [], {}
    proposer_nifty_v4_fc_rows, proposer_nifty_v4_fc_trades, proposer_nifty_v4_fc_stats = [], [], {}
    proposer_nifty_v4_dt25_fc_rows, proposer_nifty_v4_dt25_fc_trades, proposer_nifty_v4_dt25_fc_stats = [], [], {}
    proposer_v3_dt35_clock_rows, proposer_v3_dt35_clock_trades, proposer_v3_dt35_clock_stats = [], [], {}
    nifty_expiry_sale_rows, nifty_expiry_sale_books, nifty_expiry_sale_stats = [], [], {}
    expiry_strangle_rows, expiry_strangle_all, expiry_strangle_stats = [], [], {}
    expiry_strangle_n2_stats = {}
    portfolio_mgmt_stats = {}
    nifty_tuesday_put_rows, nifty_tuesday_put_summaries, nifty_tuesday_put_stats = [], [], {}
    infy_tcs_rows, infy_tcs_trades, infy_tcs_stats = [], [], {}
    risk_core_months, risk_core_years, risk_core_stats = [], [], {}
    crypto_xs_rows, crypto_xs_book, crypto_xs_stats = [], [], {}
    crypto_xs_c_rows, crypto_xs_c_book, crypto_xs_c_stats = [], [], {}
    ct_rows, ct_stats = [], {}
    flowcash = {}
    iron_fly_rows, iron_fly_trades, iron_fly_stats = [], [], {}
    overlay_version = {
        "alpha_v211b": "2.11 - champion replay (B)",
        "alpha_v212": "v2.12",
        "alpha_v212b10": "v2.14 A",
        "alpha_v214": "v2.14 B",
        "alpha_v214c": "v2.14 C",
        "alpha_v214d": "v2.14 D",
        "alpha_v214e": "v2.14 E",
        "alpha_cpr": "CPR",
    }.get(active_live_tab, "")
    overview_cards = []
    basket_defs, basket_totals, basket_by_date = {}, {}, {}
    basket_pending, basket_error = 0, None
    try:
        conn = get_conn()
        cur = conn.execute(
            "SELECT trade_date, status, tier, gap_dir, n_trades, pnl_pts, gross_rs, "
            "charges_rs, net_rs FROM paper_strategy_daily WHERE 1=1 "
            f"{date_clause} ORDER BY trade_date DESC LIMIT 120",
            date_params,
        )
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        _attach_daily_trade_sides(conn, rows, "paper_strategy_trades")
        pnl_by_key = {}
        if rows:
            displayed_dates = [r["trade_date"] for r in rows]
            placeholders = ",".join("?" for _ in displayed_dates)
            pnl_cur = conn.execute(
                "SELECT d.tier, UPPER(t.side) AS side, COUNT(*) AS n_trades, "
                "SUM(COALESCE(t.gross_rs, 0)) AS gross_rs, "
                "SUM(COALESCE(t.charges_rs, 0)) AS charges_rs, "
                "SUM(COALESCE(t.net_rs, 0)) AS net_rs "
                "FROM paper_strategy_trades t "
                "JOIN paper_strategy_daily d ON d.trade_date = t.trade_date "
                f"WHERE t.trade_date IN ({placeholders}) "
                "GROUP BY d.tier, UPPER(t.side)",
                displayed_dates,
            )
            pnl_cols = [c[0] for c in pnl_cur.description]
            pnl_by_key = {
                (r["tier"], r["side"]): r
                for r in (dict(zip(pnl_cols, values)) for values in pnl_cur.fetchall())
            }
        if pnl_by_key:
            for tier in ("PC50", "PC250", "PC400"):
                for side in ("CALL", "PUT"):
                    tier_side_pnl.append(pnl_by_key.get((tier, side), {
                        "tier": tier,
                        "side": side,
                        "n_trades": 0,
                        "gross_rs": 0,
                        "charges_rs": 0,
                        "net_rs": 0,
                    }))
        if rows:
            net = [float(r["net_rs"] or 0) for r in rows]
            traded = [r for r in rows if r["status"] == "traded"]
            wins = [n for n in net if n > 0]
            stats = {
                "net_total": round(sum(net), 2),
                "charges_total": round(sum(float(r["charges_rs"] or 0) for r in rows), 2),
                "days": len(rows),
                "traded_days": len(traded),
                "win_days": len(wins),
                "win_pct": round(100 * len(wins) / max(len([n for n in net if n != 0]), 1)),
                "best": round(max(net), 2) if net else 0,
                "worst": round(min(net), 2) if net else 0,
                "gross_profit": round(sum(n for n in net if n > 0), 2),
                "gross_loss": round(sum(n for n in net if n < 0), 2),
            }
            # cumulative (oldest -> newest) for the equity curve
            cum = 0.0
            curve = []
            for r in sorted(rows, key=lambda x: x["trade_date"]):
                cum += float(r["net_rs"] or 0)
                curve.append({"date": r["trade_date"], "cum": round(cum, 2)})
            stats["curve"] = curve
        latest = rows[0]["trade_date"] if rows else None
        if latest:
            cur2 = conn.execute(
                "SELECT seq, side, strike, entry_ts, exit_ts, entry_spot, exit_spot, "
                "entry_prem, exit_prem, pnl_pts, gross_rs, charges_rs, net_rs, entry_rule, "
                "exit_reason FROM paper_strategy_trades WHERE trade_date=? ORDER BY seq", (latest,))
            tcols = [c[0] for c in cur2.description]
            trades = [dict(zip(tcols, r)) for r in cur2.fetchall()]
            stats["latest_date"] = latest

        # ── Comparison variants (graceful: missing table = show placeholder) ──
        try:
            date_filter = rows[0]["trade_date"] if rows else "0000-00-00"
            date_cutoff = rows[-1]["trade_date"] if rows else "9999-99-99"
            cmp_cur = conn.execute(
                "SELECT trade_date, variant, expiry_mode, expiry_code, strike_offset, "
                "status, n_trades, gross_rs, charges_rs, net_rs, error "
                "FROM paper_contract_daily "
                "WHERE trade_date >= ? AND trade_date <= ? "
                "ORDER BY trade_date DESC",
                (date_cutoff, date_filter))
            ccols = [c[0] for c in cmp_cur.description]
            cmp_rows = [dict(zip(ccols, r)) for r in cmp_cur.fetchall()]

            # Per-variant running totals
            for vkey in CONTRACT_VARIANTS:
                vrows = [r for r in cmp_rows if r["variant"] == vkey]
                priced = [r for r in vrows if r["status"] in ("priced", "open")]
                unavail = [r for r in vrows if r["status"] == "unavailable"]
                net_vals = [float(r["net_rs"]) for r in priced if r["net_rs"] is not None]
                charges_vals = [float(r["charges_rs"]) for r in priced if r["charges_rs"] is not None]
                latest_code = next(
                    (r["expiry_code"] for r in sorted(vrows, key=lambda x: x["trade_date"], reverse=True)
                     if r.get("expiry_code")), None)
                comparison_variant_totals[vkey] = {
                    "label": CONTRACT_VARIANTS[vkey]["label"],
                    "net_total": round(sum(net_vals), 2),
                    "charges_total": round(sum(charges_vals), 2),
                    "priced_days": len(priced),
                    "unavailable_days": len(unavail),
                    "latest_expiry": latest_code,
                }

            # Pivot by date for the daily comparison table
            for r in cmp_rows:
                d = r["trade_date"]
                if d not in comparison_by_date:
                    comparison_by_date[d] = {}
                comparison_by_date[d][r["variant"]] = (
                    float(r["net_rs"]) if r["net_rs"] is not None else None
                )
        except Exception:
            # Comparison tables don't exist yet (pre-backfill rollout)
            comparison_variant_totals = {}
            comparison_by_date = {}

        # 2.11 (B), v2.12 and CPR are separate ledgers backed by their respective
        # canonical replay engines. Only load the selected tab's tables.
        if active_live_tab in {"alpha_v211b", "alpha_v212", "alpha_v212b10",
                               "alpha_v214", "alpha_v214c", "alpha_v214d", "alpha_v214e", "alpha_cpr"}:
            overlay_prefix = active_live_tab
            try:
                overlay_cur = conn.execute(
                    "SELECT trade_date,status,tier,gap_dir,expiry_code,n_segments,"
                    "priced_segments,unavailable_segments,spot_pnl_pts,gross_rs,"
                    "charges_rs,net_rs,strategy_version,updated_at"
                    + (",avg_lots " if overlay_prefix == "alpha_cpr" else " ")
                    + f"FROM {overlay_prefix}_daily WHERE trade_date >= '2026-06-01' "
                    f"{date_clause} ORDER BY trade_date DESC",
                    date_params,
                )
                overlay_cols = [column[0] for column in overlay_cur.description]
                overlay_rows = [
                    dict(zip(overlay_cols, row)) for row in overlay_cur.fetchall()
                ]
                _attach_daily_trade_sides(
                    conn, overlay_rows, f"{overlay_prefix}_trades"
                )
                if overlay_rows:
                    active_days = [
                        row for row in overlay_rows
                        if int(row["n_segments"] or 0) > 0
                        and row["status"] != "open"
                    ]
                    wins = [
                        row for row in active_days
                        if float(row["net_rs"] or 0) > 0
                    ]
                    total_segments = sum(
                        int(row["n_segments"] or 0) for row in overlay_rows
                    )
                    priced_segments = sum(
                        int(row["priced_segments"] or 0) for row in overlay_rows
                    )
                    overlay_stats = {
                        "days": len(overlay_rows),
                        "active_days": len(active_days),
                        "win_days": len(wins),
                        "win_pct": round(
                            100 * len(wins) / max(len(active_days), 1)
                        ),
                        "segments": total_segments,
                        "priced_segments": priced_segments,
                        "unavailable_segments": sum(
                            int(row["unavailable_segments"] or 0)
                            for row in overlay_rows
                        ),
                        "coverage_pct": round(
                            100 * priced_segments / max(total_segments, 1), 1
                        ),
                        "spot_total": round(
                            sum(
                                float(row["spot_pnl_pts"] or 0)
                                for row in overlay_rows
                            ),
                            2,
                        ),
                        "gross_total": round(
                            sum(
                                float(row["gross_rs"] or 0)
                                for row in overlay_rows
                            ),
                            2,
                        ),
                        "charges_total": round(
                            sum(
                                float(row["charges_rs"] or 0)
                                for row in overlay_rows
                            ),
                            2,
                        ),
                        "net_total": round(
                            sum(
                                float(row["net_rs"] or 0)
                                for row in overlay_rows
                            ),
                            2,
                        ),
                        "first_date": overlay_rows[-1]["trade_date"],
                        "last_date": overlay_rows[0]["trade_date"],
                        "latest": overlay_rows[0],
                    }
                    # Alpha-CPR is the only overlay book with variable size, so
                    # its sizing columns exist on that table alone.
                    cpr_cols = (",lots,cpr_sl,cpr_tp,delta_spot_sl,risk_rs"
                                if overlay_prefix == "alpha_cpr" else "")
                    overlay_trade_cur = conn.execute(
                        "SELECT seq,status,side,strike,expiry_code,tradingsymbol,"
                        "entry_ts,exit_ts,entry_spot,exit_spot,spot_pnl_pts,entry_bid,"
                        "entry_ask,exit_bid,exit_ask,option_pnl_pts,gross_rs,charges_rs,"
                        f"net_rs,quote_status,entry_rule,exit_reason{cpr_cols} "
                        f"FROM {overlay_prefix}_trades WHERE trade_date=? ORDER BY seq",
                        (overlay_rows[0]["trade_date"],),
                    )
                    overlay_trade_cols = [
                        column[0] for column in overlay_trade_cur.description
                    ]
                    overlay_trades = [
                        dict(zip(overlay_trade_cols, row))
                        for row in overlay_trade_cur.fetchall()
                    ]
            except Exception as exc:
                if "no such table" not in str(exc):
                    overlay_stats = {"error": str(exc)}

        if active_live_tab == "theta_straddle":
            try:
                theta_cur = conn.execute(
                    "SELECT trade_date,status,expiry_code,strike,entry_ts,exit_ts,"
                    "entry_spot,lot_size,lots,qty,n_legs,priced_legs,"
                    "capital_required_rs,premium_credit_rs,gross_rs,charges_rs,"
                    "net_rs,return_on_capital_pct,margin_method,strategy_version,"
                    "error,updated_at FROM theta_straddle_daily WHERE 1=1 "
                    f"{date_clause} ORDER BY trade_date DESC LIMIT 120",
                    date_params,
                )
                theta_cols = [column[0] for column in theta_cur.description]
                theta_rows = [
                    dict(zip(theta_cols, row)) for row in theta_cur.fetchall()
                ]
                if theta_rows:
                    closed_rows = [
                        row for row in theta_rows if row["status"] == "closed"
                    ]
                    wins = [
                        row for row in closed_rows
                        if float(row["net_rs"] or 0) > 0
                    ]
                    capitals = [
                        float(row["capital_required_rs"] or 0)
                        for row in theta_rows
                        if row["capital_required_rs"] is not None
                    ]
                    rocs = [
                        float(row["return_on_capital_pct"] or 0)
                        for row in closed_rows
                        if row["return_on_capital_pct"] is not None
                    ]
                    theta_stats = {
                        "days": len(theta_rows),
                        "closed_days": len(closed_rows),
                        "win_days": len(wins),
                        "win_pct": round(
                            100 * len(wins) / max(len(closed_rows), 1), 1
                        ),
                        "gross_total": round(sum(
                            float(row["gross_rs"] or 0) for row in theta_rows
                        ), 2),
                        "charges_total": round(sum(
                            float(row["charges_rs"] or 0) for row in theta_rows
                        ), 2),
                        "net_total": round(sum(
                            float(row["net_rs"] or 0) for row in theta_rows
                        ), 2),
                        "premium_credit_total": round(sum(
                            float(row["premium_credit_rs"] or 0)
                            for row in theta_rows
                        ), 2),
                        "avg_capital": round(
                            sum(capitals) / max(len(capitals), 1), 2
                        ),
                        "max_capital": round(max(capitals), 2) if capitals else 0,
                        "avg_daily_roc": round(
                            sum(rocs) / max(len(rocs), 1), 3
                        ),
                        "first_date": theta_rows[-1]["trade_date"],
                        "last_date": theta_rows[0]["trade_date"],
                        "latest": theta_rows[0],
                    }
                    theta_trade_cur = conn.execute(
                        "SELECT leg,option_type,tradingsymbol,expiry_code,strike,"
                        "entry_ts,exit_ts,entry_sell_bid,exit_buy_ask,qty,"
                        "premium_credit_rs,allocated_capital_rs,gross_rs,"
                        "charges_rs,net_rs,status,exit_reason "
                        "FROM theta_straddle_trades WHERE trade_date=? ORDER BY leg",
                        (theta_rows[0]["trade_date"],),
                    )
                    theta_trade_cols = [
                        column[0] for column in theta_trade_cur.description
                    ]
                    theta_trades = [
                        dict(zip(theta_trade_cols, row))
                        for row in theta_trade_cur.fetchall()
                    ]
            except Exception as exc:
                if "no such table" not in str(exc):
                    theta_stats = {"error": str(exc)}

        if active_live_tab == "theta_iron_fly":
            try:
                iron_fly_cur = conn.execute(
                    "SELECT trade_date,status,expiry_code,atm_strike,"
                    "lower_wing_strike,upper_wing_strike,entry_ts,exit_ts,"
                    "entry_spot,lot_size,lots,qty,n_legs,priced_legs,"
                    "capital_required_rs,net_credit_rs,target_rs,gross_rs,"
                    "charges_rs,net_rs,return_on_capital_pct,exit_reason,"
                    "margin_method,strategy_version,error,updated_at "
                    "FROM theta_iron_fly_daily WHERE 1=1 "
                    f"{date_clause} ORDER BY trade_date DESC LIMIT 120",
                    date_params,
                )
                iron_fly_cols = [column[0] for column in iron_fly_cur.description]
                iron_fly_rows = [
                    dict(zip(iron_fly_cols, row)) for row in iron_fly_cur.fetchall()
                ]
                if iron_fly_rows:
                    closed_rows = [
                        row for row in iron_fly_rows if row["status"] == "closed"
                    ]
                    net_values = [float(row["net_rs"] or 0) for row in closed_rows]
                    wins = [value for value in net_values if value > 0]
                    losses = [value for value in net_values if value < 0]
                    capitals = [
                        float(row["capital_required_rs"])
                        for row in closed_rows
                        if row["capital_required_rs"] is not None
                    ]
                    rocs = [
                        float(row["return_on_capital_pct"])
                        for row in closed_rows
                        if row["return_on_capital_pct"] is not None
                    ]
                    cumulative = peak = max_drawdown = 0.0
                    for row in sorted(closed_rows, key=lambda item: item["trade_date"]):
                        cumulative += float(row["net_rs"] or 0)
                        peak = max(peak, cumulative)
                        max_drawdown = min(max_drawdown, cumulative - peak)
                    gross_profit = sum(wins)
                    gross_loss = -sum(losses)
                    iron_fly_stats = {
                        "days": len(iron_fly_rows),
                        "closed_days": len(closed_rows),
                        "win_days": len(wins),
                        "win_pct": round(
                            100 * len(wins) / max(len(closed_rows), 1), 1
                        ),
                        "gross_total": round(sum(
                            float(row["gross_rs"] or 0) for row in iron_fly_rows
                        ), 2),
                        "charges_total": round(sum(
                            float(row["charges_rs"] or 0) for row in iron_fly_rows
                        ), 2),
                        "net_total": round(sum(net_values), 2),
                        "net_credit_total": round(sum(
                            float(row["net_credit_rs"] or 0) for row in iron_fly_rows
                        ), 2),
                        "avg_capital": round(
                            sum(capitals) / max(len(capitals), 1), 2
                        ),
                        "max_capital": round(max(capitals), 2) if capitals else 0,
                        "avg_daily_roc": round(
                            sum(rocs) / max(len(rocs), 1), 3
                        ),
                        "max_drawdown": round(max_drawdown, 2),
                        "profit_factor": round(
                            gross_profit / gross_loss, 2
                        ) if gross_loss else None,
                        "target_exits": sum(
                            row["exit_reason"] == "PROFIT_TARGET_20PCT"
                            for row in closed_rows
                        ),
                        "first_date": iron_fly_rows[-1]["trade_date"],
                        "last_date": iron_fly_rows[0]["trade_date"],
                        "latest": iron_fly_rows[0],
                    }
                    iron_fly_trade_cur = conn.execute(
                        "SELECT leg,position_side,option_type,tradingsymbol,"
                        "expiry_code,strike,entry_ts,exit_ts,entry_price,"
                        "exit_price,qty,premium_cashflow_rs,allocated_capital_rs,"
                        "gross_rs,charges_rs,net_rs,status,exit_reason "
                        "FROM theta_iron_fly_trades WHERE trade_date=? ORDER BY leg",
                        (iron_fly_rows[0]["trade_date"],),
                    )
                    iron_fly_trade_cols = [
                        column[0] for column in iron_fly_trade_cur.description
                    ]
                    iron_fly_trades = [
                        dict(zip(iron_fly_trade_cols, row))
                        for row in iron_fly_trade_cur.fetchall()
                    ]
            except Exception as exc:
                if "no such table" not in str(exc):
                    iron_fly_stats = {"error": str(exc)}

        if active_live_tab in ("crude_macd_st", "crudeoilm_ma20", "crudeoilm_keltner"):
            try:
                mini = active_live_tab != "crude_macd_st"      # the two archived CRUDEOILM books: slippage, no prev close
                pdc_select = "NULL AS pdc" if mini else "pdc"
                slippage_select = "slippage_rs" if mini else "0 AS slippage_rs"
                cur = conn.execute(
                    f"SELECT trade_date,status,tradingsymbol,expiry,{pdc_select},{slippage_select},valid_bars,n_signals,"
                    "n_trades,open_trades,wins,gross_rs,charges_rs,net_rs,qty,error,updated_at "
                    f"FROM {active_live_tab}_daily WHERE 1=1 "
                    f"{date_clause} ORDER BY trade_date DESC LIMIT 400",
                    date_params,
                )
                cols = [column[0] for column in cur.description]
                crude_rows = [dict(zip(cols, row)) for row in cur.fetchall()]
                trade_cur = conn.execute(
                    "SELECT trade_date,seq,tradingsymbol,signal_ts,entry_ts,exit_ts,entry_price,"
                    "exit_price,stop_price,target_price,stop_dist,r_multiple,points,qty,gross_rs,"
                    f"charges_rs,{slippage_select},net_rs,status,exit_reason,bars_held,notional_rs,margin_rs,margin_source "
                    f"FROM {active_live_tab}_trades "
                    f"WHERE 1=1 {date_clause} ORDER BY trade_date DESC, seq DESC LIMIT 500",
                    date_params,
                )
                trade_cols = [column[0] for column in trade_cur.description]
                crude_trades = [dict(zip(trade_cols, row)) for row in trade_cur.fetchall()]
                if crude_rows:
                    closed = [t for t in crude_trades if t["status"] == "closed"]
                    wins = [t for t in closed if float(t["net_rs"] or 0) > 0]
                    equity, peak, max_dd = 0.0, 0.0, 0.0
                    for t in reversed(closed):
                        equity += float(t["net_rs"] or 0)
                        peak = max(peak, equity)
                        max_dd = max(max_dd, peak - equity)
                    sessions = [r for r in crude_rows if r["status"] != "no_session"]
                    crude_stats = {
                        "sessions": len(sessions),
                        "traded_days": sum(1 for r in crude_rows if r["n_trades"]),
                        "trades": len(closed),
                        "open_trades": sum(1 for t in crude_trades if t["status"] == "open"),
                        "wins": len(wins),
                        "win_pct": round(100 * len(wins) / max(len(closed), 1), 1),
                        "targets": sum(1 for t in closed if t["exit_reason"] == "target"),
                        "stops": sum(1 for t in closed if t["exit_reason"] == "stop"),
                        "gross_total": round(sum(float(t["gross_rs"] or 0) for t in closed), 2),
                        "charges_total": round(sum(float(t["charges_rs"] or 0) for t in closed), 2),
                        "slippage_total": round(sum(float(t["slippage_rs"] or 0) for t in closed), 2),
                        "net_total": round(sum(float(t["net_rs"] or 0) for t in closed), 2),
                        "open_net": round(sum(float(t["net_rs"] or 0) for t in crude_trades
                                              if t["status"] == "open"), 2),
                        "avg_r": round(sum(float(t["r_multiple"] or 0) for t in closed)
                                       / max(len(closed), 1), 3),
                        "max_dd": round(max_dd, 2),
                        "first_date": crude_rows[-1]["trade_date"],
                        "last_date": crude_rows[0]["trade_date"],
                        "latest": crude_rows[0],
                    }
            except Exception as exc:
                if "no such table" not in str(exc):
                    crude_stats = {"error": str(exc)}

        # Crypto trend (BTC/ETH) and taker + trend combined (paper): one template.
        if active_live_tab in ("crypto_xs_trend", "crypto_xs_combo"):
            try:
                from labs.engine.crypto_trend_tracker import tab_data as ct_tab_data
                ct_rows, ct_stats = ct_tab_data(conn, active_live_tab, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    ct_stats = {"error": str(exc)}

        # Crypto taker flow + long-or-cash trend, size ceiling 1.5 (paper): its own ledger and tab.
        if active_live_tab == "crypto_xs_flowcash":
            try:
                from labs.engine.crypto_flowcash_tracker import tab_data as flowcash_tab_data
                flowcash = flowcash_tab_data(conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    flowcash = {"error": str(exc)}

        # Crypto taker imbalance, crypto-only twin (paper): same panels, its own ledger and tab.
        if active_live_tab == "crypto_xs_c":
            try:
                from labs.engine.crypto_xs_tracker import CRYPTO_ONLY, tab_data as crypto_xs_tab_data
                crypto_xs_c_rows, crypto_xs_c_book, crypto_xs_c_stats = crypto_xs_tab_data(
                    conn, date_clause, date_params, book=CRYPTO_ONLY)
            except Exception as exc:
                if "no such table" not in str(exc):
                    crypto_xs_c_stats = {"error": str(exc)}

        # Crypto cross-sectional taker imbalance (paper, Binance archive): its own ledger and tab.
        if active_live_tab == "crypto_xs":
            try:
                from labs.engine.crypto_xs_tracker import tab_data as crypto_xs_tab_data
                crypto_xs_rows, crypto_xs_book, crypto_xs_stats = crypto_xs_tab_data(
                    conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    crypto_xs_stats = {"error": str(exc)}

        # Risk core, trend x vol (paper, daily, five markets): its own ledger and tab.
        if active_live_tab == "risk_core":
            try:
                from labs.engine.risk_core_tracker import tab_data as risk_core_tab_data
                risk_core_months, risk_core_years, risk_core_stats = risk_core_tab_data(conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    risk_core_stats = {"error": str(exc)}

        # Infosys / TCS divergence pair (paper, daily bars): its own ledger and tab.
        if active_live_tab == "infy_tcs_pair":
            try:
                from labs.engine.infy_tcs_pair_tracker import tab_data as infy_tcs_tab_data
                infy_tcs_rows, infy_tcs_trades, infy_tcs_stats = infy_tcs_tab_data(
                    conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    infy_tcs_stats = {"error": str(exc)}

        # NIFTY Tuesday put (paper): its own ledger and tab.
        if active_live_tab == "nifty_tuesday_put":
            try:
                from labs.engine.nifty_tuesday_put_tracker import tab_data as nifty_tuesday_put_tab_data
                nifty_tuesday_put_rows, nifty_tuesday_put_summaries, nifty_tuesday_put_stats = nifty_tuesday_put_tab_data(
                    conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    nifty_tuesday_put_stats = {"error": str(exc)}

        # Far-OTM expiry strangle, NIFTY + SENSEX (paper): its own ledger and tab.
        if active_live_tab == "expiry_strangle":
            try:
                from labs.engine.expiry_strangle_tracker import tab_data as expiry_strangle_tab_data
                expiry_strangle_rows, expiry_strangle_all, expiry_strangle_stats = expiry_strangle_tab_data(
                    conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    expiry_strangle_stats = {"error": str(exc)}

        # NIFTY 2-day far-OTM strangle, 3 and 3.5 sigma (paper): its own ledger and tab.
        if active_live_tab == "expiry_strangle_n2":
            try:
                from labs.engine.expiry_strangle_n2 import tab_stats as expiry_strangle_n2_tab_stats
                expiry_strangle_n2_stats = expiry_strangle_n2_tab_stats(conn, date_clause, date_params)
            except Exception as exc:
                expiry_strangle_n2_stats = {"error": str(exc)}

        # Portfolio Management: Rs 1 Cr NIFTY + SENSEX Low / Mid / High books (paper): one tab per book.
        if active_live_tab in ("pm_low", "pm_low275", "pm_mid", "pm_high"):
            try:
                from labs.engine.portfolio_mgmt import tab_stats as portfolio_mgmt_tab_stats
                portfolio_mgmt_stats = portfolio_mgmt_tab_stats(conn, date_clause, date_params,
                                                                book=active_live_tab[3:])
            except Exception as exc:
                portfolio_mgmt_stats = {"error": str(exc)}

        # NIFTY expiry-day straddle sale (paper): its own ledger and tab.
        if active_live_tab == "nifty_expiry_sale":
            try:
                from labs.engine.nifty_expiry_sale_tracker import tab_data as nifty_expiry_sale_tab_data
                nifty_expiry_sale_rows, nifty_expiry_sale_books, nifty_expiry_sale_stats = nifty_expiry_sale_tab_data(
                    conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    nifty_expiry_sale_stats = {"error": str(exc)}

        # Sensex V3 3.5% on Pramanaa's print timing (paper trial).
        if active_live_tab == "proposer_v3_dt35_clock":
            try:
                from labs.engine.proposer_v3_dt35_clock_book import tab_data as proposer_v3_dt35_clock_tab_data
                proposer_v3_dt35_clock_rows, proposer_v3_dt35_clock_trades, proposer_v3_dt35_clock_stats = (
                    proposer_v3_dt35_clock_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_v3_dt35_clock_stats = {"error": str(exc)}

        # NIFTY on Sensex V5 signals (paper).
        if active_live_tab == "proposer_nifty_v5":
            try:
                from labs.engine.proposer_nifty_v5_book import tab_data as proposer_nifty_v5_tab_data
                proposer_nifty_v5_rows, proposer_nifty_v5_trades, proposer_nifty_v5_stats = (
                    proposer_nifty_v5_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_nifty_v5_stats = {"error": str(exc)}

        # Nifty Scalper V3 (paper).
        if active_live_tab == "proposer_nifty_v3":
            try:
                from labs.engine.proposer_nifty_v3_book import tab_data as proposer_nifty_v3_tab_data
                proposer_nifty_v3_rows, proposer_nifty_v3_trades, proposer_nifty_v3_stats = (
                    proposer_nifty_v3_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_nifty_v3_stats = {"error": str(exc)}

        # Nifty Scalper V3 Reverse (paper).
        if active_live_tab == "proposer_nifty_v3_reverse":
            try:
                from labs.engine.proposer_nifty_v3_reverse_book import tab_data as proposer_nifty_v3_reverse_tab_data
                proposer_nifty_v3_reverse_rows, proposer_nifty_v3_reverse_trades, proposer_nifty_v3_reverse_stats = (
                    proposer_nifty_v3_reverse_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_nifty_v3_reverse_stats = {"error": str(exc)}

        # Nifty Scalper V3 (Pramanaa timing) (paper).
        if active_live_tab == "proposer_nifty_v3_pclock":
            try:
                from labs.engine.proposer_nifty_v3_pclock_book import tab_data as proposer_nifty_v3_pclock_tab_data
                proposer_nifty_v3_pclock_rows, proposer_nifty_v3_pclock_trades, proposer_nifty_v3_pclock_stats = (
                    proposer_nifty_v3_pclock_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_nifty_v3_pclock_stats = {"error": str(exc)}

        # Nifty Scalper V4 (paper).
        if active_live_tab == "proposer_nifty_v4":
            try:
                from labs.engine.proposer_nifty_v4_book import tab_data as proposer_nifty_v4_tab_data
                proposer_nifty_v4_rows, proposer_nifty_v4_trades, proposer_nifty_v4_stats = (
                    proposer_nifty_v4_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_nifty_v4_stats = {"error": str(exc)}

        # Nifty Scalper V4 2.5% (paper).
        if active_live_tab == "proposer_nifty_v4_dt25":
            try:
                from labs.engine.proposer_nifty_v4_dt25_book import tab_data as proposer_nifty_v4_dt25_tab_data
                proposer_nifty_v4_dt25_rows, proposer_nifty_v4_dt25_trades, proposer_nifty_v4_dt25_stats = (
                    proposer_nifty_v4_dt25_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_nifty_v4_dt25_stats = {"error": str(exc)}

        # Nifty Scalper V5 (paper).
        if active_live_tab == "proposer_nifty_scalper_v5":
            try:
                from labs.engine.proposer_nifty_scalper_v5_book import tab_data as proposer_nifty_scalper_v5_tab_data
                proposer_nifty_scalper_v5_rows, proposer_nifty_scalper_v5_trades, proposer_nifty_scalper_v5_stats = (
                    proposer_nifty_scalper_v5_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_nifty_scalper_v5_stats = {"error": str(exc)}

        # Nifty Scalper V5 guard (paper).
        if active_live_tab == "proposer_nifty_scalper_v5_guard":
            try:
                from labs.engine.proposer_nifty_scalper_v5_guard_book import tab_data as proposer_nifty_scalper_v5_guard_tab_data
                (proposer_nifty_scalper_v5_guard_rows, proposer_nifty_scalper_v5_guard_trades,
                 proposer_nifty_scalper_v5_guard_stats) = proposer_nifty_scalper_v5_guard_tab_data(conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_nifty_scalper_v5_guard_stats = {"error": str(exc)}

        # Nifty Scalper V5 guard · stand-down (paper).
        if active_live_tab == "proposer_nifty_scalper_v5_guard_sd":
            try:
                from labs.engine.proposer_nifty_scalper_v5_guard_sd_book import tab_data as proposer_nifty_scalper_v5_guard_sd_tab_data
                (proposer_nifty_scalper_v5_guard_sd_rows, proposer_nifty_scalper_v5_guard_sd_trades,
                 proposer_nifty_scalper_v5_guard_sd_stats) = proposer_nifty_scalper_v5_guard_sd_tab_data(conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_nifty_scalper_v5_guard_sd_stats = {"error": str(exc)}

        # Nifty Scalper V4 1.5% · fixed clock (paper).
        if active_live_tab == "proposer_nifty_v4_fc":
            try:
                from labs.engine.proposer_nifty_v4_fc_book import tab_data as proposer_nifty_v4_fc_tab_data
                proposer_nifty_v4_fc_rows, proposer_nifty_v4_fc_trades, proposer_nifty_v4_fc_stats = (
                    proposer_nifty_v4_fc_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_nifty_v4_fc_stats = {"error": str(exc)}

        # Nifty Scalper V4 2.5% · fixed clock (paper).
        if active_live_tab == "proposer_nifty_v4_dt25_fc":
            try:
                from labs.engine.proposer_nifty_v4_dt25_fc_book import tab_data as proposer_nifty_v4_dt25_fc_tab_data
                proposer_nifty_v4_dt25_fc_rows, proposer_nifty_v4_dt25_fc_trades, proposer_nifty_v4_dt25_fc_stats = (
                    proposer_nifty_v4_dt25_fc_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_nifty_v4_dt25_fc_stats = {"error": str(exc)}

        # Sensex V5 at 2.5% (paper).
        if active_live_tab == "proposer_v5_dt25":
            try:
                from labs.engine.proposer_v5_dt25_book import tab_data as proposer_v5_dt25_tab_data
                proposer_v5_dt25_rows, proposer_v5_dt25_trades, proposer_v5_dt25_stats = (
                    proposer_v5_dt25_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_v5_dt25_stats = {"error": str(exc)}

        # Sensex 2.5% V6 (paper).
        if active_live_tab == "proposer_v6_dt25":
            try:
                from labs.engine.proposer_v6_dt25_book import tab_data as proposer_v6_dt25_tab_data
                proposer_v6_dt25_rows, proposer_v6_dt25_trades, proposer_v6_dt25_stats = (
                    proposer_v6_dt25_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_v6_dt25_stats = {"error": str(exc)}

        # Sensex 2.5% V6 · floor 125 (paper).
        if active_live_tab == "proposer_v6_dt25_f125":
            try:
                from labs.engine.proposer_v6_dt25_f125_book import tab_data as proposer_v6_dt25_f125_tab_data
                proposer_v6_dt25_f125_rows, proposer_v6_dt25_f125_trades, proposer_v6_dt25_f125_stats = (
                    proposer_v6_dt25_f125_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_v6_dt25_f125_stats = {"error": str(exc)}

        # Sensex 2.5% V6 · IV half (paper).
        if active_live_tab == "proposer_v6_dt25_ivh":
            try:
                from labs.engine.proposer_v6_dt25_ivh_book import tab_data as proposer_v6_dt25_ivh_tab_data
                proposer_v6_dt25_ivh_rows, proposer_v6_dt25_ivh_trades, proposer_v6_dt25_ivh_stats = (
                    proposer_v6_dt25_ivh_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_v6_dt25_ivh_stats = {"error": str(exc)}

        # OI Unwind (paper): two books, one template.
        if active_live_tab in ("oi_unwind_nifty", "oi_unwind_sensex"):
            try:
                from labs.engine.oi_unwind_tracker import tab_data as oiu_tab_data
                oiu_rows, oiu_trades, oiu_stats = oiu_tab_data(conn, active_live_tab, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    oiu_stats = {"error": str(exc)}

        # Nifty New Alpha V1 (paper).
        if active_live_tab == "nna_v1":
            try:
                from labs.engine.nna_tracker import tab_data as nna_tab_data
                nna_rows, nna_trades, nna_stats = nna_tab_data(conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    nna_stats = {"error": str(exc)}

        # Nifty New Alpha V1 twins (paper): three books, one template.
        if active_live_tab in ("nifty_omega", "nifty_omega_v2"):
            from labs.engine import nifty_omega_book
            omega_tab = (nifty_omega_book.tab_v2_data if active_live_tab == "nifty_omega_v2"
                         else nifty_omega_book.tab_data)
            nna_tw_rows, nna_tw_trades, nna_tw_stats = omega_tab(conn, date_clause, date_params)

        # Nifty Omega 3 sizing twins (paper): Omega's trades, another size.
        if active_live_tab in ("omega_chop_half", "omega_fade_streak"):
            from labs.engine.omega_sizing_twins import tab_data as omega_twin_tab
            nna_tw_rows, nna_tw_trades, nna_tw_stats = omega_twin_tab(conn, active_live_tab, date_clause, date_params)

        # Omega 3 · early loss cut (paper): Omega 3 plus one exit on the first trade.
        if active_live_tab == "omega_loss_cut":
            from labs.engine.omega_loss_cut import tab_data as omega_loss_cut_tab
            nna_tw_rows, nna_tw_trades, nna_tw_stats = omega_loss_cut_tab(conn, date_clause, date_params)

        if active_live_tab in ("nna_c1", "nna_c2", "nna_c3"):
            try:
                from labs.engine.nna_twins_tracker import tab_data as nna_tw_tab_data
                nna_tw_rows, nna_tw_trades, nna_tw_stats = nna_tw_tab_data(
                    conn, active_live_tab, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    nna_tw_stats = {"error": str(exc)}

        # SENSEX Alpha (paper): two books, one template.
        if active_live_tab in ("sx_pc400", "sx_open1400"):
            try:
                from labs.engine.sx_alpha_tracker import tab_data as sx_tab_data
                sx_rows, sx_trades, sx_stats = sx_tab_data(conn, active_live_tab, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    sx_stats = {"error": str(exc)}

        # Bank Nifty Selective (independent paper ledger).
        if active_live_tab in ("bn_alpha_guard", "bn_selective_guard"):
            try:
                from labs.engine.bn_initial_stop_tracker import tab_data as guard_tab_data
                bn_guard_rows, bn_guard_trades, bn_guard_stats = guard_tab_data(conn, active_live_tab, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    bn_guard_stats = {"error": str(exc)}

        if active_live_tab == "bn_selective":
            try:
                from labs.engine.bn_selective_tracker import tab_data as selective_tab_data
                bn_selective_rows, bn_selective_trades, bn_selective_stats = selective_tab_data(conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    bn_selective_stats = {"error": str(exc)}

        # BANKNIFTY Alpha (paper).
        if active_live_tab == "bn_alpha":
            try:
                from labs.engine.bn_alpha_tracker import tab_data as bn_alpha_tab_data
                bn_alpha_rows, bn_alpha_trades, bn_alpha_stats = bn_alpha_tab_data(
                    conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    bn_alpha_stats = {"error": str(exc)}

        # Sensex V5 (paper).
        if active_live_tab == "proposer_v5":
            try:
                from labs.engine.proposer_v5_book import tab_data as proposer_v5_tab_data
                proposer_v5_rows, proposer_v5_trades, proposer_v5_stats = (
                    proposer_v5_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_v5_stats = {"error": str(exc)}

        # Sensex V4 (paper).
        if active_live_tab == "proposer_v4":
            try:
                from labs.engine.proposer_v4_book import tab_data as proposer_v4_tab_data
                proposer_v4_rows, proposer_v4_trades, proposer_v4_stats = (
                    proposer_v4_tab_data(conn, date_clause, date_params))
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_v4_stats = {"error": str(exc)}

        # Independent SENSEX Proposer v3 3.5% paper bot.
        if active_live_tab == "proposer_v3_dt35":
            try:
                from labs.engine.proposer_v3_dt35_book import tab_data as proposer_v3_dt35_tab_data
                proposer_v3_dt35_rows, proposer_v3_dt35_trades, proposer_v3_dt35_stats = proposer_v3_dt35_tab_data(
                    conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_v3_dt35_stats = {"error": str(exc)}

        # SENSEX Proposer v3 - only with the day (paper): its own ledger and tab.
        if active_live_tab == "proposer_v3":
            try:
                from labs.engine.proposer_v3_book import tab_data as proposer_v3_tab_data
                proposer_v3_rows, proposer_v3_trades, proposer_v3_stats = proposer_v3_tab_data(
                    conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_v3_stats = {"error": str(exc)}

        # SENSEX Proposer + price-action exit (paper): its own ledger and tab.
        if active_live_tab == "proposer_px":
            try:
                from labs.engine.proposer_px_view import tab_data as proposer_px_tab_data
                proposer_px_rows, proposer_px_trades, proposer_px_stats = proposer_px_tab_data(
                    conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    proposer_px_stats = {"error": str(exc)}

        if active_live_tab == "gold_cci_v2":
            try:
                from labs.engine.gold_cci_v2_tracker import tab_data as gold_v2_tab_data
                gold_cci_v2_rows = gold_v2_tab_data(conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    raise

        # MCX GOLD CCI short (paper): its own ledger and tab.
        if active_live_tab == "gold_cci":
            try:
                from labs.engine.gold_cci_tracker import tab_data as gold_cci_tab_data
                gold_cci_rows, gold_cci_trades, gold_cci_stats = gold_cci_tab_data(
                    conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    gold_cci_stats = {"error": str(exc)}

        # CRUDEOILM consistent six-member combination (paper): its own ledger and tab.
        if active_live_tab == "crudem_combo":
            try:
                from labs.engine.crudem_combo_tracker import tab_data as crudem_combo_tab_data
                crudem_combo_rows, crudem_combo_trades, crudem_combo_stats = crudem_combo_tab_data(
                    conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    crudem_combo_stats = {"error": str(exc)}

        if active_live_tab in ("crudem_combo", "crudem_trailing"):
            try:
                from labs.engine.crudem_trailing_tracker import comparison_data, tab_data as trailing_tab_data
                crudem_comparison = comparison_data(conn, date_clause, date_params)
                if active_live_tab == "crudem_trailing":
                    crudem_trailing_rows, crudem_trailing_trades, crudem_trailing_stats = trailing_tab_data(
                        conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    crudem_trailing_stats = {"error": str(exc)}
                    crudem_comparison = {"error": str(exc)}

        # BTCUSDT RSI/ROC short (paper, 24/7): its own ledger and tab.
        if active_live_tab == "btc_rsi_roc":
            try:
                from labs.engine.btc_rsi_roc_tracker import tab_data as btc_tab_data
                btc_rows, btc_trades, btc_stats = btc_tab_data(conn, date_clause, date_params)
            except Exception as exc:
                if "no such table" not in str(exc):
                    btc_stats = {"error": str(exc)}

        # SENSEX-own Alpha is a separate paper book and never changes the
        # NIFTY v2.11 rows above. Missing tables degrade to an empty tab during
        # first deployment; the paper loop creates them on its first valid run.
        try:
            # The "Sensex_alpha" tab shows the inverted-execution book (tab names
            # were interchanged on request); the non-inverted book is retired.
            sx_daily_table = "sensex_alpha_inverted_daily"
            sx_trades_table = "sensex_alpha_inverted_trades"
            sx_cur = conn.execute(
                "SELECT trade_date,status,prev_close,range_lower,range_upper,latest_mark,"
                "latest_spot,latest_alpha,position_side,n_trades,spot_pnl_pts,"
                "option_gross_rs,option_priced_trades,option_unavailable_trades,"
                "expiry_code,baseline_date,liquidity_mode,liquidity_mark,"
                "selected_expiry_type,weekly_expiry_code,monthly_expiry_code,"
                f"weekly_in_band_oi,monthly_in_band_oi FROM {sx_daily_table} "
                f"WHERE 1=1 {date_clause} ORDER BY trade_date DESC LIMIT 120",
                date_params,
            )
            sx_cols = [column[0] for column in sx_cur.description]
            sensex_rows = [dict(zip(sx_cols, row)) for row in sx_cur.fetchall()]
            _attach_daily_trade_sides(conn, sensex_rows, sx_trades_table)
            if sensex_rows:
                latest_sx = sensex_rows[0]
                completed_option_days = [
                    float(row["option_gross_rs"] or 0)
                    for row in sensex_rows
                    if row["status"] != "open"
                    and float(row["option_gross_rs"] or 0) != 0
                ]
                win_days = sum(value > 0 for value in completed_option_days)
                sensex_stats = {
                    "days": len(sensex_rows),
                    "trades": sum(int(row["n_trades"] or 0) for row in sensex_rows),
                    "spot_total": round(
                        sum(float(row["spot_pnl_pts"] or 0) for row in sensex_rows), 2
                    ),
                    "option_total": round(
                        sum(float(row["option_gross_rs"] or 0) for row in sensex_rows), 2
                    ),
                    "priced_trades": sum(
                        int(row["option_priced_trades"] or 0) for row in sensex_rows
                    ),
                    "unavailable_trades": sum(
                        int(row["option_unavailable_trades"] or 0) for row in sensex_rows
                    ),
                    "win_days": win_days,
                    "win_pct": round(
                        100 * win_days / max(len(completed_option_days), 1)
                    ),
                    "latest": latest_sx,
                }
                sx_trade_cur = conn.execute(
                    "SELECT seq,status,side,strike,tradingsymbol,expiry_code,entry_ts,"
                    "exit_ts,entry_alpha,exit_alpha,entry_spot,exit_spot,spot_pnl_pts,"
                    "entry_bid,entry_ask,exit_bid,exit_ask,option_pnl_pts,option_gross_rs,"
                    "quote_status,entry_reason,exit_reason "
                    f"FROM {sx_trades_table} "
                    "WHERE trade_date=? ORDER BY seq",
                    (latest_sx["trade_date"],),
                )
                sx_trade_cols = [column[0] for column in sx_trade_cur.description]
                sensex_trades = [
                    dict(zip(sx_trade_cols, row)) for row in sx_trade_cur.fetchall()
                ]
        except Exception as exc:
            if active_live_tab == "sensex_alpha" and "no such table" not in str(exc):
                sensex_stats = {"error": str(exc)}

        # ── Basket replay (v2.11 signals re-priced as multi-leg structures) ──
        try:
            from labs.engine.basket_replay import BASKETS, pending_dates
            basket_defs = BASKETS
            # pending_dates() first — it CREATEs the basket tables, so the
            # SELECT below cannot die with "no such table" on a fresh deploy
            # (which silently zeroed the pending count and hid the button).
            basket_pending = len(pending_dates(conn))
            bk_cur = conn.execute(
                "SELECT trade_date,side,basket,expiry_code,n_trades,priced,"
                "unavailable,gross_rs,charges_rs,net_rs FROM basket_daily "
                f"WHERE 1=1 {date_clause} ORDER BY trade_date DESC",
                date_params,
            )
            bk_cols = [column[0] for column in bk_cur.description]
            bk_rows = [dict(zip(bk_cols, row)) for row in bk_cur.fetchall()]
            for row in bk_rows:
                bdef = BASKETS.get(row["side"], {}).get(row["basket"])
                if bdef is None:
                    continue  # stale row from a basket no longer defined
                key = f"{row['side']}:{row['basket']}"
                d = row["trade_date"]
                basket_by_date.setdefault(d, {})[key] = (
                    float(row["net_rs"]) if row["priced"] else None
                )
                tot = basket_totals.setdefault(key, {
                    "side": row["side"], "basket": row["basket"],
                    "label": bdef["label"],
                    "net_total": 0.0, "charges_total": 0.0, "trades": 0,
                    "priced": 0, "unavailable": 0, "win_days": 0,
                    "loss_days": 0, "worst_day": 0.0, "best_day": 0.0,
                })
                net = float(row["net_rs"] or 0)
                tot["net_total"] = round(tot["net_total"] + net, 2)
                tot["charges_total"] = round(
                    tot["charges_total"] + float(row["charges_rs"] or 0), 2)
                tot["trades"] += int(row["n_trades"] or 0)
                tot["priced"] += int(row["priced"] or 0)
                tot["unavailable"] += int(row["unavailable"] or 0)
                if row["priced"]:
                    if net > 0:
                        tot["win_days"] += 1
                    elif net < 0:
                        tot["loss_days"] += 1
                    tot["worst_day"] = round(min(tot["worst_day"], net), 2)
                    tot["best_day"] = round(max(tot["best_day"], net), 2)
        except Exception as exc:
            if active_live_tab == "baskets" and "no such table" not in str(exc):
                basket_error = str(exc)

    except Exception as exc:  # never 500 the page if the table is empty/new
        stats = {"error": str(exc)}
    if active_live_tab == "gold_breakout":
        from labs.engine.gold_breakout_paper import tab_data as gold_breakout_tab_data
        gold_breakout_data = gold_breakout_tab_data(date_from, date_to)
    if active_live_tab == "overview":
        from labs.services.book_overview import build_overview
        overview_conn = get_conn()
        try:
            overview_cards = build_overview(overview_conn, skip=archived_card)
            if date_from or date_to:
                from labs.services.strategy_report import filter_overview
                overview_cards = filter_overview(overview_conn, overview_cards, date_from, date_to, LIVE_TABS)
        finally:
            overview_conn.close()
    from labs.services.strategy_report import build_reports
    report_panels, report_error = [], None
    try:
        report_page = max(1, int(request.args.get("report_page", 1)))
    except (ValueError, TypeError):
        report_page = 1
    if active_live_tab not in {"overview", "archive"} | CUSTOM_REPORT_TABS:
        report_conn = get_conn()
        try:
            report_panels = build_reports(report_conn, active_live_tab, date_from, date_to,
                                         title=LIVE_TABS[active_live_tab], page=report_page,
                                         per_page=request.args.get("report_size", 100))
        except Exception as exc:
            report_error = f"Performance data unavailable: {type(exc).__name__}: {exc}"
        finally:
            report_conn.close()
    from labs.services.overview_navigation import GROUPS, build_navigation
    can_manage_spotlight = False
    spotlight_keys = ()
    if active_live_tab == "overview" and request.args.get("asset") not in GROUPS:
        from labs.ui.overview_preferences import spotlight_settings
        spotlight_keys, can_manage_spotlight = spotlight_settings()
    overview_navigation = build_navigation(overview_cards, request.args.get("asset"), spotlight_keys)
    return render_template(
        "live_strategy.html",
        overview_navigation=overview_navigation,
        can_manage_spotlight=can_manage_spotlight,
        report_panels=report_panels,
        report_error=report_error,
        basket_defs=basket_defs,
        basket_totals=basket_totals,
        basket_by_date=basket_by_date,
        basket_pending=basket_pending,
        basket_error=basket_error,
        rows=rows, trades=trades, stats=stats,
        tier_side_pnl=tier_side_pnl,
        contract_variants=CONTRACT_VARIANTS,
        comparison_variant_totals=comparison_variant_totals,
        comparison_by_date=comparison_by_date,
        active_live_tab=active_live_tab,
        live_tabs=LIVE_TABS,
        archive_tabs=ARCHIVE_TABS,
        stopped_tab=stopped_tab,
        stopped_on=stopped_on,
        overview_cards=overview_cards,
        sensex_rows=sensex_rows,
        sensex_trades=sensex_trades,
        sensex_stats=sensex_stats,
        overlay_rows=overlay_rows,
        overlay_trades=overlay_trades,
        overlay_stats=overlay_stats,
        overlay_version=overlay_version,
        theta_rows=theta_rows,
        theta_trades=theta_trades,
        theta_stats=theta_stats,
        crude_rows=crude_rows,
        crude_trades=crude_trades,
        crude_stats=crude_stats,
        crude_is_mini=active_live_tab in ("crudeoilm_ma20", "crudeoilm_keltner"),
        btc_rows=btc_rows,
        btc_trades=btc_trades,
        btc_stats=btc_stats,
        crudem_combo_rows=crudem_combo_rows,
        crudem_combo_trades=crudem_combo_trades,
        crudem_combo_stats=crudem_combo_stats,
        crudem_comparison=crudem_comparison,
        crudem_trailing_rows=crudem_trailing_rows,
        crudem_trailing_trades=crudem_trailing_trades,
        crudem_trailing_stats=crudem_trailing_stats,
        gold_cci_rows=gold_cci_rows,
        gold_cci_trades=gold_cci_trades,
        gold_cci_stats=gold_cci_stats,
        gold_breakout_data=gold_breakout_data,
        gold_cci_v2_rows=gold_cci_v2_rows,
        proposer_px_rows=proposer_px_rows,
        proposer_px_trades=proposer_px_trades,
        proposer_px_stats=proposer_px_stats,
        proposer_v3_rows=proposer_v3_rows,
        proposer_v3_trades=proposer_v3_trades,
        proposer_v3_stats=proposer_v3_stats,
        proposer_v3_dt35_rows=proposer_v3_dt35_rows,
        proposer_v3_dt35_trades=proposer_v3_dt35_trades,
        proposer_v3_dt35_stats=proposer_v3_dt35_stats,
        proposer_v4_rows=proposer_v4_rows,
        proposer_v4_trades=proposer_v4_trades,
        proposer_v4_stats=proposer_v4_stats,
        proposer_v5_rows=proposer_v5_rows,
        proposer_v5_trades=proposer_v5_trades,
        proposer_v5_stats=proposer_v5_stats,
        bn_alpha_rows=bn_alpha_rows,
        bn_alpha_trades=bn_alpha_trades,
        bn_alpha_stats=bn_alpha_stats,
        bn_selective_rows=bn_selective_rows,
        bn_selective_trades=bn_selective_trades,
        bn_selective_stats=bn_selective_stats,
        bn_guard_rows=bn_guard_rows,
        bn_guard_trades=bn_guard_trades,
        bn_guard_stats=bn_guard_stats,
        sx_rows=sx_rows,
        sx_trades=sx_trades,
        sx_stats=sx_stats,
        nna_rows=nna_rows,
        nna_trades=nna_trades,
        nna_stats=nna_stats,
        nna_tw_rows=nna_tw_rows,
        nna_tw_trades=nna_tw_trades,
        nna_tw_stats=nna_tw_stats,
        oiu_rows=oiu_rows,
        oiu_trades=oiu_trades,
        oiu_stats=oiu_stats,
        proposer_v5_dt25_rows=proposer_v5_dt25_rows,
        proposer_v5_dt25_trades=proposer_v5_dt25_trades,
        proposer_v5_dt25_stats=proposer_v5_dt25_stats,
        proposer_v6_dt25_rows=proposer_v6_dt25_rows,
        proposer_v6_dt25_trades=proposer_v6_dt25_trades,
        proposer_v6_dt25_stats=proposer_v6_dt25_stats,
        proposer_v6_dt25_f125_rows=proposer_v6_dt25_f125_rows,
        proposer_v6_dt25_f125_trades=proposer_v6_dt25_f125_trades,
        proposer_v6_dt25_f125_stats=proposer_v6_dt25_f125_stats,
        proposer_v6_dt25_ivh_rows=proposer_v6_dt25_ivh_rows,
        proposer_v6_dt25_ivh_trades=proposer_v6_dt25_ivh_trades,
        proposer_v6_dt25_ivh_stats=proposer_v6_dt25_ivh_stats,
        proposer_nifty_v5_rows=proposer_nifty_v5_rows,
        proposer_nifty_v5_trades=proposer_nifty_v5_trades,
        proposer_nifty_v5_stats=proposer_nifty_v5_stats,
        proposer_nifty_v3_rows=proposer_nifty_v3_rows,
        proposer_nifty_v3_trades=proposer_nifty_v3_trades,
        proposer_nifty_v3_stats=proposer_nifty_v3_stats,
        proposer_nifty_v3_reverse_rows=proposer_nifty_v3_reverse_rows,
        proposer_nifty_v3_reverse_trades=proposer_nifty_v3_reverse_trades,
        proposer_nifty_v3_reverse_stats=proposer_nifty_v3_reverse_stats,
        proposer_nifty_v3_pclock_rows=proposer_nifty_v3_pclock_rows,
        proposer_nifty_v3_pclock_trades=proposer_nifty_v3_pclock_trades,
        proposer_nifty_v3_pclock_stats=proposer_nifty_v3_pclock_stats,
        proposer_nifty_v4_rows=proposer_nifty_v4_rows,
        proposer_nifty_v4_trades=proposer_nifty_v4_trades,
        proposer_nifty_v4_stats=proposer_nifty_v4_stats,
        proposer_nifty_v4_dt25_rows=proposer_nifty_v4_dt25_rows,
        proposer_nifty_v4_dt25_trades=proposer_nifty_v4_dt25_trades,
        proposer_nifty_v4_dt25_stats=proposer_nifty_v4_dt25_stats,
        proposer_nifty_scalper_v5_rows=proposer_nifty_scalper_v5_rows,
        proposer_nifty_scalper_v5_trades=proposer_nifty_scalper_v5_trades,
        proposer_nifty_scalper_v5_stats=proposer_nifty_scalper_v5_stats,
        proposer_nifty_scalper_v5_guard_rows=proposer_nifty_scalper_v5_guard_rows,
        proposer_nifty_scalper_v5_guard_trades=proposer_nifty_scalper_v5_guard_trades,
        proposer_nifty_scalper_v5_guard_stats=proposer_nifty_scalper_v5_guard_stats,
        proposer_nifty_scalper_v5_guard_sd_rows=proposer_nifty_scalper_v5_guard_sd_rows,
        proposer_nifty_scalper_v5_guard_sd_trades=proposer_nifty_scalper_v5_guard_sd_trades,
        proposer_nifty_scalper_v5_guard_sd_stats=proposer_nifty_scalper_v5_guard_sd_stats,
        proposer_nifty_v4_fc_rows=proposer_nifty_v4_fc_rows,
        proposer_nifty_v4_fc_trades=proposer_nifty_v4_fc_trades,
        proposer_nifty_v4_fc_stats=proposer_nifty_v4_fc_stats,
        proposer_nifty_v4_dt25_fc_rows=proposer_nifty_v4_dt25_fc_rows,
        proposer_nifty_v4_dt25_fc_trades=proposer_nifty_v4_dt25_fc_trades,
        proposer_nifty_v4_dt25_fc_stats=proposer_nifty_v4_dt25_fc_stats,
        proposer_v3_dt35_clock_rows=proposer_v3_dt35_clock_rows,
        proposer_v3_dt35_clock_trades=proposer_v3_dt35_clock_trades,
        proposer_v3_dt35_clock_stats=proposer_v3_dt35_clock_stats,
        nifty_expiry_sale_rows=nifty_expiry_sale_rows,
        nifty_expiry_sale_books=nifty_expiry_sale_books,
        nifty_expiry_sale_stats=nifty_expiry_sale_stats,
        expiry_strangle_rows=expiry_strangle_rows,
        expiry_strangle_all=expiry_strangle_all,
        expiry_strangle_stats=expiry_strangle_stats,
        expiry_strangle_n2_stats=expiry_strangle_n2_stats,
        portfolio_mgmt_stats=portfolio_mgmt_stats,
        nifty_tuesday_put_rows=nifty_tuesday_put_rows,
        nifty_tuesday_put_summaries=nifty_tuesday_put_summaries,
        nifty_tuesday_put_stats=nifty_tuesday_put_stats,
        infy_tcs_rows=infy_tcs_rows,
        infy_tcs_trades=infy_tcs_trades,
        infy_tcs_stats=infy_tcs_stats,
        risk_core_months=risk_core_months,
        risk_core_years=risk_core_years,
        risk_core_stats=risk_core_stats,
        crypto_xs_rows=crypto_xs_rows,
        crypto_xs_book=crypto_xs_book,
        crypto_xs_stats=crypto_xs_stats,
        crypto_xs_c_rows=crypto_xs_c_rows,
        crypto_xs_c_book=crypto_xs_c_book,
        crypto_xs_c_stats=crypto_xs_c_stats,
        ct_rows=ct_rows,
        ct_stats=ct_stats,
        flowcash=flowcash,
        iron_fly_rows=iron_fly_rows,
        iron_fly_trades=iron_fly_trades,
        iron_fly_stats=iron_fly_stats,
        date_from=date_from,
        date_to=date_to,
    )


@labs_bp.route("/api/risk_core/refresh", methods=["POST"])
def risk_core_refresh():
    """Fetch the latest daily inputs and rebuild the paper-only Risk core (trend x vol) book."""
    from labs.engine.risk_core_tracker import run_day
    try:
        return jsonify(run_day(force=True))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/infy_tcs_pair/refresh", methods=["POST"])
def infy_tcs_pair_refresh():
    """Fetch the latest daily candles and rebuild the paper-only Infosys / TCS pair book."""
    from labs.engine.infy_tcs_pair_tracker import run_day
    try:
        return jsonify(run_day(force=True))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/<any(oi_unwind_nifty, oi_unwind_sensex):key>/backfill", methods=["POST"])
def oi_unwind_backfill(key):
    """Replay bounded batches of sessions for one paper-only OI Unwind book."""
    from labs.engine.oi_unwind_tracker import BOOKS, PAPER_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 3)), 1), 20)
    except (TypeError, ValueError):
        limit = 3
    try:
        return jsonify(run_backfill(
            request.args.get("start", PAPER_START),
            request.args.get("end"),
            books=[BOOKS[key]],
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/nifty_tuesday_put/backfill", methods=["POST"])
def nifty_tuesday_put_backfill():
    """Replay bounded batches of Tuesdays for the paper-only NIFTY Tuesday put."""
    from labs.engine.nifty_tuesday_put_tracker import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 10)), 1), 40)
    except (TypeError, ValueError):
        limit = 10
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/expiry_strangle/backfill", methods=["POST"])
def expiry_strangle_backfill():
    """Replay bounded batches of expiries for the paper-only far-OTM expiry strangle."""
    from labs.engine.expiry_strangle_tracker import run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 6)), 1), 20)
    except (TypeError, ValueError):
        limit = 6
    try:
        return jsonify(run_backfill(limit=limit, rebuild=request.args.get("rebuild", "0") == "1"))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/nifty_expiry_sale/backfill", methods=["POST"])
def nifty_expiry_sale_backfill():
    """Examine bounded batches of sessions for the paper-only NIFTY expiry-day straddle sale."""
    from labs.engine.nifty_expiry_sale_tracker import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 10)), 1), 40)
    except (TypeError, ValueError):
        limit = 10
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_v3_dt35_clock/backfill", methods=["POST"])
def proposer_v3_dt35_clock_backfill():
    """Backfill bounded batches of the Sensex V3 3.5% paper book on Pramanaa's print timing."""
    from labs.engine.proposer_v3_dt35_clock_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_nifty_v5/backfill", methods=["POST"])
def proposer_nifty_v5_backfill():
    """Backfill bounded batches of the NIFTY on Sensex V5 signals paper book."""
    from labs.engine.proposer_nifty_v5_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_nifty_v3/backfill", methods=["POST"])
def proposer_nifty_v3_backfill():
    """Backfill bounded batches of the Nifty Scalper V3 paper book."""
    from labs.engine.proposer_nifty_v3_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_nifty_v3_reverse/backfill", methods=["POST"])
def proposer_nifty_v3_reverse_backfill():
    """Backfill bounded batches of the Nifty Scalper V3 Reverse paper book."""
    from labs.engine.proposer_nifty_v3_reverse_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_nifty_v3_pclock/backfill", methods=["POST"])
def proposer_nifty_v3_pclock_backfill():
    """Backfill bounded batches of the Nifty Scalper V3 (Pramanaa timing) paper book."""
    from labs.engine.proposer_nifty_v3_pclock_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_nifty_v4/backfill", methods=["POST"])
def proposer_nifty_v4_backfill():
    """Backfill bounded batches of the Nifty Scalper V4 paper book."""
    from labs.engine.proposer_nifty_v4_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_nifty_v4_dt25/backfill", methods=["POST"])
def proposer_nifty_v4_dt25_backfill():
    """Backfill bounded batches of the Nifty Scalper V4 2.5% paper book."""
    from labs.engine.proposer_nifty_v4_dt25_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_nifty_scalper_v5/backfill", methods=["POST"])
def proposer_nifty_scalper_v5_backfill():
    """Backfill bounded batches of the Nifty Scalper V5 paper book."""
    from labs.engine.proposer_nifty_scalper_v5_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_nifty_scalper_v5_guard/backfill", methods=["POST"])
def proposer_nifty_scalper_v5_guard_backfill():
    """Backfill bounded batches of the Nifty Scalper V5 guard paper book."""
    from labs.engine.proposer_nifty_scalper_v5_guard_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_nifty_scalper_v5_guard_sd/backfill", methods=["POST"])
def proposer_nifty_scalper_v5_guard_sd_backfill():
    """Backfill bounded batches of the Nifty Scalper V5 guard stand-down paper book."""
    from labs.engine.proposer_nifty_scalper_v5_guard_sd_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_nifty_v4_fc/backfill", methods=["POST"])
def proposer_nifty_v4_fc_backfill():
    """Backfill bounded batches of the Nifty Scalper V4 1.5% · fixed clock paper book."""
    from labs.engine.proposer_nifty_v4_fc_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_nifty_v4_dt25_fc/backfill", methods=["POST"])
def proposer_nifty_v4_dt25_fc_backfill():
    """Backfill bounded batches of the Nifty Scalper V4 2.5% · fixed clock paper book."""
    from labs.engine.proposer_nifty_v4_dt25_fc_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_v5_dt25/backfill", methods=["POST"])
def proposer_v5_dt25_backfill():
    """Backfill bounded batches of the Sensex V5 at 2.5% paper book."""
    from labs.engine.proposer_v5_dt25_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_v6_dt25/backfill", methods=["POST"])
def proposer_v6_dt25_backfill():
    """Backfill bounded batches of the Sensex 2.5% V6 paper book."""
    from labs.engine.proposer_v6_dt25_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_v6_dt25_f125/backfill", methods=["POST"])
def proposer_v6_dt25_f125_backfill():
    """Backfill bounded batches of the Sensex 2.5% V6 · floor 125 paper book."""
    from labs.engine.proposer_v6_dt25_f125_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_v6_dt25_ivh/backfill", methods=["POST"])
def proposer_v6_dt25_ivh_backfill():
    """Backfill bounded batches of the Sensex 2.5% V6 · IV half paper book."""
    from labs.engine.proposer_v6_dt25_ivh_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_v5/backfill", methods=["POST"])
def proposer_v5_backfill():
    """Backfill bounded batches of the Sensex V5 paper book."""
    from labs.engine.proposer_v5_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_v4/backfill", methods=["POST"])
def proposer_v4_backfill():
    """Backfill bounded batches of the Sensex V4 paper book."""
    from labs.engine.proposer_v4_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_v3_dt35/backfill", methods=["POST"])
def proposer_v3_dt35_backfill():
    """Backfill bounded batches of only the independent Sensex V3 3.5% paper bot."""
    from labs.engine.proposer_v3_dt35_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_v3/backfill", methods=["POST"])
def proposer_v3_backfill():
    """Backfill bounded batches of the paper-only SENSEX Proposer v3 (only with the day) book."""
    from labs.engine.proposer_v3_book import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/proposer_px/backfill", methods=["POST"])
def proposer_px_backfill():
    """Backfill bounded batches of the paper-only SENSEX Proposer + price-action exit book."""
    from labs.engine.proposer_px_backfill import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/gold_cci/backfill", methods=["POST"])
def gold_cci_backfill():
    """Replay sessions of the paper-only MCX GOLD CCI short book that have no final row."""
    from labs.engine.gold_cci_tracker import PAPER_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 10)), 1), 30)
    except (TypeError, ValueError):
        limit = 10
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", PAPER_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/crudem_trailing/backfill", methods=["POST"])
def crudem_trailing_backfill():
    from labs.engine.crudem_trailing_tracker import PAPER_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 30)
        return jsonify(run_backfill(start_date=request.args.get("start", PAPER_START),
                                    end_date=request.args.get("end"), limit=limit))
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/crudem_combo/backfill", methods=["POST"])
def crudem_combo_backfill():
    """Replay sessions of the paper-only CRUDEOILM consistent combination that have no final row."""
    from labs.engine.crudem_combo_tracker import PAPER_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 10)), 1), 30)
    except (TypeError, ValueError):
        limit = 10
    try:
        return jsonify(run_backfill(
            start_date=request.args.get("start", PAPER_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        ))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/theta_straddle/backfill", methods=["POST"])
def theta_straddle_backfill():
    """Backfill bounded batches of paper-only ATM short-straddle sessions."""
    from labs.engine.theta_straddle_backfill import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        result = run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        )
        return jsonify(result)
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/theta_iron_fly/backfill", methods=["POST"])
def theta_iron_fly_backfill():
    """Backfill bounded batches of paper-only defined-risk iron-fly sessions."""
    from labs.engine.theta_iron_fly_backfill import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except (TypeError, ValueError):
        limit = 5
    try:
        result = run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
            rebuild=request.args.get("rebuild", "0") == "1",
        )
        return jsonify(result)
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/crude_macd_st/backfill", methods=["POST"])
def crude_macd_st_backfill():
    """Backfill bounded batches of the paper-only CRUDEOIL MACD/Supertrend book."""
    from labs.engine.crude_macd_st_backfill import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 20)), 1), 60)
    except (TypeError, ValueError):
        limit = 20
    try:
        result = run_backfill(
            start_date=request.args.get("start", DEFAULT_START),
            end_date=request.args.get("end"),
            limit=limit,
        )
        return jsonify(result)
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/btc_rsi_roc/backfill", methods=["POST"])
def btc_rsi_roc_backfill():
    """Backfill bounded batches of the paper-only BTCUSDT RSI/ROC book."""
    from labs.engine.btc_rsi_roc_backfill import DEFAULT_START, run_backfill
    try:
        limit = min(max(int(request.args.get("limit", 20)), 1), 60)
    except (TypeError, ValueError):
        limit = 20
    try:
        return jsonify(run_backfill(start_date=request.args.get("start", DEFAULT_START),
                                    end_date=request.args.get("end"), limit=limit))
    except Exception as exc:
        return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500


@labs_bp.route("/api/baskets/refresh", methods=["POST"])
def baskets_refresh():
    """Replay up to `limit` pending v2.11 days into the basket tables. Bounded
    per call so a PA web request never runs long; the tab's Refresh button
    keeps calling while `remaining` > 0. Paper data only — no orders."""
    from labs.engine.basket_replay import run_backfill
    try:
        limit = min(int(request.args.get("limit", 5)), 10)
    except (TypeError, ValueError):
        limit = 5
    try:
        result = run_backfill(limit=limit)
        return jsonify({
            "ok": True,
            "done": len(result["done"]),
            "remaining": result["remaining"],
            "errors": result["errors"],
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@labs_bp.route("/api/alpha_cpr/backfill", methods=["POST"])
def alpha_cpr_backfill():
    """Replay up to `limit` pending Alpha-CPR days (default from 2026-06-01)
    into alpha_cpr_daily/_trades, reusing the same per-day champion ranges as
    v2.12/v2.13 — only the exits differ. Bounded per call so a PA web request
    never runs long; keep calling while `remaining` > 0. Pass `start` to build
    the earlier research parity window. Paper data only — no orders."""
    from labs.engine.alpha_cpr_backfill import DEFAULT_START, run_backfill
    try:
        limit = min(int(request.args.get("limit", 5)), 10)
    except (TypeError, ValueError):
        limit = 5
    start = request.args.get("start") or DEFAULT_START
    end = request.args.get("end") or None
    try:
        result = run_backfill(
            start_date=start,
            end_date=end,
            limit=limit,
            rebuild=request.args.get("rebuild") == "1",
        )
        return jsonify({
            "ok": True,
            "done": len(result["done"]),
            "dates": result["done"],
            "remaining": result["remaining"],
            "errors": result["errors"],
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@labs_bp.route("/api/alpha_v211b/backfill", methods=["POST"])
def alpha_v211b_backfill():
    """Replay bounded v2.11 history with PC50 CALL entries suppressed."""
    from labs.engine.alpha_v211b_backfill import DEFAULT_START, run_backfill
    try:
        limit = min(int(request.args.get("limit", 5)), 10)
    except (TypeError, ValueError):
        limit = 5
    start = request.args.get("start") or DEFAULT_START
    end = request.args.get("end") or None
    try:
        result = run_backfill(
            start_date=start,
            end_date=end,
            limit=limit,
            rebuild=request.args.get("rebuild") == "1",
        )
        return jsonify({
            "ok": True,
            "done": len(result["done"]),
            "dates": result["done"],
            "remaining": result["remaining"],
            "errors": result["errors"],
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@labs_bp.route("/api/strategy-report/excursions")
def strategy_report_excursions():
    """Read-only, bounded excursion estimates from stored quotes; never broker APIs."""
    from labs.services.strategy_report import (SOURCES, DRY_SOURCES, build_reports,
                                               normalize, normalized_trades, enrich_baskets, Source, rows as report_rows)
    from labs.services.strategy_excursions import contract_marks, estimate, day_peak
    from storage.db import get_conn
    key = request.args.get("tab", "")
    if key not in SOURCES:
        return jsonify({"error": "Unknown strategy"}), 400
    date_from, date_to = _live_date_range()
    try:
        page = max(1, int(request.args.get("report_page", 1)))
        panel_index = int(request.args.get("panel", 0))
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid page or panel"}), 400
    ids = request.args.get("ids", "").split(",")
    if not 1 <= len(ids) <= 20 or any(len(i) != 20 or any(c not in "0123456789abcdef" for c in i) for i in ids):
        return jsonify({"error": "Request up to 20 trade identifiers"}), 400
    conn = get_conn()
    live_conn = None
    try:
        panels = build_reports(conn, key, date_from, date_to, page=page,
                               per_page=request.args.get("report_size", 100))
        if not 0 <= panel_index < len(panels):
            return jsonify({"error": "Unknown panel"}), 400
        panel = panels[panel_index]
        selected = [t for t in panel["trades"] if t["id"] in ids]
        dry = panel["title"].endswith("Real-time dry run")
        spec = DRY_SOURCES[key] if dry else SOURCES[key]
        if key == "nifty" and panel["source_table"] == "paper_strategy_trades":
            spec = Source("paper_strategy_trades", qty=65)
        source_conn = conn
        if dry:
            import sqlite3
            from config.labs_config import LIVE_DB_PATH
            live_conn = sqlite3.connect(LIVE_DB_PATH.resolve().as_uri()+"?mode=ro", uri=True)
            source_conn = live_conn
        raw = report_rows(source_conn, spec.table, spec.date_column, date_from, date_to, spec.where) or []
        if key == "baskets":
            raw = enrich_baskets(conn, raw, date_from, date_to)
        all_trades = normalized_trades(raw, spec, key)
        result, cache = {}, {}
        for trade in selected:
            peers = [t for t in all_trades if t["date"] == trade["date"] and t["group"] == trade["group"]]
            series = {}
            for peer in peers:
                cache_key = (peer["underlying"], peer["date"], peer["contract"],
                             peer["id"] if peer.get("multi_leg") else None)
                if cache_key not in cache:
                    cache[cache_key] = contract_marks(conn, peer)
                series[peer["id"]] = cache[cache_key][0]
            marks, coverage = cache[(trade["underlying"], trade["date"], trade["contract"],
                                     trade["id"] if trade.get("multi_leg") else None)]
            values = estimate(trade, marks)
            values["day_peak"] = day_peak(peers, series)
            values["note"] += " " + coverage
            result[trade["id"]] = values
        return jsonify({"trades": result})
    finally:
        if live_conn is not None:
            live_conn.close()
        conn.close()


@labs_bp.route('/api/strategy-report/margins/refresh', methods=['POST'])
def refresh_strategy_margin_estimates():
    from labs.services.margin_estimates import refresh_quotes
    try:
        payload = refresh_quotes()
        return jsonify(ok=not payload.get('unavailable'), asof=payload['asof'],
                       products=sorted(payload['quotes']), unavailable=payload.get('unavailable',[]))
    except Exception:
        return jsonify(ok=False,error='Broker margin quote unavailable. Stored estimates are retained; try again after the broker token refresh.'),503
