"""Paper book: NIFTY on Sensex V5 signals - the Sensex V5 2.5% book's SENSEX signals traded on NIFTY options
with NIFTY's own exits (Vipin, 2026-10-21: "the one with the best win days rate").

Signal side, unchanged from the SENSEX books (proposer_px_tracker): the same prints (gap regime read at the
close of the 09:15 SENSEX bar, the 5-class on SENSEX bars and chain every 300 s, acted on 25 s into the
minute), the same engine (Proposer v3 entry gate with the 75-point SENSEX with-the-day filter, signal-flip
exit, 270 s wait after an exit, recovery book).

Position side, NIFTY:
- contract: nearest NIFTY weekly; on NIFTY's own expiry day (Tuesday) the next weekly instead - the
  same-day contract is so cheap that a fixed capital buys a huge quantity (28 Jul 2026: -6.47L on one
  floor exit at Rs 12L, -2.36L the day with the next weekly);
- strike: Sentinel's rule scaled to NIFTY - the shallowest ITM strike at ATM -/+50..150 (step 50) with
  |delta| >= 0.60 on the snapshot at or before the entry, else the deepest-delta liquid one;
- size: Rs 12L of premium per entry in whole NIFTY lots;
- exits, in NIFTY points scaled by NIFTY/SENSEX at the day's open (~0.31): spot targets 1.5 x the scaled
  100/40 (~46/19), the 150-point floor scaled (~46), no premium floor; the day target at 1.5% of the
  entry capital; signal flip and 15:25 as the SENSEX books;
- prices: as the SENSEX books - the NIFTY spot path open -> extreme -> extreme -> close of each 1-min bar,
  the option at its recorded snapshot plus a fitted delta times the spot move, half the recorded spread
  each way; NSE option charges.

A reverse book (Book.reverse, Nifty Scalper V3 Reverse) replays the same trades as an unseen shadow - they drive the
engine's day target, recovery book and cooldowns - and holds the opposite option instead: the same picker on the
other side, Rs 12L of premium, bought at the ask when the shadow enters and sold at the bid when it exits (any reason,
including the shadow's day target). Its trades and P&L are that leg's; the shadow's gross is kept as shadow_gross_rs.

Chosen on 1 Jul - 16 Oct 2026 from 27 variants as the best green-day rate (alphaIMB REBUILD sec. 41-42):
69 of 72 traded days green, +6.29L, worst day -1.86L, max drawdown 3.53L. In-sample; no NIFTY tick data.
Paper only: it never calls a broker order API.
"""
from __future__ import annotations

import io
import tarfile
from dataclasses import replace
from datetime import date, datetime, timedelta

import pandas as pd

from config.labs_config import ARCHIVE_DIR, DATA_DIR, SHARED_ARCHIVE_DIR, SHARED_LIVE_DIR, UNDERLYINGS
from labs.engine import india_vix, kite_index
from labs.engine import proposer_px_tracker as tr
from labs.engine.charges import round_trip_charges
from labs.engine.expiry_strangle_tracker import expiry_date_of
from live.engine import entry_blocks
from live.engine import proposer_strike as ps
from live.engine import vix_gate
from market_data.shared_store import load_options_frame

pe = tr.pe
SYMBOL = "NIFTY"
LOT_SIZE = int(UNDERLYINGS[SYMBOL]["lot_size"])
CAPITAL_RS = 1_200_000.0


def nifty_bars(day: str) -> list[tuple]:
    """Collector NIFTY 1-min bars (t, o, h, l, c): live dir first, then the day's archive."""
    live = DATA_DIR / f"{day}_{SYMBOL}_spot_1min.csv"
    if live.is_file():
        return tr._read_spot_csv(live)
    tar = ARCHIVE_DIR / f"{day}.tar.gz"
    if tar.is_file():
        with tarfile.open(tar) as tf:
            m = next((x for x in tf.getmembers() if x.name.endswith(f"_{SYMBOL}_spot_1min.csv")
                      and "BANKNIFTY" not in x.name), None)
            if m is not None:
                return tr._read_spot_csv(io.BytesIO(tf.extractfile(m).read()))
    return []


