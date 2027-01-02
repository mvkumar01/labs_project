"""More cards for the /labs/live Overview tab: the simulated books added after the first fifteen, the
dry-run runners and the real-money runners.

Same card fields as labs/services/book_overview.py, plus:
  kind        "Simulated" | "Dry run" | "Live"        (cards without it are simulated books; the
              dashboard never shows the word "paper" - tests/test_labs_overview_theme.py)
  tab         the /labs/live tab a card opens, when that is not its key
  href        a link outside /labs/live (the login-protected Live Trading page)
  trades      closed trades, where the book counts them
  usd         the card is in US dollars and stays out of the rupee totals
  no_figures  the card shows status only (real-money accounts: this page needs no login)
"""
from __future__ import annotations

import sqlite3

SENSEX_PAPER_QTY = 2000          # the Proposer paper books trade 100 lots of 20

MORE_BOOKS = {
    "proposer_px": {"label": "Sensex Proposer + Renko", "instrument": "SENSEX options", "size": "100 lots"},
    "proposer_v3": {"label": "Sensex Proposer v3", "instrument": "SENSEX options", "size": "100 lots"},
    "proposer_v3_dt35": {"label": "Sensex V3 3.5%", "instrument": "SENSEX options", "size": "100 lots"},
    "proposer_v4": {"label": "Sensex V4", "instrument": "SENSEX options", "size": "100 lots"},
    "proposer_v5": {"label": "Sensex V5", "instrument": "SENSEX options", "size": "100 lots"},
    "bn_alpha": {"label": "BANKNIFTY Alpha", "instrument": "BANKNIFTY options", "size": "1 lot"},
    "bn_selective": {"label": "Bank Nifty Selective", "instrument": "BANKNIFTY options", "size": "1 lot"},
    "bn_alpha_guard": {"label": "Bank Nifty Alpha Guard", "instrument": "BANKNIFTY options", "size": "1 lot"},
    "bn_selective_guard": {"label": "Bank Nifty Selective Guard", "instrument": "BANKNIFTY options", "size": "1 lot"},
    "sx_pc400": {"label": "SENSEX Alpha PC400", "instrument": "SENSEX options", "size": "1 lot"},
    "sx_open1400": {"label": "SENSEX Alpha OPEN1400", "instrument": "SENSEX options", "size": "1 lot"},
    "nna_v1": {"label": "Nifty New Alpha V1", "instrument": "NIFTY options", "size": "1 lot"},
    "nifty_omega": {"label": "Nifty Omega", "instrument": "NIFTY options", "size": "2 lots"},
    "nifty_omega_v2": {"label": "Nifty Omega V2", "instrument": "NIFTY options", "size": "2 lots"},
    "omega_chop_half": {"label": "Omega 3 · half after chop", "instrument": "NIFTY options", "size": "4 lots (2 after a choppy day)"},
    "omega_fade_streak": {"label": "Omega 3 · fade 2-day streak", "instrument": "NIFTY options", "size": "2 lots (4 against a 2-day trend)"},
    "omega_loss_cut": {"label": "Omega 3 · early loss cut", "instrument": "NIFTY options", "size": "2 lots"},
    "nna_c1": {"label": "NNA V1 · win rate", "instrument": "NIFTY options", "size": "2 lots"},
    "nna_c2": {"label": "NNA V1 · balanced", "instrument": "NIFTY options", "size": "2 lots"},
    "nna_c3": {"label": "NNA V1 · points", "instrument": "NIFTY options", "size": "1 lot"},
    "oi_unwind_nifty": {"label": "OI Unwind NIFTY", "instrument": "NIFTY options", "size": "1 lot"},
    "oi_unwind_sensex": {"label": "OI Unwind SENSEX", "instrument": "SENSEX options", "size": "1 lot"},
    "proposer_v5_dt25": {"label": "Sensex V5 2.5%", "instrument": "SENSEX options", "size": "100 lots"},
    "proposer_v6_dt25": {"label": "Sensex 2.5% V6", "instrument": "SENSEX options", "size": "100 lots"},
    "proposer_v6_dt25_f125": {"label": "Sensex 2.5% V6 · floor 125", "instrument": "SENSEX options", "size": "100 lots"},
    "proposer_v6_dt25_ivh": {"label": "Sensex 2.5% V6 · IV half", "instrument": "SENSEX options", "size": "100 or 50 lots"},
    "proposer_nifty_v5": {"label": "Nifty Scalper V1", "instrument": "NIFTY options", "size": "Rs 12L a trade"},
    "proposer_nifty_v3": {"label": "Nifty Scalper V3", "instrument": "NIFTY options", "size": "Rs 12L a trade, prints every 3 min"},
    "proposer_nifty_v3_reverse": {"label": "Nifty Scalper V3 Reverse", "instrument": "NIFTY options", "size": "Rs 12L a trade, opposite option to V3"},
    "proposer_nifty_v3_pclock": {"label": "Nifty Scalper V3 (Pramanaa timing)", "instrument": "NIFTY options", "size": "Rs 12L a trade, simulated"},
    "proposer_nifty_v4": {"label": "Nifty Scalper V4", "instrument": "NIFTY options", "size": "Rs 12L a trade, prints every 3 min, entry blocks"},
    "proposer_nifty_v4_dt25": {"label": "Nifty Scalper V4 2.5%", "instrument": "NIFTY options", "size": "Rs 12L a trade, 2.5% day target"},
    "proposer_nifty_scalper_v5": {"label": "Nifty Scalper V5", "instrument": "NIFTY options", "size": "Rs 12L a trade, 2.5% day target and spot floor"},
    "proposer_nifty_scalper_v5_guard": {"label": "Nifty Scalper V5 guard", "instrument": "NIFTY options", "size": "Rs 12L a trade, V5 + 1 loss a day, 40-pt floor, VIX 16 gate"},
    "proposer_nifty_scalper_v5_guard_sd": {"label": "Nifty Scalper V5 guard · stand-down", "instrument": "NIFTY options", "size": "Rs 12L a trade, V5 guard + stop for the day on a forming candle against the entry"},
    "proposer_nifty_v4_fc": {"label": "Nifty Scalper V4 1.5% · fixed clock", "instrument": "NIFTY options", "size": "Rs 12L a trade, 1.5% day target, prints at 30 s, stop after 2 losses"},
    "proposer_nifty_v4_dt25_fc": {"label": "Nifty Scalper V4 2.5% · fixed clock", "instrument": "NIFTY options", "size": "Rs 12L a trade, 2.5% day target, prints at 30 s, stop after 2 losses"},
    "proposer_v3_dt35_clock": {"label": "Sensex V3 3.5% · Pramanaa timing", "instrument": "SENSEX options",
                               "size": "100 lots"},
    "nifty_expiry_sale_A": {"label": "Expiry straddle sale A", "instrument": "NIFTY options, expiry days",
                            "size": "1 lot per leg", "tab": "nifty_expiry_sale"},
    "nifty_expiry_sale_B": {"label": "Expiry straddle sale B", "instrument": "NIFTY options, expiry days",
                            "size": "1 lot per leg", "tab": "nifty_expiry_sale"},
    "nifty_expiry_sale_B50": {"label": "Expiry straddle sale B50 (pair stop)", "instrument": "NIFTY options, expiry days",
                              "size": "1 lot per leg", "tab": "nifty_expiry_sale"},
    "nifty_tuesday_put": {"label": "NIFTY Tuesday put", "instrument": "NIFTY options, Tuesdays", "size": "1 lot"},
    "expiry_strangle": {"label": "Far-OTM expiry strangle", "instrument": "NIFTY + SENSEX options, expiries",
                        "size": "1 lot a leg"},
    "expiry_strangle_n2_k3": {"label": "NIFTY 2-day strangle 3σ", "instrument": "NIFTY options, expiries",
                              "size": "1 lot a leg", "tab": "expiry_strangle_n2"},
    "expiry_strangle_n2_k35": {"label": "NIFTY 2-day strangle 3.5σ", "instrument": "NIFTY options, expiries",
                               "size": "1 lot a leg", "tab": "expiry_strangle_n2"},
    "pm_low": {"label": "Portfolio Low · 2.5σ strangle", "instrument": "NIFTY + SENSEX options, expiries",
               "size": "Rs 1 Cr · 30 lots a leg"},
    "pm_low275": {"label": "Portfolio Low · 2.75σ strangle", "instrument": "NIFTY + SENSEX options, expiries",
                  "size": "Rs 1 Cr · 45 lots a leg"},
    "pm_mid": {"label": "Portfolio Mid · ATM straddle", "instrument": "NIFTY + SENSEX options, expiries",
               "size": "Rs 1 Cr · 30 lots a leg"},
    "pm_high": {"label": "Portfolio High · iron condor", "instrument": "NIFTY + SENSEX options, expiries",
                "size": "Rs 1 Cr · 140 NIFTY / 147 SENSEX lots a leg"},
    "crudem_combo": {"label": "CRUDEOILM Combo (6 rules)", "instrument": "CRUDEOILM futures", "size": "1 lot · 10 barrels"},
    "crudem_trailing": {"label": "CRUDEOILM Combo · trailing (simulated)", "instrument": "CRUDEOILM futures", "size": "1 lot · 10 barrels"},
    "gold_cci": {"label": "GOLD CCI short", "instrument": "GOLD futures", "size": "1 lot"},
    "gold_cci_v2": {"label": "Gold CCI V2 · 3%", "instrument": "GOLD futures", "size": "1 lot · 3% daily net target"},
    "gold_breakout_champion": {"label": "Gold breakout · Champion", "instrument": "GOLD futures", "size": "1 lot · 1 kg", "tab": "gold_breakout"},
    "gold_breakout_refined": {"label": "Gold breakout · Refined", "instrument": "GOLD futures", "size": "1 lot · 1 kg", "tab": "gold_breakout"},
    "gold_breakout_refresh80": {"label": "Gold breakout · Monthly refresh 80%", "instrument": "GOLD futures", "size": "1 lot · 1 kg", "tab": "gold_breakout"},
    "infy_tcs_pair": {"label": "INFY / TCS pair", "instrument": "INFY and TCS shares", "size": "Rs 10 lakh a leg"},
    "risk_core": {"label": "Risk core · trend × vol", "instrument": "NIFTY, BANK NIFTY, BTC, ETH, crude",
                  "size": "Rs 10 lakh, five sleeves"},
    "crypto_xs": {"label": "Crypto taker imbalance", "instrument": "Binance USDT perpetuals", "size": "$100,000 simulated equity"},
    "crypto_xs_trend": {"label": "Crypto trend · BTC/ETH", "instrument": "Binance BTC/ETH perpetuals", "size": "$100,000 simulated equity"},
    "crypto_xs_combo": {"label": "Crypto taker + trend", "instrument": "Binance USDT perpetuals", "size": "$100,000 simulated equity"},
    "crypto_xs_flowcash": {"label": "Crypto flow + cash trend", "instrument": "Binance USDT perpetuals, crypto contracts",
                           "size": "$100,000 simulated equity"},
    "crypto_xs_c": {"label": "Crypto taker imbalance · crypto only", "instrument": "Binance USDT perpetuals, crypto contracts",
                    "size": "$100,000 simulated equity"},
}


