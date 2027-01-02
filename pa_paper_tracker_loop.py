"""Always-on launcher for the LIVE paper strategy tracker.

Re-runs the daily paper replay every ~60s during market hours so /labs/live
updates intraday (run_day replays only COMPLETED 5-min bars and is idempotent,
so re-running mid-session just refreshes the day's row + trades). Outside
market hours it idles. Designed for a PythonAnywhere always-on task.
"""
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
import os
import sys
import time as _time

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

IST = timezone(timedelta(hours=5, minutes=30))
OPEN = time(9, 15)
CLOSE = time(15, 40)          # a few min past 15:30 close to capture the last bar
# One more round after the close, for books a slow last round left unfinished. It waits for the 15:40 housekeeping
# (eod_maintenance) to move the day's quotes from live to archive, which takes about half a minute, and for this machine
# to see the move: on 14 Dec 2026 a round at 15:40:31 found the quotes in neither place.
FINAL_ROUND, FINAL_ROUND_END = time(15, 42), time(18, 0)
ALPHA_LAST = time(15, 44)     # the alpha books' run_live does nothing after 15:45
POLL_MARKET = 60             # seconds between refreshes during the session
POLL_IDLE = 300              # seconds between checks when closed
REST_SHARE, REST_MAX = 0.5, 300   # rest half as long as the round took (at most 5 min): the live bots share this machine
# MCX books (CRUDEOIL) trade 09:00-23:30; run a few minutes past the close so the
# session is replayed once more and frozen (crude tracker FINAL_AFTER = 23:40).
MCX_OPEN = time(9, 0)
MCX_CLOSE = time(23, 50)


def _in_session(now: datetime) -> bool:
    return now.weekday() < 5 and OPEN <= now.time() <= CLOSE


def _final_due(now: datetime, finished: str | None) -> bool:
    """The day's one round on the complete day; also when the loop was started after the close."""
    return (now.weekday() < 5 and FINAL_ROUND <= now.time() <= FINAL_ROUND_END
            and finished != now.date().isoformat())


def _final_runner(name: str, runner, now: datetime, alpha_live: dict, tick_books):
    """How a book runs in the final round. None: not at all. The tick books have their own post-close pass, and the
    day's ticks may already be gone from here: a replay would then replace a tick result with a one-minute one."""
    if name == "nna_twins" or name in tick_books:
        return None
    if name in alpha_live:
        at = now.replace(hour=ALPHA_LAST.hour, minute=ALPHA_LAST.minute, second=0, microsecond=0)
        return lambda _day: alpha_live[name](min(now, at))
    return runner


def _in_mcx_session(now: datetime) -> bool:
    return now.weekday() < 5 and MCX_OPEN <= now.time() <= MCX_CLOSE