def nifty_frame(day: str) -> pd.DataFrame:
    try:
        frame = load_options_frame(SYMBOL, day, live_root=SHARED_LIVE_DIR, archive_root=SHARED_ARCHIVE_DIR)
    except FileNotFoundError as exc:
        raise tr.ProposerPxInputError(f"No NIFTY option quotes for {day}") from exc
    frame = frame.copy()
    if "underlying" in frame.columns:
        frame = frame[frame["underlying"].astype(str).str.upper() == SYMBOL]
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], errors="coerce")
    if frame["timestamp"].dt.tz is not None:
        frame["timestamp"] = frame["timestamp"].dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    frame["timestamp"] = frame["timestamp"].dt.floor("min")
    frame["option_type"] = frame["option_type"].astype(str).str.upper()
    frame["expiry"] = frame["expiry"].astype(str).str.upper()
    for column in ("spot", "strike", "bid", "ask", "ltp"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame.dropna(subset=["timestamp", "spot", "strike"])


def pick_strike(snap: pd.DataFrame, typ: str, spot: float, expiry: date, day: date) -> tuple[int | None, str | None]:
    """(strike, tradingsymbol) from the shared live/paper NIFTY picker."""
    symbol, strike, _, _ = ps.delta_itm_symbol_nifty(
        snap, "CALL" if typ == "CE" else "PUT", spot, day, expiry)
    return strike, symbol


class _TargetFloorEngine(pe.ProposerEngine):
    def _evaluate_open(self, p, pos, ltp, spot, closes=None, entry_idx=None):
        # Entry filtering and regime tracking still see the actual predictor print.
        return super()._evaluate_open({}, pos, ltp, spot, closes, entry_idx)


def _params(day: str, book, ratio: float) -> "pe.ProposerParams":
    params = pe.scaled_for_nifty(tr.params_on(day, book), ratio)
    guard = tr.GUARD_BOOKS.get(book.key)
    if guard is not None:                                    # a fixed NIFTY floor instead of the scaled SENSEX one
        params = replace(params, spot_floor_pts=float(guard.floor_pts))
    if book.target_floor_only:
        return replace(params, spot_target_decisive_pts=float('inf'), spot_target_neutral_pts=float('inf'),
                       loss_floor_pct=float('-inf'), bar_exit='', early_adverse_pts=0.0)
    return params


def guard_block(guard, day: str, now: datetime, trades: list[dict]) -> tuple[str, float | None] | None:
    """(reason, India VIX) when a Guard holds a fresh entry at `now`, else None. 'one_loss_stop': a closed trade today
    lost money after charges. 'vix_gate': today's highest complete 1-min India VIX close is above guard.vix_max, or
    the VIX is missing (VIX None)."""
    nets = [x.get("net_rs") for x in trades if x.get("exit_ts")] if guard.one_loss_stop else []
    if vix_gate.block_reason(nets, 0.0) == vix_gate.REASON_ONE_LOSS:      # (the rules: live/engine/vix_gate.py)
        return vix_gate.REASON_ONE_LOSS, None
    if guard.vix_max is None:
        return None
    vix = india_vix.sticky_high(day, now)
    why = vix_gate.block_reason([], vix, guard.vix_max)
    return (why, vix) if why else None


REASON_STAND_DOWN = "forming_stand_down"


def forming_against(side: str, spot: float, bar) -> bool:
    """The forming 1-min NIFTY candle is against a fresh entry: the index at the entry second is below the minute's open
    for a CALL, above it for a PUT. No bar for the minute: not against."""
    if bar is None or spot is None:
        return False
    return spot < bar[1] if side == "CALL" else spot > bar[1]


def simulate_day(day: str, *, book_before: float = 0.0, now: datetime | None = None, book=None,
                 ticks=None) -> dict:
    """Replay one session to its last recorded minute. Pure: reads market data, writes nothing. `ticks` (a
    labs.engine.tick_replay.DayTicks) replays inside each minute on the recorded index and option ticks."""
    dday = date.fromisoformat(day)
    if dday.weekday() >= 5:
        raise tr.ProposerPxInputError(f"{day} is not a trading weekday")
    # ---- SENSEX side: the prints, exactly as the SENSEX books ----
    frame = tr._session_frame(day)
    sx_expiry = tr.select_expiry_code(frame["expiry"].unique(), day, "nearest_weekly")
    if sx_expiry is None:
        raise tr.ProposerPxInputError(f"No nearest SENSEX expiry for {day}")
    near = frame[(frame["expiry"] == str(sx_expiry)) & (frame["ltp"] > 0)]
    piv = near.pivot_table(index=["timestamp", "strike"], columns="option_type", values="oi",
                           aggfunc="last").fillna(0)
    chains = {}
    for ts, g in piv.groupby(level=0):
        g = g.droplevel(0)
        zero = 0 * g.iloc[:, 0]
        chains[ts.to_pydatetime()] = (g.index.to_numpy(dtype=float), g.get("CE", zero).to_numpy(),
                                      g.get("PE", zero).to_numpy())
    sx_last = frame["timestamp"].max().to_pydatetime()
    sbars = [b for b in tr.spot_ohlc(day) if tr.SESSION_OPEN <= b[0].time()]
    if not sbars:
        raise tr.ProposerPxInputError(f"No SENSEX spot bars for {day}")

    # ---- NIFTY side ----
    nf = nifty_frame(day)
    nbars = [b for b in nifty_bars(day) if tr.SESSION_OPEN <= b[0].time()]
    if not nbars:
        raise tr.ProposerPxInputError(f"No NIFTY spot bars for {day}")
    codes = {c: expiry_date_of(c, SYMBOL) for c in nf["expiry"].unique()}
    live_codes = {c: d for c, d in codes.items() if d is not None and d >= dday}
    if not live_codes:
        raise tr.ProposerPxInputError(f"No NIFTY expiry for {day}")
    if min(live_codes.values()) == dday:                     # NIFTY's own expiry day: the next weekly
        live_codes = {c: d for c, d in live_codes.items() if d > dday} or live_codes
    code = min(live_codes, key=live_codes.get)
    exp_date = live_codes[code]
    chain = nf[(nf["expiry"] == code) & (nf["ltp"] > 0)]
    snap_spot = {t.to_pydatetime(): float(v) for t, v in nf.groupby("timestamp")["spot"].first().items()}
    cols = ["ltp", "bid", "ask"] + (["tradingsymbol"] if "tradingsymbol" in chain.columns else [])
    quote_book = {(typ, int(k)): g.drop_duplicates("timestamp", keep="last").set_index("timestamp")[cols]
                  for (typ, k), g in chain.groupby(["option_type", "strike"])}

    s_at, n_at = {b[0]: b for b in sbars}, {b[0]: b for b in nbars}
    through = min(sbars[-1][0], nbars[-1][0], sx_last, max(snap_spot))
    if now is not None and now.date().isoformat() == day:
        through = min(through, now.replace(second=0, microsecond=0, tzinfo=None) - timedelta(minutes=1))
    session_end = datetime.combine(dday, tr.EOD)
    final = through >= session_end - timedelta(minutes=1) or (now is None or now.date().isoformat() != day)

    official = book.key in tr.OFFICIAL_CLOSE_BOOKS
    prior = tr._prior_closes(day, official)
    open_ref = tr._open_ref(day, sbars, official, now)
    prints, regime = tr._prints(day, prior, [(b[0], b[4]) for b in sbars], open_ref, chains,
                                min(through, session_end), gap_s=book.print_gap_s, forming=book.forming,
                                print_lag_s=book.print_lag_s)
    by_min = {}
    for p in prints:
        by_min.setdefault(p["t"], []).append(p)

    blocks = book.key in tr.ENTRY_BLOCK_BOOKS
    guard, held = tr.GUARD_BOOKS.get(book.key), []
    stood_down = False                           # Guard.forming_stand_down: the day has stopped taking entries
    cpr_bars = (lambda d: kite_index.with_last_bar("NIFTY", d, nifty_bars(d))) if official else nifty_bars
    cpr = entry_blocks.previous_cpr(dday, cpr_bars) if blocks else None
    ratio = nbars[0][1] / sbars[0][1]
    engine = _TargetFloorEngine if book.target_floor_only else pe.ProposerEngine
    eng = engine(_params(day, book, ratio))
    pos, trades, realized, snap, shist = None, [], 0.0, {}, []
    rpos, rtrades = None, []                     # a reverse book's own leg (the shadow is pos / trades)

    def reverse_close(now_, px, spot_, rule):
        nonlocal rpos
        if rpos is None:
            return
        px = rpos.pop("tick_exit", px)
        qty = rpos["qty"]
        rc = round_trip_charges(rpos["ein"], px, qty)
        charges = float(rc.get("raw_total", rc.get("total", 0.0)))
        gross = (px - rpos["ein"]) * qty
        rtrades[-1].update({"exit_ts": now_.isoformat(timespec="seconds"), "exit_spot": round(spot_, 2),
                            "exit_price": round(px, 2), "gross_rs": round(gross, 2), "charges_rs": round(charges, 2),
                            "net_rs": round(gross - charges, 2), "exit_rule": rule})
        rpos = None

    def reverse_quote_px(at):
        q = rpos["c"].quote(at) if rpos else None
        return (q[0] - q[1]) if q else (rpos["last"] - rpos["half"] if rpos else None)

    def book_state():
        eng.set_book(day_realized=realized, book_net=book_before + realized,
                     day_losses=sum(1 for x in trades if (x.get("gross_rs") or 0) < 0 and x.get("exit_ts")))

    def close(now_, px, spot_, rule):
        nonlocal realized, pos
        px = pos.pop("tick_exit", px)
        qty = pos["qty"]
        gross = (px - pos["ein"]) * qty
        rc = round_trip_charges(pos["ein"], px, qty)
        charges = float(rc.get("raw_total", rc.get("total", 0.0)))
        trades[-1].update({"exit_ts": now_.isoformat(timespec="seconds"), "exit_spot": round(spot_, 2),
                           "exit_price": round(px, 2), "gross_rs": round(gross, 2), "charges_rs": round(charges, 2),
                           "net_rs": round(gross - charges, 2), "exit_rule": rule})
        realized += gross
        pos = None

    t = datetime.combine(dday, tr.SESSION_OPEN)
    while t <= min(through, session_end):
        nb, sb = n_at.get(t), s_at.get(t)
        if nb is None or sb is None:
            if sb is not None:
                shist.append(sb)
            t += timedelta(minutes=1)
            continue
        if t >= session_end:
            if pos:
                q = pos["c"].quote(t)
                close(t, (q[0] - q[1]) if q else pos["last"] - pos["half"], nb[1], "eod")
            reverse_close(t, reverse_quote_px(t), nb[1], "eod")
            break
        pending = by_min.get(t, [])
        anchor_spot, anchor, ranchor = nb[1], None, None
        if pos:
            q = pos["c"].quote(t)
            anchor = (q[0], q[1], pos["c"].delta(t)) if q else None
        if rpos:
            q = rpos["c"].quote(t)
            ranchor = (q[0], q[1], rpos["c"].delta(t)) if q else None
        path, i = tr._with_print_seconds(tr._dense(tr._nodes(nb)), [p["sec"] for p in pending], nb[4]), 0
        if ticks is not None:                                    # the minute on the recorded index ticks
            path = ticks.path(t, nb, [p["sec"] for p in pending], tr, path)
        move = (shist[-1][4] - open_ref) if shist and open_ref else None     # the SENSEX with-the-day input
        while i < len(path):
            sec, spot = path[i]
            now_ = t + timedelta(seconds=sec)
            fresh = False
            if pending and sec >= pending[-1]["sec"]:
                snap, pending, fresh = pending[-1], [], True
            book_state()
            if rpos:                                                 # mark the reverse leg on the same path
                if ranchor:
                    rsg = 1 if rpos["side"] == "CE" else -1
                    rpos["last"], rpos["half"] = max(0.05, ranchor[0] + rsg * ranchor[2] * (spot - anchor_spot)), ranchor[1]
                if ticks is not None:
                    ticks.held(rpos, now_, rpos["last"])
            if pos:
                ltp = None
                if anchor:
                    sgn = 1 if pos["side"] == "CE" else -1
                    ltp = max(0.05, anchor[0] + sgn * anchor[2] * (spot - anchor_spot))
                    pos["last"], pos["half"] = ltp, anchor[1]
                if ticks is not None:                                # the held option at its recorded bid / ask
                    ltp = ticks.held(pos, now_, ltp)
                if snap:
                    # the early adverse window runs from the first check after the entry (the next path step)
                    early = eng.early_adverse(now_, pos.setdefault("t_in", now_),
                                              pe.Position(pos["side"], pos["ein"], pos["espot"], pos["qty"]), spot)
                    sig = eng.evaluate(now_, snap, pe.Position(pos["side"], pos["ein"], pos["espot"], pos["qty"]),
                                       option_ltp=ltp, spot=spot) if early is None else early
                    if sig.action == "EXIT":
                        mark = ltp if ltp else pos["last"]
                        if sig.reason == "daily_target":
                            need = eng.params.daily_target_pct * pos["ein"] * pos["qty"] - realized
                            if not eng.params.bank_regardless_of_book:     # recovery mode: the fill must also clear the book
                                need = max(need, -(book_before + realized))
                            mark = min(mark, pos["ein"] + need / pos["qty"])
                        if ticks is not None:                        # out at the bid, the fill delay later
                            pos["tick_exit"] = ticks.exit_px(pos, now_, mark - pos["half"])
                        close(now_, mark - pos["half"], spot, sig.reason)
                        if rpos:                                     # the reverse leg leaves with the shadow
                            rpx = rpos["last"] - rpos["half"]
                            if ticks is not None:
                                rpos["tick_exit"] = ticks.exit_px(rpos, now_, rpx)
                            reverse_close(now_, rpx, spot, sig.reason)
                        book_state()
                        eng.evaluate(now_, snap, pe.Position(), option_ltp=None, spot=spot)
            elif fresh and snap:
                sig = eng.evaluate(now_, snap, pe.Position(), option_ltp=None, spot=spot, day_move=move)
                if blocks and sig.action == "ENTER" and entry_blocks.block_reason(sig.side, spot, now_, cpr, nbars):
                    sig = pe.Signal("HOLD")
                if guard is not None and sig.action == "ENTER" and now_.time() < tr.ENTRY_CUTOFF:
                    why = guard_block(guard, day, now_, trades)
                    if why:
                        held.append({"ts": now_.isoformat(timespec="seconds"), "side": sig.side, "reason": why[0],
                                     "vix": None if why[1] is None else round(why[1], 2)})
                        sig = pe.Signal("HOLD")
                if (guard is not None and guard.forming_stand_down and sig.action == "ENTER"
                        and now_.time() < tr.ENTRY_CUTOFF):
                    stood_down = stood_down or forming_against(sig.side, spot, n_at.get(t))
                    if stood_down:
                        held.append({"ts": now_.isoformat(timespec="seconds"), "side": sig.side,
                                     "reason": REASON_STAND_DOWN, "vix": None})
                        sig = pe.Signal("HOLD")
                if sig.action == "ENTER" and now_.time() < tr.ENTRY_CUTOFF:
                    typ = "CE" if sig.side == "CALL" else "PE"
                    seen = chain[chain["timestamp"] <= t]
                    snapdf = seen[seen["timestamp"] == seen["timestamp"].max()] if len(seen) else seen
                    strike, sym = pick_strike(snapdf, typ, spot, exp_date, dday)
                    quotes = quote_book.get((typ, strike)) if strike else None
                    c = tr._Contract(quotes, snap_spot) if quotes is not None else None
                    q = c.quote(t) if c else None
                    if q:
                        d = c.delta(t)
                        est = max(0.05, q[0] + (1 if typ == "CE" else -1) * d * (spot - anchor_spot))
                        if ticks is not None:                        # in at the ask, the fill delay later
                            est, q = ticks.entry(sym or c.symbol(t), now_, est, q)
                        qty = max(1, int(CAPITAL_RS // ((est + q[1]) * LOT_SIZE))) * LOT_SIZE
                        pos = {"c": c, "side": typ, "ein": est + q[1], "espot": spot, "last": est,
                               "half": q[1], "qty": qty}
                        if ticks is not None:
                            pos["sym"] = sym or c.symbol(t)
                        anchor = (q[0], q[1], d)
                        eng.mark_entry(snap)
                        if book.reverse:                             # the book's leg: the opposite option
                            rtyp = "PE" if typ == "CE" else "CE"
                            rstrike, rsym = pick_strike(snapdf, rtyp, spot, exp_date, dday)
                            rquotes = quote_book.get((rtyp, rstrike)) if rstrike else None
                            rcon = tr._Contract(rquotes, snap_spot) if rquotes is not None else None
                            rq = rcon.quote(t) if rcon else None
                            if rq:
                                rd = rcon.delta(t)
                                rest = max(0.05, rq[0] + (1 if rtyp == "CE" else -1) * rd * (spot - anchor_spot))
                                rsym = rsym or rcon.symbol(t)
                                if ticks is not None:
                                    rest, rq = ticks.entry(rsym, now_, rest, rq)
                                rqty = max(1, int(CAPITAL_RS // ((rest + rq[1]) * LOT_SIZE))) * LOT_SIZE
                                rpos = {"c": rcon, "side": rtyp, "ein": rest + rq[1], "espot": spot, "last": rest,
                                        "half": rq[1], "qty": rqty, "sym": rsym}
                                ranchor = (rq[0], rq[1], rd)
                                rtrades.append({"signal": sig.reason, "side": rtyp, "strike": rstrike,
                                                "tradingsymbol": rsym, "expiry_code": str(code),
                                                "entry_ts": now_.isoformat(timespec="seconds"),
                                                "entry_spot": round(spot, 2), "entry_price": round(rest + rq[1], 2),
                                                "qty": rqty, "exit_ts": None})
                        trades.append({"signal": sig.reason, "side": typ, "strike": strike,
                                       "tradingsymbol": sym or c.symbol(t), "expiry_code": str(code),
                                       "entry_ts": now_.isoformat(timespec="seconds"),
                                       "entry_spot": round(spot, 2), "entry_price": round(est + q[1], 2),
                                       "qty": qty, "exit_ts": None})
                        if ticks is None:                            # on ticks the minute's path stands
                            path = path[:i + 1] + tr._dense(tr._rest_of_minute(sec, spot, nb))[1:]
            i += 1
        shist.append(sb)
        t += timedelta(minutes=1)

    if pos:                                             # still open at the last replayed minute
        q = pos["c"].quote(through + timedelta(minutes=1)) or pos["c"].quote(through)
        mark = (q[0] - q[1]) if q else pos["last"] - pos["half"]
        if final:
            close(through, mark, nbars[-1][4], "eod")
        else:
            trades[-1].update({"exit_price": round(mark, 2), "exit_rule": "open",
                               "gross_rs": round((mark - pos["ein"]) * pos["qty"], 2)})
    if rpos:
        rmark = (reverse_quote_px(through + timedelta(minutes=1)) if rpos["c"].quote(through + timedelta(minutes=1))
                 else reverse_quote_px(through))
        if final:
            reverse_close(through, rmark, nbars[-1][4], "eod")
        else:
            rtrades[-1].update({"exit_price": round(rmark, 2), "exit_rule": "open",
                                "gross_rs": round((rmark - rpos["ein"]) * rpos["qty"], 2)})
    shadow = {}
    if book.reverse:                                    # the book is the reverse leg; the shadow's gross is kept
        shadow = {"shadow_gross_rs": round(sum(x["gross_rs"] for x in trades if x.get("exit_ts")), 2),
                  "shadow_trades": len(trades)}
        trades = rtrades
    closed = [x for x in trades if x.get("exit_ts")]
    prev_close = prior[-1][1] if prior else None
    return {
        "trade_date": day, "status": ("closed" if closed else "no_trade") if final else "live",
        "expiry_code": str(code), "regime": regime.label,
        "gap_pct": round((open_ref / prev_close - 1) * 100, 3) if prev_close and open_ref else None,
        "n_trades": len(trades), "n_losses": sum(1 for x in closed if x["gross_rs"] < 0),
        "day_banked": bool(eng.day_done),
        "gross_rs": round(sum(x["gross_rs"] for x in closed), 2),
        "charges_rs": round(sum(x["charges_rs"] for x in closed), 2),
        "net_rs": round(sum(x["net_rs"] for x in closed), 2),
        "book_gross_before": round(book_before, 2),
        "through_ts": through.isoformat(timespec="minutes"), "trades": trades, **shadow,
        **({"guard_blocks": held} if guard is not None else {}),
        "replay": ticks.summary() if ticks is not None else None,
        "prints": [{"minute": p["t"].strftime("%H:%M"), "sec": p["sec"], "x5": p["x5"],
                    "x5_conf": round(float(p["x5_conf"]), 4)} for p in prints],
    }