def _rows(conn, sql: str, params=()) -> list[dict]:
    cur = conn.execute(sql, params)
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _f(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _card(key: str, meta: dict, daily: list[dict], today: str, *, capital: float | None, position: str = "Flat",
          open_net: float = 0.0, trades: int | None = None, kind: str = "Simulated", **more) -> dict:
    total = sum(d["net"] for d in daily)
    active = [d for d in daily if d["net"] != 0]
    wins = [d for d in active if d["net"] > 0]
    card = {
        "key": key, **meta, "status": "Running", "kind": kind,
        "today_net": round(sum(d["net"] for d in daily if d["trade_date"] == today), 2),
        "position": position, "open_net": round(open_net, 2), "total_net": round(total, 2),
        "capital": round(capital, 2) if capital else None,
        "return_pct": round(100 * total / capital, 2) if capital else None,
        "win_days": len(wins), "active_days": len(active),
        "win_pct": round(100 * len(wins) / len(active)) if active else None,
        "sessions": len(daily), "last_date": max((d["trade_date"] for d in daily), default=None), **more,
    }
    if trades is not None:
        card["trades"] = trades
    return card


def _proposer(conn, key: str, today: str) -> dict:
    daily = [{"trade_date": r["trade_date"], "net": _f(r["net_rs"])} for r in _rows(
        conn, f"SELECT trade_date, net_rs FROM {key}_daily WHERE status IN ('closed','no_trade','live')")]
    trades = _rows(conn, f"SELECT * FROM {key}_trades")
    held = [t for t in trades if t["trade_date"] == today and not t["exit_ts"]]
    from labs.services.capital_metrics import peak_deployed_capital
    from labs.services.strategy_report import SOURCES, normalized_trades
    capital = peak_deployed_capital(normalized_trades(trades, SOURCES[key], key))
    return _card(key, MORE_BOOKS[key], daily, today, capital=capital,
                 position=f"Long {held[-1]['side']}" if held else "Flat",
                 trades=sum(1 for t in trades if t["exit_ts"]))


def _sx_alpha(conn, key: str, today: str) -> dict:
    daily = [{"trade_date": r["trade_date"], "net": _f(r["net_rs"])} for r in _rows(
        conn, f"SELECT trade_date, net_rs FROM {key}_daily WHERE status IN ('traded','no_trade','live','partial_quotes')")]
    trades = _rows(conn, f"SELECT trade_date, side, status, entry_ask, qty FROM {key}_trades")
    held = [t for t in trades if t["trade_date"] == today and t["status"] == "open"]
    capital = max((_f(t["entry_ask"]) * _f(t["qty"]) for t in trades), default=0.0)
    return _card(key, MORE_BOOKS[key], daily, today, capital=capital,
                 position=f"Long {held[-1]['side']}" if held else "Flat",
                 trades=sum(1 for t in trades if t["status"] == "closed"))


def _bn_alpha(conn, today: str) -> dict:
    daily = [{"trade_date": r["trade_date"], "net": _f(r["net_rs"])} for r in _rows(
        conn, "SELECT trade_date, net_rs FROM bn_alpha_daily WHERE status IN ('traded','no_trade','live','partial_quotes')")]
    trades = _rows(conn, "SELECT trade_date, side, status, entry_ask, qty FROM bn_alpha_trades")
    held = [t for t in trades if t["trade_date"] == today and t["status"] == "open"]
    capital = max((_f(t["entry_ask"]) * _f(t["qty"]) for t in trades), default=0.0)
    return _card("bn_alpha", MORE_BOOKS["bn_alpha"], daily, today, capital=capital,
                 position=f"Long {held[-1]['side']}" if held else "Flat",
                 trades=sum(1 for t in trades if t["status"] == "closed"))


def _expiry_sale(conn, book: str, today: str) -> dict:
    key = f"nifty_expiry_sale_{book}"
    rows = _rows(conn, "SELECT trade_date, status, strike, net_rs, capital_required_rs FROM nifty_expiry_sale_trades "
                       "WHERE book=?", (book,))
    daily = [{"trade_date": r["trade_date"], "net": _f(r["net_rs"])} for r in rows if r["status"] == "closed"]
    held = [r for r in rows if r["status"] == "open"]
    return _card(key, MORE_BOOKS[key], daily, today,
                 capital=max((_f(r["capital_required_rs"]) for r in rows), default=0.0),
                 position=f"Short {held[-1]['strike']} straddle" if held else "Flat",
                 open_net=sum(_f(r["net_rs"]) for r in held), trades=len(daily),
                 note=f"{sum(1 for r in rows if r['status'] == 'skipped')} expiry days skipped for lack of quotes")


def _expiry_strangle(conn, today: str) -> dict:
    from labs.engine.expiry_strangle_tracker import PRIMARY, retirement
    rows = _rows(conn, "SELECT und, expiry, variant, fill, status, period, net_rs, notional_rs, margin_rs, net_bps, entry_date "
                       "FROM expiry_strangle_events")
    if not rows:
        raise sqlite3.OperationalError("expiry_strangle not built yet")
    book = [r for r in rows if (r["variant"], r["fill"]) == PRIMARY and r["status"] == "closed"]
    by_day: dict = {}
    for r in book:
        by_day[r["expiry"]] = by_day.get(r["expiry"], 0.0) + _f(r["net_rs"])
    ret = retirement(rows)
    research = [r for r in book if r["period"] == "research"]
    forward = [r for r in book if r["period"] == "forward"]
    worst = min(book, key=lambda r: _f(r["net_rs"])) if book else None
    note = (f"Research {len(research)} events, Rs {sum(_f(r['net_rs']) for r in research):,.0f}; forward {len(forward)}, "
            f"Rs {sum(_f(r['net_rs']) for r in forward):,.0f}. "
            + (f"Worst {worst['und']} {worst['expiry']} Rs {_f(worst['net_rs']):,.0f} ({_f(worst['net_bps']):+.1f} bps). " if worst else "")
            + f"Retirement: {ret['verdict']} ({ret['n']}/{ret['of']} forward events).")
    margin = max((_f(r["margin_rs"]) for r in book), default=0.0)
    return _card("expiry_strangle", MORE_BOOKS["expiry_strangle"], [{"trade_date": d, "net": n} for d, n in sorted(by_day.items())],
                 today, capital=margin, position="Flat between expiries", trades=len(book), note=note)


def _strangle_n2(conn, variant: str, today: str) -> dict:
    key = f"expiry_strangle_{variant}"
    rows = _rows(conn, "SELECT expiry, status, period, net_rs, net_bps, margin_rs FROM expiry_strangle_n2_events "
                       "WHERE variant=?", (variant,))
    if not rows:
        raise sqlite3.OperationalError(f"{key} not built yet")
    closed = sorted((r for r in rows if r["status"] == "closed"), key=lambda r: r["expiry"])
    parts = []
    for per in ("backtest", "backfill", "forward"):
        sel = [r for r in closed if r["period"] == per]
        parts.append(f"{per} {len(sel)} events, Rs {sum(_f(r['net_rs']) for r in sel):,.0f}")
    worst = min(closed, key=lambda r: _f(r["net_bps"])) if closed else None
    note = ("; ".join(parts) + ". Backtest = NSE daily closes (Jan 2025 to May 2026), backfill = bid/ask replay, "
            "forward = entries from 30 Nov 2026."
            + (f" Worst {worst['expiry']} Rs {_f(worst['net_rs']):,.0f} ({_f(worst['net_bps']):+.1f} bps)." if worst else ""))
    return _card(key, MORE_BOOKS[key], [{"trade_date": r["expiry"], "net": _f(r["net_rs"])} for r in closed], today,
                 capital=max((_f(r["margin_rs"]) for r in closed), default=0.0),
                 position="Flat between expiries", trades=len(closed), note=note)


def _portfolio(conn, book: str, today: str) -> dict:
    from labs.engine.portfolio_mgmt import BOOKS, CAPITAL, FUND_WEEK, open_rows, summary, weekly
    key = f"pm_{book}"
    rows = _rows(conn, "SELECT und, expiry, status, period, net_rs FROM portfolio_mgmt_events WHERE book=?", (book,))
    if not rows:
        raise sqlite3.OperationalError(f"{key} not built yet")
    parts = []
    late = "forward_from" in BOOKS[book]                               # added 2 Jan 2027
    for per, label in (("backtest", "backfill on research prices (Dec 2025 - May 2026)"),
                       ("backfill", f"backfill on the bid/ask archive (Jun - {'31 Dec' if late else '3 Dec'} 2026)"),
                       ("forward", f"forward from {'4 Jan 2027' if late else '4 Dec 2026'}")):
        sm = summary([r for r in rows if r["period"] == per])
        parts.append(f"{label}: {sm['events']} events, Rs {sm.get('net_rs', 0):,.0f}")
    al = summary(rows)
    note = (f"BACKFILLED: everything before {'4 Jan 2027' if late else '4 Dec 2026'} was replayed after the fact, not traded live. " + "; ".join(parts)
            + (f". Total Rs {al['net_rs']:,.0f} over {al['weeks']} traded weeks (average Rs {al['net_rs'] / al['weeks']:,.0f} a week)."
               f" Worst week Rs {al['worst_week_rs']:,.0f}. Options P&L only; the liquid fund (Rs {FUND_WEEK:,.0f} a week) "
               "is not included." if al.get("events") else "."))
    try:
        held = [r for r in open_rows(conn, book) if r["status"] == "open" and not r.get("booked_on")]
    except sqlite3.OperationalError:                                  # the paper loop has not made the table yet
        held = []
    position = "Open: " + ", ".join(f"{r['und']} expiring {r['expiry']}" for r in held) if held else "Flat"
    return _card(key, MORE_BOOKS[key], weekly(rows), today, capital=CAPITAL, position=position,
                 trades=al.get("events", 0), note=note, backfilled=True)


def _tuesday_put(conn, today: str) -> dict:
    from labs.engine.nifty_tuesday_put_tracker import QTY, retirement
    rows = _rows(conn, "SELECT trade_date, status, sample, strike, bought, net_rs FROM nifty_tuesday_put_trades")
    closed = [r for r in rows if r["status"] == "closed"]
    held = [r for r in rows if r["status"] == "open"]
    ret = retirement(rows)
    sample = sum(_f(r["net_rs"]) for r in closed if r["sample"] == "research sample")
    return _card("nifty_tuesday_put", MORE_BOOKS["nifty_tuesday_put"],
                 [{"trade_date": r["trade_date"], "net": _f(r["net_rs"])} for r in closed], today,
                 capital=max((_f(r["bought"]) * QTY for r in rows), default=0.0),
                 position=f"Long {held[-1]['strike']} put" if held else "Flat",
                 open_net=sum(_f(r["net_rs"]) for r in held), trades=len(closed),
                 note=(f"Forward Tuesdays {ret['n']} / {ret['of']}, net Rs {ret['net_rs']:,.0f}"
                       f"{' - retire' if ret['verdict'] == 'retire' else ''}; research sample Rs {sample:,.0f}"))


def _mcx(conn, key: str, today: str) -> dict:
    rows = _rows(conn, f"SELECT trade_date, net_rs, n_trades, open_trades FROM {key}_daily ORDER BY trade_date")
    daily = [{"trade_date": r["trade_date"], "net": _f(r["net_rs"])} for r in rows]
    is_open = bool(rows and int(rows[-1]["open_trades"] or 0))
    from labs.services.capital_metrics import capital_summary
    from labs.services.strategy_report import SOURCES, normalized_trades
    capital = capital_summary(normalized_trades(_rows(conn,f'SELECT * FROM {key}_trades'),SOURCES[key],key))
    return _card(key, MORE_BOOKS[key], daily, today, **capital, position="Open 1 lot" if is_open else "Flat",
                 trades=sum(int(r["n_trades"] or 0) for r in rows) - int(is_open))


def _gold_v2(conn, today: str) -> dict:
    card = _mcx(conn, "gold_cci_v2", today)
    latest = _rows(conn, "SELECT status,error FROM gold_cci_v2_daily ORDER BY trade_date DESC LIMIT 1")
    card["note"] = "3% daily net target; skip bullish 15m DI14 or a middle-band upcross"
    if card.get("capital_estimated"):
        card["capital_basis"] = "Estimated peak margin from frozen session broker quotes"
    if not latest:
        card.update(status="Waiting", position="No V2 sessions yet")
    elif latest[0]["status"] == "blocked_margin":
        card.update(status="Blocked", position="Waiting for margin", note=latest[0]["error"])
    return card


def _pair(conn, today: str) -> dict:
    trades = _rows(conn, "SELECT entry_date, exit_date, long_leg, short_leg, net_rs, status, notional FROM infy_tcs_pair_trades")
    days = _rows(conn, "SELECT trade_date, mtm_rs FROM infy_tcs_pair_days ORDER BY trade_date")
    closed = [t for t in trades if t["status"] != "open" and t["exit_date"]]
    by_day = {d["trade_date"]: 0.0 for d in days}
    for t in closed:
        by_day[t["exit_date"]] = by_day.get(t["exit_date"], 0.0) + _f(t["net_rs"])
    daily = [{"trade_date": d, "net": n} for d, n in sorted(by_day.items())]
    held = [t for t in trades if t["status"] == "open"]
    return _card("infy_tcs_pair", MORE_BOOKS["infy_tcs_pair"], daily, today,
                 capital=2 * max((_f(t["notional"]) for t in trades), default=0.0) or None,
                 position=f"Long {held[-1]['long_leg']} / short {held[-1]['short_leg']}" if held else "Flat",
                 open_net=_f(days[-1]["mtm_rs"]) if held and days else 0.0, trades=len(closed))


def _risk_core(conn, today: str) -> dict:
    from labs.engine.risk_core_tracker import CAPITAL, summary
    s = summary(conn)
    if not s:
        raise sqlite3.OperationalError("risk_core not built yet")
    rows = _rows(conn, "SELECT trade_date, net_rs FROM risk_core_days ORDER BY trade_date")
    held = " · ".join(f"{x['label']} {x.get('held') or 0:.2f}" for x in s["sleeves"])
    r, f = s["research"], s["forward"]
    note = (f"Research to {r['to']}: Rs {r['net_rs']:,.0f}, worst fall {100 * r['worst_fall']:.1f}%. "
            f"Forward from {f['from']}: Rs {f['net_rs']:,.0f}, worst fall {100 * f['worst_fall']:.1f}%. "
            f"Rolling 2-year Sharpe {s['rolling_2y_sharpe']:.2f}. Protection {s['status']} "
            f"(broken beyond {100 * s['broken_at']:.0f}%). Through {s['through']}.")
    return _card("risk_core", MORE_BOOKS["risk_core"], [{"trade_date": x["trade_date"], "net": _f(x["net_rs"])} for x in rows],
                 today, capital=CAPITAL, position=f"Held {held}", note=note)


def _crypto(conn, today: str, key: str = "crypto_xs") -> dict:
    rows = _rows(conn, f"SELECT decision_date, net, equity FROM {key}_daily WHERE complete=1 ORDER BY decision_date")
    daily, prev = [], None
    for r in rows:
        equity = _f(r["equity"])
        start = prev if prev is not None else (equity / (1 + _f(r["net"])) if (1 + _f(r["net"])) else equity)
        daily.append({"trade_date": r["decision_date"], "net": equity - start})
        prev = equity
    first = (_f(rows[0]["equity"]) / (1 + _f(rows[0]["net"]))) if rows and (1 + _f(rows[0]["net"])) else None
    account = conn.execute(f"SELECT 1 FROM sqlite_master WHERE name='{key}_account_daily'").fetchone()
    provisional = False
    if account:
        import json
        rows = [json.loads(r[0]) for r in conn.execute(f"SELECT payload FROM {key}_account_daily ORDER BY decision_date")]
        provisional = any(r.get("equity_provisional") for r in rows)
        daily, prev, first = [], 100_000.0, 100_000.0
        for row in rows:
            if row["complete"]:
                daily.append({"trade_date": row["decision_date"], "net": row["equity"] - prev})
                prev = row["equity"]
    last = daily[-1]["trade_date"] if daily else None
    note = (f"Latest completed UTC decision: {last or 'none'}; hold runs 01:00 UTC to next-day 01:00 UTC. "
            "Today is unavailable until that hold is complete; archive publication can lag.")
    if provisional:
        note += " Equity is provisional because a historical quote or settlement is unresolved."
    if key == "crypto_xs_flowcash":
        from labs.engine.crypto_flowcash_tracker import FORWARD_FROM
        note = f"On test from {FORWARD_FROM}; positions never above 1.5 times the account. " + note
    if key == "crypto_xs_c":
        note = ("Same rule, Binance TradFi perpetuals (stocks, ETFs, commodities) left out. Defined 18 Oct 2026 after "
                "seeing the data; only decisions from 19 Oct are its test. " + note)
    return _card(key, MORE_BOOKS[key], daily, today, capital=first,
                 position="Daily archive replay", usd=True, status="Pending data", today_unavailable=True, note=note)


def _dry_runner(key: str, label: str, instrument: str, table: str, tab: str, today: str) -> dict:
    from storage.live_db import get_live_conn
    conn = get_live_conn()
    try:
        trades = _rows(conn, f"SELECT * FROM {table}_trades WHERE book='dry'")
        held = _rows(conn, f"SELECT 1 FROM {table}_position LIMIT 1")
    finally:
        conn.close()
    by_day: dict[str, float] = {}
    for t in trades:
        if t["exit_ts"]:
            by_day[t["trade_date"]] = by_day.get(t["trade_date"], 0.0) + _f(t["net_rs"])
    daily = [{"trade_date": d, "net": n} for d, n in sorted(by_day.items())]
    from labs.services.capital_metrics import capital_summary
    from labs.services.strategy_report import DRY_SOURCES, normalized_trades
    capital = capital_summary(normalized_trades(trades,DRY_SOURCES[tab],tab))
    return _card(key, {"label": label, "instrument": instrument, "size": "1 lot", "tab": tab}, daily, today,
                 **capital, position="Open 1 lot" if held else "Flat",
                 trades=sum(1 for t in trades if t["exit_ts"]), kind="Dry run",
                 note="Real-time runner on live prices; it places no orders")


def _real_money() -> list[dict]:
    """Status only: which real-money runners have an account armed. No amounts and no account
    names - this page is open without a login; the figures are on the Live Trading page."""
    from storage.live_db import get_live_conn
    conn = get_live_conn()
    try:
        rows = _rows(conn, "SELECT conn_id, key, value FROM live_config WHERE key IN ('mode','strategy_version')")
    finally:
        conn.close()
    conns: dict[str, dict] = {}
    for r in rows:
        conns.setdefault(r["conn_id"], {})[r["key"]] = r["value"]
    groups = {"live_proposer": ("SENSEX Proposer (real money)", "SENSEX options", []),
              "live_nifty": ("NIFTY trading (real money)", "NIFTY options", []),
              "live_gold": ("Gold CCI V2 (real money)", "GOLD futures", [])}
    for c in conns.values():
        version = str(c.get("strategy_version") or "")
        which = ("live_gold" if version == "gold_cci_v2" else "live_nifty" if version.startswith("proposer_nifty")
                 else "live_proposer" if version.startswith("proposer") else "live_nifty")
        groups[which][2].append(str(c.get("mode") or "DISARMED"))
    cards = []
    for key, (label, instrument, modes) in groups.items():
        armed, dry = modes.count("LIVE_ARMED"), modes.count("DRY_RUN")
        status = "Armed" if armed else ("Dry run" if dry else "Stopped")
        cards.append({"key": key, "label": label, "instrument": instrument,
                      "size": f"{len(modes)} account{'s' if len(modes) != 1 else ''}", "status": status, "kind": "Live",
                      "no_figures": True, "href": "/live",
                      "note": f"{armed} armed, {dry} on dry run, {len(modes) - armed - dry} stopped. "
                              "Trades and P&L are on the Live Trading page (login)."})
    return cards


def more_cards(conn: sqlite3.Connection, today: str, skip=None) -> list[dict]:
    builders = {
        "proposer_px": lambda: _proposer(conn, "proposer_px", today),
        "proposer_v3": lambda: _proposer(conn, "proposer_v3", today),
        "proposer_v3_dt35": lambda: _proposer(conn, "proposer_v3_dt35", today),
        "proposer_v4": lambda: _proposer(conn, "proposer_v4", today),
        "proposer_v5": lambda: _proposer(conn, "proposer_v5", today),
        "bn_alpha": lambda: _bn_alpha(conn, today),
        "bn_selective": lambda: _sx_alpha(conn, "bn_selective", today),
        "bn_alpha_guard": lambda: _sx_alpha(conn, "bn_alpha_guard", today),
        "bn_selective_guard": lambda: _sx_alpha(conn, "bn_selective_guard", today),
        "sx_pc400": lambda: _sx_alpha(conn, "sx_pc400", today),
        "sx_open1400": lambda: _sx_alpha(conn, "sx_open1400", today),
        "nna_v1": lambda: _sx_alpha(conn, "nna_v1", today),
        "nifty_omega": lambda: _sx_alpha(conn, "nifty_omega", today),
        "nifty_omega_v2": lambda: _sx_alpha(conn, "nifty_omega_v2", today),
        "omega_chop_half": lambda: _sx_alpha(conn, "omega_chop_half", today),
        "omega_fade_streak": lambda: _sx_alpha(conn, "omega_fade_streak", today),
        "omega_loss_cut": lambda: _sx_alpha(conn, "omega_loss_cut", today),
        "nna_c1": lambda: _sx_alpha(conn, "nna_c1", today),
        "nna_c2": lambda: _sx_alpha(conn, "nna_c2", today),
        "nna_c3": lambda: _sx_alpha(conn, "nna_c3", today),
        "oi_unwind_nifty": lambda: _sx_alpha(conn, "oi_unwind_nifty", today),
        "oi_unwind_sensex": lambda: _sx_alpha(conn, "oi_unwind_sensex", today),
        "proposer_v5_dt25": lambda: _proposer(conn, "proposer_v5_dt25", today),
        "proposer_v6_dt25": lambda: _proposer(conn, "proposer_v6_dt25", today),
        "proposer_v6_dt25_f125": lambda: _proposer(conn, "proposer_v6_dt25_f125", today),
        "proposer_v6_dt25_ivh": lambda: _proposer(conn, "proposer_v6_dt25_ivh", today),
        "proposer_nifty_v5": lambda: _proposer(conn, "proposer_nifty_v5", today),
        "proposer_nifty_v3": lambda: _proposer(conn, "proposer_nifty_v3", today),
        "proposer_nifty_v3_reverse": lambda: _proposer(conn, "proposer_nifty_v3_reverse", today),
        "proposer_nifty_v3_pclock": lambda: _proposer(conn, "proposer_nifty_v3_pclock", today),
        "proposer_nifty_v4": lambda: _proposer(conn, "proposer_nifty_v4", today),
        "proposer_nifty_v4_dt25": lambda: _proposer(conn, "proposer_nifty_v4_dt25", today),
        "proposer_nifty_scalper_v5": lambda: _proposer(conn, "proposer_nifty_scalper_v5", today),
        "proposer_nifty_scalper_v5_guard": lambda: _proposer(conn, "proposer_nifty_scalper_v5_guard", today),
        "proposer_nifty_scalper_v5_guard_sd": lambda: _proposer(conn, "proposer_nifty_scalper_v5_guard_sd", today),
        "proposer_nifty_v4_fc": lambda: _proposer(conn, "proposer_nifty_v4_fc", today),
        "proposer_nifty_v4_dt25_fc": lambda: _proposer(conn, "proposer_nifty_v4_dt25_fc", today),
        "proposer_v3_dt35_clock": lambda: _proposer(conn, "proposer_v3_dt35_clock", today),
        "nifty_expiry_sale_A": lambda: _expiry_sale(conn, "A", today),
        "nifty_expiry_sale_B": lambda: _expiry_sale(conn, "B", today),
        "nifty_expiry_sale_B50": lambda: _expiry_sale(conn, "B50", today),
        "nifty_tuesday_put": lambda: _tuesday_put(conn, today),
        "expiry_strangle": lambda: _expiry_strangle(conn, today),
        "expiry_strangle_n2_k3": lambda: _strangle_n2(conn, "n2_k3", today),
        "expiry_strangle_n2_k35": lambda: _strangle_n2(conn, "n2_k35", today),
        "pm_low": lambda: _portfolio(conn, "low", today),
        "pm_low275": lambda: _portfolio(conn, "low275", today),
        "pm_mid": lambda: _portfolio(conn, "mid", today),
        "pm_high": lambda: _portfolio(conn, "high", today),
        "crudem_combo": lambda: _mcx(conn, "crudem_combo", today),
        "crudem_trailing": lambda: _mcx(conn, "crudem_trailing", today),
        "gold_cci": lambda: _mcx(conn, "gold_cci", today),
        "gold_cci_v2": lambda: _gold_v2(conn, today),
        "infy_tcs_pair": lambda: _pair(conn, today),
        "risk_core": lambda: _risk_core(conn, today),
        "crypto_xs": lambda: _crypto(conn, today),
        "crypto_xs_c": lambda: _crypto(conn, today, "crypto_xs_c"),
        "crypto_xs_trend": lambda: _crypto(conn, today, "crypto_xs_trend"),
        "crypto_xs_combo": lambda: _crypto(conn, today, "crypto_xs_combo"),
        "crypto_xs_flowcash": lambda: _crypto(conn, today, "crypto_xs_flowcash"),
    }
    skip = skip or (lambda key, tab: False)
    cards = []
    for key, build in builders.items():
        if skip(key, MORE_BOOKS[key].get("tab")):
            continue
        try:
            cards.append(build())
        except sqlite3.OperationalError as exc:                 # table not created yet
            cards.append({"key": key, **MORE_BOOKS[key], "status": "Waiting", "kind": "Simulated", "error": str(exc)})
    for args in (("dry_crudem", "CRUDEOILM Combo (dry run)", "CRUDEOILM futures", "live_crudem", "crudem_combo"),
                 ("dry_gold", "GOLD CCI short (dry run)", "GOLDM futures", "live_gold", "gold_cci")):
        if skip(args[0], args[4]):
            continue
        try:
            cards.append(_dry_runner(*args, today))
        except Exception as exc:                                # noqa: BLE001 - live.db absent or no tables yet
            cards.append({"key": args[0], "label": args[1], "instrument": args[2], "size": "1 lot", "tab": args[4],
                          "status": "Waiting", "kind": "Dry run", "error": str(exc)})
    from labs.engine.gold_breakout_paper import tab_data as gold_breakout_data
    try:
        for book in gold_breakout_data()["books"]:
            key = "gold_breakout_" + book["key"]
            if skip(key, "gold_breakout"):
                continue
            rows = book["rows"]
            stats = book["market"]
            daily = [{"trade_date": r["trade_date"], "net": (r.get("market") or {}).get("net") or 0}
                     for r in rows if r["market_session"]]
            opened = next((r for r in rows if r["status"] == "open"), None)
            card = _card(key, MORE_BOOKS[key], daily, today, capital=None, kind="Simulated",
                         position=("Long" if opened["market"]["side"]==1 else "Short") if opened else "Flat",
                         trades=stats["trades"])
            card.update(status="Halted" if book["halt"] else "Running" if rows else "Waiting",
                        active_days=stats["trades"], win_pct=stats["win_traded"], win_days=stats["wins"],
                        note=f"Win of all market days: {stats['win_all']}% · {stats['no_trade']} no-trade days" if stats["days"] else "Awaiting forward observations")
            cards.append(card)
    except Exception as exc:
        for key in ("gold_breakout_champion", "gold_breakout_refined", "gold_breakout_refresh80"):
            if not skip(key, "gold_breakout"):
                cards.append({"key":key,**MORE_BOOKS[key],"status":"Waiting","kind":"Simulated","error":str(exc)})
    try:
        if not all(skip(key, None) for key in ("live_proposer", "live_nifty", "live_gold")):
            cards.extend(c for c in _real_money() if not skip(c["key"], None))
    except Exception:                                           # noqa: BLE001 - no live.db on this machine
        pass
    return cards