def main() -> None:
    from pa_bn_initial_stop_loop import start_background as start_bn_guard_worker
    start_bn_guard_worker()
    from labs.engine.paper_strategy_tracker import run_day as run_nifty_day
    from labs.engine.alpha_v211b_tracker import run_day as run_v211b_day
    from labs.engine.alpha_v212_tracker import run_day as run_v212_day
    from labs.engine.alpha_v212b10_tracker import run_day as run_v212b10_day
    from labs.engine.alpha_v214_tracker import run_day as run_v214_day
    from labs.engine.alpha_v214c_tracker import run_day as run_v214c_day
    from labs.engine.alpha_v214d_tracker import run_day as run_v214d_day
    from labs.engine.alpha_v214e_tracker import run_day as run_v214e_day
    from labs.engine.sensex_alpha_inverted_tracker import run_day as run_sensex_inverted_day
    from labs.engine.alpha_cpr_tracker import run_day as run_cpr_day
    from labs.engine.theta_straddle_tracker import run_day as run_theta_straddle_day
    from labs.engine.theta_iron_fly_tracker import run_day as run_theta_iron_fly_day
    from labs.engine.proposer_px_tracker import run_day as run_proposer_px_day
    from labs.engine.proposer_v3_book import run_day as run_proposer_v3_day
    from labs.engine.proposer_v3_dt35_book import run_day as run_proposer_v3_dt35_day
    from labs.engine.proposer_v4_book import run_day as run_proposer_v4_day
    from labs.engine.proposer_v5_book import run_day as run_proposer_v5_day
    from labs.engine.bn_alpha_tracker import run_paper_day as run_bn_alpha_day
    from labs.engine.bn_selective_tracker import run_paper_day as run_bn_selective_day
    from labs.engine.sx_alpha_tracker import run_paper_day as run_sx_alpha_day
    from labs.engine.nna_tracker import run_paper_day as run_nna_day
    from labs.engine.nifty_omega_book import run_paper_day as run_omega_day
    from labs.engine.nifty_omega_book import run_v2_paper_day as run_omega_v2_day
    from labs.engine.omega_sizing_twins import run_paper_day as run_omega_twins_day
    from labs.engine.omega_loss_cut import run_paper_day as run_omega_loss_cut_day
    from labs.engine.nna_twins_tracker import run_paper_day as run_nna_twins_day
    from labs.engine.oi_unwind_tracker import run_paper_day as run_oi_unwind_day
    from labs.engine.proposer_v5_dt25_book import run_day as run_proposer_v5_dt25_day
    from labs.engine.proposer_v6_dt25_book import run_day as run_proposer_v6_dt25_day
    from labs.engine.proposer_v6_dt25_f125_book import run_day as run_proposer_v6_dt25_f125_day
    from labs.engine.proposer_v6_dt25_ivh_book import run_day as run_proposer_v6_dt25_ivh_day
    from labs.engine.proposer_nifty_v5_book import run_day as run_proposer_nifty_v5_day
    from labs.engine.proposer_nifty_v3_book import run_day as run_proposer_nifty_v3_day
    from labs.engine.proposer_nifty_v3_reverse_book import run_day as run_proposer_nifty_v3_reverse_day
    from labs.engine.proposer_nifty_v3_pclock_book import run_day as run_proposer_nifty_v3_pclock_day
    from labs.engine.proposer_nifty_v4_book import run_day as run_proposer_nifty_v4_day
    from labs.engine.proposer_nifty_v4_dt25_book import run_day as run_proposer_nifty_v4_dt25_day
    from labs.engine.proposer_nifty_scalper_v5_book import run_day as run_proposer_nifty_scalper_v5_day
    from labs.engine.proposer_nifty_scalper_v5_guard_book import run_day as run_proposer_nifty_scalper_v5_guard_day
    from labs.engine.proposer_nifty_scalper_v5_guard_sd_book import run_day as run_proposer_nifty_scalper_v5_guard_sd_day
    from labs.engine.proposer_nifty_v4_fc_book import run_day as run_proposer_nifty_v4_fc_day
    from labs.engine.proposer_nifty_v4_dt25_fc_book import run_day as run_proposer_nifty_v4_dt25_fc_day
    from labs.engine.proposer_v3_dt35_clock_book import run_day as run_proposer_v3_dt35_clock_day
    from labs.engine.nifty_expiry_sale_tracker import run_day as run_nifty_expiry_sale_day
    from labs.engine.expiry_strangle_tracker import run_day as run_expiry_strangle_day
    from labs.engine.nifty_tuesday_put_tracker import run_day as run_nifty_tuesday_put_day
    from labs.engine.infy_tcs_pair_tracker import run_day as run_infy_tcs_pair_day
    from labs.engine.risk_core_tracker import run_day as run_risk_core_day
    from labs.engine.crude_macd_st_tracker import run_live as run_crude_macd_st_live
    from labs.engine.crudem_combo_tracker import run_live as run_crudem_combo_live
    from labs.engine.gold_cci_tracker import run_live as run_gold_cci_live, store_candles as store_gold_candles
    from labs.engine.crudem_trailing_tracker import run_live as run_crudem_trailing_live
    from labs.engine.gold_cci_v2_tracker import run_live as run_gold_cci_v2_live
    from labs.engine.btc_rsi_roc_tracker import run_live as run_btc_rsi_roc_live
    from labs.engine.crypto_xs_tracker import run_live as run_crypto_xs_live
    from labs.engine.crypto_trend_tracker import run_live as run_crypto_trend_live
    from labs.engine.crypto_flowcash_tracker import run_live as run_crypto_flowcash_live
    from labs.services.paper_trade_alerts import emit_paper_trade_alerts
    from labs.engine import tick_replay
    from labs.engine.nifty_expiry_sale_tracker import BOOKS as EXPIRY_SALE_BOOKS
    from labs.services.live_archive import STOPPED_BOOKS
    sale_books = tuple(k for k in EXPIRY_SALE_BOOKS if f"nifty_expiry_sale_{k}" not in STOPPED_BOOKS)
    from labs.engine import bn_alpha_tracker, bn_selective_tracker, nna_tracker, oi_unwind_tracker, sx_alpha_tracker
    alpha_live = {"bn_alpha": bn_alpha_tracker.run_live, "bn_selective": lambda at: bn_selective_tracker.run_day(now=at),
                  "sx_alpha": sx_alpha_tracker.run_live, "nna_v1": nna_tracker.run_live,
                  "oi_unwind": oi_unwind_tracker.run_live}
    print(f"[paper-loop] started {datetime.now(IST).isoformat()}; archived, not run: {sorted(STOPPED_BOOKS)}", flush=True)
    try:                          # a prepared one-time repair of stored days, before this process writes any
        from labs.engine import ledger_repair
        repaired = ledger_repair.apply()
        if repaired is not None:
            print(f"[paper-loop:ledger_repair] {repaired}", flush=True)
    except Exception as exc:
        print(f"[paper-loop:ledger_repair] error: {type(exc).__name__}: {exc}", flush=True)
    last_log = {
        "nifty": None,
        "alpha_v211b": None,
        "alpha_v212": None,
        "alpha_v212b10": None,
        "alpha_v214": None,
        "alpha_v214c": None,
        "alpha_v214d": None,
        "alpha_v214e": None,
        "sensex_alpha_inverted": None,
        "alpha_cpr": None,
        "theta_straddle": None,
        "theta_iron_fly": None,
        "proposer_px": None,
        "proposer_v3": None,
        "proposer_v3_dt35": None,
        "proposer_v4": None,
        "proposer_v5": None,
        "bn_alpha": None,
        "bn_selective": None,
        "sx_alpha": None,
        "nna_v1": None,
        "nifty_omega": None,
        "nifty_omega_v2": None,
        "omega_twins": None,
        "omega_loss_cut": None,
        "nna_twins": None,
        "oi_unwind": None,
        "proposer_v5_dt25": None,
        "proposer_v6_dt25": None,
        "proposer_v6_dt25_f125": None,
        "proposer_v6_dt25_ivh": None,
        "proposer_nifty_v5": None,
        "proposer_nifty_v3": None,
        "proposer_nifty_v3_reverse": None,
        "proposer_nifty_v3_pclock": None,
        "proposer_nifty_v4": None,
        "proposer_nifty_v4_dt25": None,
        "proposer_nifty_scalper_v5": None,
        "proposer_nifty_scalper_v5_guard": None,
        "proposer_nifty_scalper_v5_guard_sd": None,
        "proposer_nifty_v4_fc": None,
        "proposer_nifty_v4_dt25_fc": None,
        "proposer_v3_dt35_clock": None,
        "nifty_expiry_sale": None,
        "expiry_strangle": None,
        "nifty_tuesday_put": None,
        "infy_tcs_pair": None,
        "risk_core": None,
        "crude_macd_st": None,
        "crudem_combo": None,
        "crudem_trailing": None,
        "gold_cci": None,
        "gold_cci_v2": None,
        "btc_rsi_roc": None,
        "crypto_xs": None,
        "crypto_trend": None,
        "crypto_flowcash": None,
        "tick_post_close": None,
    }
    if hasattr(os, "nice"):
        os.nice(10)               # paper only: the live bots go first where they share a processor
    finished = None               # the day whose final round has run
    while True:
        now = datetime.now(IST)
        round_wall, round_cpu = _time.monotonic(), _time.process_time()
        final = _final_due(now, finished)
        if final:
            finished = now.date().isoformat()
            print(f"[paper-loop] final round of {finished}", flush=True)
        if final or _in_session(now):
            for name, runner in (
                ("nifty", run_nifty_day),
                ("alpha_v211b", run_v211b_day),
                ("alpha_v212", run_v212_day),
                ("alpha_v212b10", run_v212b10_day),
                ("alpha_v214", run_v214_day),
                ("alpha_v214c", run_v214c_day),
                ("alpha_v214d", run_v214d_day),
                ("alpha_v214e", run_v214e_day),
                ("sensex_alpha_inverted", run_sensex_inverted_day),
                ("alpha_cpr", run_cpr_day),
                ("theta_straddle", run_theta_straddle_day),
                ("theta_iron_fly", run_theta_iron_fly_day),
                ("proposer_px", run_proposer_px_day),
                ("proposer_v3", run_proposer_v3_day),
                ("proposer_v3_dt35", run_proposer_v3_dt35_day),
                ("proposer_v4", run_proposer_v4_day),
                ("proposer_v5", run_proposer_v5_day),
                ("bn_alpha", run_bn_alpha_day),
                ("bn_selective", run_bn_selective_day),
                ("sx_alpha", run_sx_alpha_day),
                ("nna_v1", run_nna_day),
                ("nifty_omega", run_omega_day),
                ("nifty_omega_v2", run_omega_v2_day),
                ("omega_twins", run_omega_twins_day),   # after nifty_omega: derived from its rows
                ("omega_loss_cut", run_omega_loss_cut_day),
                ("nna_twins", run_nna_twins_day),
                ("oi_unwind", run_oi_unwind_day),
                ("proposer_v5_dt25", run_proposer_v5_dt25_day),
                ("proposer_v6_dt25", run_proposer_v6_dt25_day),
                ("proposer_v6_dt25_f125", run_proposer_v6_dt25_f125_day),
                ("proposer_v6_dt25_ivh", run_proposer_v6_dt25_ivh_day),
                ("proposer_nifty_v5", run_proposer_nifty_v5_day),
                ("proposer_nifty_v3", run_proposer_nifty_v3_day),
                ("proposer_nifty_v3_reverse", run_proposer_nifty_v3_reverse_day),
                ("proposer_nifty_v3_pclock", run_proposer_nifty_v3_pclock_day),
                ("proposer_nifty_v4", run_proposer_nifty_v4_day),
                ("proposer_nifty_v4_dt25", run_proposer_nifty_v4_dt25_day),
                ("proposer_nifty_scalper_v5", run_proposer_nifty_scalper_v5_day),
                ("proposer_nifty_scalper_v5_guard", run_proposer_nifty_scalper_v5_guard_day),
                ("proposer_nifty_scalper_v5_guard_sd", run_proposer_nifty_scalper_v5_guard_sd_day),
                ("proposer_nifty_v4_fc", run_proposer_nifty_v4_fc_day),
                ("proposer_nifty_v4_dt25_fc", run_proposer_nifty_v4_dt25_fc_day),
                ("proposer_v3_dt35_clock", run_proposer_v3_dt35_clock_day),
                ("nifty_expiry_sale", lambda day: run_nifty_expiry_sale_day(day, books=sale_books)),
                ("expiry_strangle", run_expiry_strangle_day),
                ("nifty_tuesday_put", run_nifty_tuesday_put_day),
                ("infy_tcs_pair", run_infy_tcs_pair_day),
                ("risk_core", run_risk_core_day),
            ):
                if name in STOPPED_BOOKS:      # archived: its stored days stay, nothing is replayed
                    continue
                if final:
                    runner = _final_runner(name, runner, now, alpha_live, tick_replay.TICK_BOOKS)
                    if runner is None:
                        continue
                try:
                    res = runner(now.date().isoformat())
                    alert_tracker = {"nifty": "v2.11", "alpha_v212": "v2.12"}.get(name)
                    if alert_tracker:
                        try:
                            emit_paper_trade_alerts(
                                alert_tracker, now.date().isoformat(), now=now
                            )
                        except Exception as alert_exc:
                            print(
                                f"[paper-loop:{name}:telegram] error: "
                                f"{type(alert_exc).__name__}: {alert_exc}",
                                flush=True,
                            )
                    if res != last_log[name]:
                        print(
                            f"[paper-loop:{name}] {now.strftime('%H:%M')} {res}",
                            flush=True,
                        )
                        last_log[name] = res
                except Exception as exc:  # one tracker must never block the other
                    print(
                        f"[paper-loop:{name}] error: {type(exc).__name__}: {exc}",
                        flush=True,
                    )
        # Nifty Omega / V2 history rebuild on the recalibrated range (a few sessions a cycle until done, once per ABI).
        try:
            from labs.engine.nifty_omega_book import rebuild_step as omega_rebuild_step
            res = omega_rebuild_step(now)
            if res is not None:
                print(f"[paper-loop:omega_rebuild] {now.strftime('%H:%M')} {res}", flush=True)
        except Exception as exc:
            print(f"[paper-loop:omega_rebuild] error: {type(exc).__name__}: {exc}", flush=True)
        if now.weekday() < 5 and CLOSE < now.time() <= time(*tick_replay.POST_CLOSE_END):
            # Tick books (labs.engine.tick_replay): replay the day on its compacted ticks if the session runs
            # above did not, then drop the done-marker the depth downloader waits for.
            try:
                res = tick_replay.run_post_close(now.date().isoformat())
                if res != last_log["tick_post_close"]:
                    print(f"[paper-loop:tick_post_close] {now.strftime('%H:%M')} {res}", flush=True)
                    last_log["tick_post_close"] = res
            except Exception as exc:
                print(f"[paper-loop:tick_post_close] error: {type(exc).__name__}: {exc}", flush=True)
        if _in_mcx_session(now):
            # MCX GOLD CCI short (paper); isolated like the other MCX books.
            try:
                # archived: only its candles are kept coming, the real-money gold runner starts from them
                gold_step = store_gold_candles if "gold_cci" in STOPPED_BOOKS else run_gold_cci_live
                res = gold_step(now)
                if res != last_log["gold_cci"]:
                    print(f"[paper-loop:gold_cci] {now.strftime('%H:%M')} {res}", flush=True)
                    last_log["gold_cci"] = res
            except Exception as exc:
                print(f"[paper-loop:gold_cci] error: {type(exc).__name__}: {exc}", flush=True)
            # Independent V2 paper book, after V1, with isolated margin/data errors.
            try:
                res = None if "gold_cci_v2" in STOPPED_BOOKS else run_gold_cci_v2_live(now)
                if res != last_log["gold_cci_v2"]:
                    print(f"[paper-loop:gold_cci_v2] {now.strftime('%H:%M')} {res}", flush=True)
                    last_log["gold_cci_v2"] = res
            except Exception as exc:
                print(f"[paper-loop:gold_cci_v2] error: {type(exc).__name__}: {exc}", flush=True)
            # CRUDEOILM consistent combination (paper); isolated like the other MCX books.
            try:
                res = run_crudem_combo_live(now)
                if res != last_log["crudem_combo"]:
                    print(f"[paper-loop:crudem_combo] {now.strftime('%H:%M')} {res}", flush=True)
                    last_log["crudem_combo"] = res
            except Exception as exc:
                print(f"[paper-loop:crudem_combo] error: {type(exc).__name__}: {exc}", flush=True)
            try:
                res = run_crudem_trailing_live(now)
                if res != last_log["crudem_trailing"]:
                    print(f"[paper-loop:crudem_trailing] {now.strftime('%H:%M')} {res}", flush=True)
                    last_log["crudem_trailing"] = res
            except Exception as exc:
                print(f"[paper-loop:crudem_trailing] error: {type(exc).__name__}: {exc}", flush=True)
            # MCX paper book; isolated so a Kite or data error never touches the NSE books.
            try:
                res = run_crude_macd_st_live(now)
                if res != last_log["crude_macd_st"]:
                    print(f"[paper-loop:crude_macd_st] {now.strftime('%H:%M')} {res}", flush=True)
                    last_log["crude_macd_st"] = res
            except Exception as exc:
                print(f"[paper-loop:crude_macd_st] error: {type(exc).__name__}: {exc}", flush=True)
        # BTCUSDT trades 24/7: its paper book runs every cycle, isolated like the MCX books,
        # so the loop never idles longer than a minute. "through" moves every minute and is
        # left out of the change check to keep the log to real changes.
        try:
            res = run_btc_rsi_roc_live(now)
            shown = {k: v for k, v in res.items() if k != "through"}
            if shown != last_log["btc_rsi_roc"]:
                print(f"[paper-loop:btc_rsi_roc] {now.strftime('%H:%M')} {res}", flush=True)
                last_log["btc_rsi_roc"] = shown
        except Exception as exc:
            print(f"[paper-loop:btc_rsi_roc] error: {type(exc).__name__}: {exc}", flush=True)
        # The crypto cross-sectional book reads Binance's public archive, published about a day
        # late. The call only starts a background check when one is due, so it never holds the loop.
        try:
            res = run_crypto_xs_live(now)
            if res != last_log["crypto_xs"]:
                print(f"[paper-loop:crypto_xs] {now.strftime('%H:%M')} {res}", flush=True)
                last_log["crypto_xs"] = res
        except Exception as exc:
            print(f"[paper-loop:crypto_xs] error: {type(exc).__name__}: {exc}", flush=True)
        try:
            res = run_crypto_trend_live(now)
            if res != last_log["crypto_trend"]:
                print(f"[paper-loop:crypto_trend] {now.strftime('%H:%M')} {res}", flush=True)
                last_log["crypto_trend"] = res
        except Exception as exc:
            print(f"[paper-loop:crypto_trend] error: {type(exc).__name__}: {exc}", flush=True)
        try:
            res = run_crypto_flowcash_live(now)
            if res != last_log["crypto_flowcash"]:
                print(f"[paper-loop:crypto_flowcash] {now.strftime('%H:%M')} {res}", flush=True)
                last_log["crypto_flowcash"] = res
        except Exception as exc:
            print(f"[paper-loop:crypto_flowcash] error: {type(exc).__name__}: {exc}", flush=True)
        round_wall, round_cpu = _time.monotonic() - round_wall, _time.process_time() - round_cpu
        if round_wall >= POLL_MARKET:
            print(f"[paper-loop] round took {round_wall:.0f}s (cpu {round_cpu:.0f}s)", flush=True)
        _time.sleep(min(REST_MAX, max(POLL_MARKET, REST_SHARE * round_wall)))


if __name__ == "__main__":
    main()
