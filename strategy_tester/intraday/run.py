"""Run an intraday Rule and build the same result shape the Strategy Tester page draws for daily backtests, with
intraday versions of the validation checks:

  random entries   the strategy's trades re-entered at the SAME minute of day and held the SAME number of minutes,
                   on random days, same sides and costs (does the day/condition selection beat chance?)
  walk-forward     stop / target picked on the previous 3 years' daily P&L only, traded on the next year
  sensitivity      Sharpe of daily P&L over stop x target at 0.5x .. 1.5x
  confidence       probabilistic Sharpe on daily P&L; monthly stability; bootstrap of months
"""
from __future__ import annotations

import hashlib
import math
import time as _time

import numpy as np
import pandas as pd

from .. import engine as daily_engine
from .. import validation as V
from . import engine as E
from . import store
from .rules import Rule

CAPITAL = 200_000.0                      # rupees: roughly one NIFTY futures lot's margin
_markets: dict[str, tuple[float, E.Market]] = {}


def market(symbol: str) -> E.Market:
    hit = _markets.get(symbol)
    if hit and _time.time() - hit[0] < 900:
        return hit[1]
    bars = store.load(symbol)
    try:
        vix = store.daily_vix()
    except Exception:
        vix = None
    mk = E.Market(symbol, bars, vix)
    _markets[symbol] = (_time.time(), mk)
    return mk


def _input_fingerprint(mk: E.Market, days: np.ndarray, book=None) -> str:
    digest = hashlib.sha256()

    def add(values, dtype):
        digest.update(np.ascontiguousarray(values, dtype=dtype))

    # Indicators include earlier sessions, even when only later days are traded.
    history = slice(None, int(days[-1]) + 1)
    add(days, "<i8")
    add(mk.days.asi8[history], "<i8")
    for values in (mk.o, mk.h, mk.l, mk.c, mk.vix):
        add(values[history], "<f8")
    add(mk.observed[history], "?")
    if book is not None:
        for day in mk.days[days]:
            i = book.pos[day.date()]
            add(book.strike0[i:i + 1], "<f8")
            for expiry in book.expiries[i]:
                digest.update((expiry.isoformat() if expiry else "0000-00-00").encode("ascii"))
            add(book.bid[i], "<u2")
            add(book.ask[i], "<u2")
            add(book.spot[i], "<f4")
    return digest.hexdigest()


def _sharpe(pnl: np.ndarray) -> float:
    return float(pnl.mean() / pnl.std() * math.sqrt(252)) if len(pnl) > 5 and pnl.std() > 0 else 0.0


def _grid(rule: Rule) -> tuple[str | None, list, list]:
    """x axis: the stop (or the trailing distance when there is no fixed stop); y axis: the target."""
    mults = (0.5, 0.75, 1.0, 1.25, 1.5)
    xkey = "stop" if rule.stop_pts else ("trail" if rule.trail_pts else None)
    base = rule.stop_pts or rule.trail_pts
    xs = sorted({round(base * m) for m in mults}) if xkey else [None]
    ys = sorted({round(rule.target_pts * m) for m in mults}) if rule.target_pts else [None]
    return xkey, xs, ys


def random_entries(mk: E.Market, rule: Rule, trades: list[dict], days: np.ndarray, n: int = 500, seed: int = 7) -> dict | None:
    """Same minute of day, same holding minutes, same side, random day (open to open, round-trip cost)."""
    if len(trades) < 10:
        return None
    k_in = np.array([t["k_in"] for t in trades])
    k_out = np.array([t["k_out"] for t in trades])
    sign = np.array([1 if t["side"] == "Long" else -1 for t in trades])
    o = mk.o
    cost = sum(E.COST_BPS) / 1e4
    actual = float(np.mean([t["net_pts"] for t in trades]))
    rng = np.random.default_rng(seed)
    rd = days[rng.integers(0, len(days), (n, len(trades)))]
    ein, eout = o[rd, k_in], o[rd, k_out]
    valid = np.isfinite(ein).all(axis=1) & np.isfinite(eout).all(axis=1)
    if valid.sum() < 100:
        return None
    rand = (sign * (eout[valid] - ein[valid]) - (ein[valid] + eout[valid]) * cost).mean(axis=1)
    # the strategy's own trades measured the same way (open to open, no stops credited) for a like-for-like test
    own = float(np.mean(sign * (o[[t["day"] for t in trades], k_out] - o[[t["day"] for t in trades], k_in])
                        - (o[[t["day"] for t in trades], k_in] + o[[t["day"] for t in trades], k_out]) * cost))
    if not np.isfinite(own):
        return None
    return {"trades": len(trades), "actual_avg_trade_pts": actual, "own_open_to_open_pts": own,
            "random_median_pts": float(np.median(rand)), "random_p05_pts": float(np.percentile(rand, 5)),
            "random_p95_pts": float(np.percentile(rand, 95)), "percentile": float((rand < own).mean() * 100),
            "p_value": float((rand >= own).mean()), "samples": int(valid.sum()),
            # the shared tile shows these in % of the index level
            "actual_avg_trade": own / float(np.mean([t["entry_price"] for t in trades])) * 100,
            "random_median": float(np.median(rand)) / float(np.mean([t["entry_price"] for t in trades])) * 100}


def walk_forward(mk: E.Market, rule: Rule, days: np.ndarray, ev, grid_pnl: dict, rs_per_pt: float, grid_trade_counts: dict | None = None) -> dict | None:
    years = pd.DatetimeIndex(mk.days[days]).year.to_numpy()
    uy = sorted(set(years))
    if len(uy) < 5 or not grid_pnl:
        return None
    folds, pieces, bench_pieces = [], [], []
    chosen, test_days = [], []
    for i in range(3, len(uy)):
        tr_m = (years >= uy[i - 3]) & (years < uy[i])
        te_m = years == uy[i]
        if te_m.sum() < 20 or tr_m.sum() < 100:
            continue
        best = max(grid_pnl, key=lambda key: _sharpe(grid_pnl[key][tr_m]))
        te = grid_pnl[best][te_m]
        chosen.append(best)
        dd = days[te_m]
        test_days.extend(dd)
        counts = grid_trade_counts[best][te_m] if grid_trade_counts is not None else np.zeros(len(dd), int)
        bh_pts = mk.o[dd, E.EOD_K] - mk.o[dd, 0] - (mk.o[dd, E.EOD_K] + mk.o[dd, 0]) * sum(E.COST_BPS) / 1e4
        bench_pieces.append(bh_pts)
        bh = float(np.sum(bh_pts))
        folds.append({"train_start": str(uy[i - 3]), "test_start": str(mk.days[days[te_m][0]].date()),
                      "test_end": str(mk.days[days[te_m][-1]].date()),
                      "params": {k: v for k, v in (("stop" if rule.stop_pts else "trail", best[0]), ("target", best[1])) if v is not None},
                      "train_sharpe": round(_sharpe(grid_pnl[best][tr_m]), 2), "test_sharpe": round(_sharpe(te), 2),
                      "test_trades": int(counts.sum()), "test_trade_days": int(np.count_nonzero(counts)),
                      "test_return": float(te.sum() * rs_per_pt / rule.capital * 100),
                      "bh_return": float(bh * rs_per_pt / rule.capital * 100)})
        pieces.append(te)
    if len(folds) < 2:
        return None
    idx = mk.days[test_days]
    capital = rule.capital
    pnl = pd.Series(np.concatenate(pieces) * rs_per_pt, index=idx)
    bench_pnl = pd.Series(np.concatenate(bench_pieces) * rs_per_pt, index=idx)
    oos = pnl_metrics(pnl, None, capital)
    stable = max(chosen.count(x) for x in set(chosen)) / len(chosen)
    return {"folds": folds, "train_bars": "3 years", "test_bars": "1 year",
            "oos": {**oos, "start": str(idx[0].date()), "end": str(idx[-1].date())},
            "oos_benchmark": pnl_metrics(bench_pnl, None, capital),
            "folds_positive": sum(1 for f in folds if f["test_return"] > 0),
            "folds_beat_bh": sum(1 for f in folds if f["test_return"] > f["bh_return"]),
            "param_stability": round(stable * 100, 1),
            "equity": capital + pnl.cumsum(),
            "drawdown": _dd_pct(pnl, capital)}


def _period(pnl_rs: pd.Series, kind: str, capital: float = CAPITAL) -> pd.Series:
    """P&L summed by month ("M") or year ("Y") as a share of the fixed capital (no compounding: lots stay fixed)."""
    keys = [pnl_rs.index.year, pnl_rs.index.month] if kind == "M" else [pnl_rs.index.year]
    return pnl_rs.groupby(keys).sum() / capital


def _monthly_table(mret: pd.Series, yret: pd.Series) -> dict:
    rows = []
    for y in sorted({k[0] for k in mret.index}):
        months = [None] * 12
        for (yy, mm), v in mret.items():
            if yy == y:
                months[mm - 1] = round(float(v) * 100, 2)
        rows.append({"year": int(y), "months": months, "total": round(float(yret.get(y, 0.0)) * 100, 2)})
    return {"rows": rows}


def _dd_pct(pnl_rs: pd.Series, capital: float = CAPITAL) -> pd.Series:
    cum = pnl_rs.cumsum()
    return (cum - cum.cummax().clip(lower=0)) / capital * 100


def pnl_metrics(pnl_rs: pd.Series, trades: list[dict] | None, capital: float = CAPITAL) -> dict:
    """Headline figures from daily rupee P&L on a fixed capital (intraday lots do not compound). Returns are simple
    shares of CAPITAL; drawdown is the fall from the best cumulative P&L, as a share of CAPITAL (can exceed 100%:
    the rule would have lost more than the capital)."""
    r = pnl_rs.to_numpy(float) / capital
    yrs = max((pnl_rs.index[-1] - pnl_rs.index[0]).days / 365.25, 1 / 365.25)
    cum = pnl_rs.cumsum()
    dd = _dd_pct(pnl_rs, capital)
    under = dd < 0
    longest, start = 0, None
    for t, u in under.items():
        if u and start is None:
            start = t
        elif not u and start is not None:
            longest = max(longest, (t - start).days); start = None
    if start is not None:
        longest = max(longest, (dd.index[-1] - start).days)
    sd = r.std()
    neg = r[r < 0]
    dstd = np.sqrt((neg ** 2).sum() / max(len(r), 1)) * np.sqrt(252)
    total = float(r.sum())
    annual = total / yrs
    max_dd = float(dd.min() / 100)
    m = {"total_return": total * 100, "cagr": annual * 100, "volatility": float(sd * np.sqrt(252) * 100),
         "sharpe": float(r.mean() / sd * np.sqrt(252)) if sd > 0 else 0.0,
         "sortino": float(r.mean() * 252 / dstd) if dstd > 0 else 0.0, "max_drawdown": max_dd * 100,
         "max_dd_days": int(longest), "calmar": (annual / abs(max_dd)) if max_dd < 0 else None,
         "final_equity": float(capital + cum.iloc[-1]), "years": yrs,
         "best_day": float(r.max() * 100), "worst_day": float(r.min() * 100), "max_drawdown_rs": max_dd * capital}
    if trades is not None:
        pnl_t = np.array([t["pnl"] for t in trades]) if trades else np.array([])
        ret = np.array([t["return_pct"] for t in trades]) if trades else np.array([])
        wins, losses = pnl_t[pnl_t > 0], pnl_t[pnl_t <= 0]
        m.update({"trades": len(trades), "win_rate": float(len(wins) / len(trades) * 100) if trades else None,
                  "profit_factor": float(wins.sum() / abs(losses.sum())) if len(losses) and losses.sum() != 0 else None,
                  "avg_trade": float(ret.mean()) if len(ret) else None,
                  "avg_win": float(ret[ret > 0].mean()) if (ret > 0).any() else None,
                  "avg_loss": float(ret[ret <= 0].mean()) if (ret <= 0).any() else None,
                  "best_trade": float(ret.max()) if len(ret) else None, "worst_trade": float(ret.min()) if len(ret) else None,
                  "avg_bars": float(np.mean([t["bars"] for t in trades])) if trades else None,
                  "trades_per_year": len(trades) / yrs, "exposure": float((pnl_rs != 0).mean() * 100)})
    return {k: (None if isinstance(v, float) and not np.isfinite(v) else v) for k, v in m.items()}


def _sensitivity(xlabel, xs, ylabel, ys, cells, xbase, ybase, base_sharpe) -> dict:
    flat = [v for row in cells for v in row]
    stab = sum(1 for v in flat if v is not None and v > 0 and (base_sharpe <= 0 or v >= 0.5 * base_sharpe)) / len(flat)
    return {"x_param": xlabel, "y_param": ylabel, "x_values": xs, "y_values": ys if ylabel else [], "sharpe": cells,
            "base": {"x": xbase, "y": ybase}, "stability": stab * 100}


def run_options(rule: Rule, start: str | None, end: str | None, validate: bool = True) -> dict:
    """The rule's signals traded in real options, priced on the labs one-minute option quotes."""
    from . import options as O
    meta = store.INDICES[rule.symbol]
    mk = market(rule.symbol)
    capital = rule.capital
    try:
        book = O.load(rule.symbol)
    except O.OptionsUnavailable as e:
        raise store.StoreUnavailable(str(e))
    days = O.usable_days(mk, book, start, end)
    left_out = len(mk.requested_days(start, end)) - len(days)
    first_q = book.days[0] if book.days else None
    if len(days) < 20:
        raise ValueError(f"Only {len(days)} sessions of {rule.symbol} option quotes in that period (quotes start "
                         f"{first_q}). Leave the dates out to use all of them.")
    opt = rule.option or {}
    qty = meta["lot"] * max(rule.lots, 1)
    ev = E.events(mk, rule)
    trades, pnl, stats = O.simulate(mk, rule, book, days, ev)
    unresolved = stats["unresolved_exit"]
    if unresolved:
        raise ValueError(f"Unresolved option exit for {unresolved['contract']} at {unresolved['trigger_time']}. "
                         "No executable quote appeared in the next five minutes. Performance requires a complete ledger.")
    idx = mk.days[days]
    pnl_rs = pd.Series(pnl, index=idx)
    equity = pd.Series(capital + np.cumsum(pnl), index=idx)
    cost = sum(E.COST_BPS) / 1e4
    bench_pts = mk.o[days, E.EOD_K] - mk.o[days, 0] - (mk.o[days, E.EOD_K] + mk.o[days, 0]) * cost
    bench_rs = pd.Series(bench_pts * qty, index=idx)
    bench = capital + bench_rs.cumsum()
    out_trades = [{"side": t["side"], "contract": t["contract"], "entry_time": E.stamp(mk, t["day"], t["k_in"]),
                   "exit_time": E.stamp(mk, t["day"], t["k_out"]), "entry_price": t["entry_price"],
                   "exit_price": t["exit_price"], "return_pct": t["net_rs"] / (t["entry_price"] * t["qty"]) * 100,
                   "pnl": t["net_rs"], "points": t["premium_pts"], "bars": t["k_out"] - t["k_in"],
                   "index_in": t["index_in"], "index_out": t["index_out"], "charges": t["charges"],
                   "exit_reason": t["exit_reason"]} for t in trades]
    metrics = pnl_metrics(pnl_rs, out_trades, capital)
    nt = max(len(trades), 1)
    metrics.update({"points_total": float(sum(t["premium_pts"] for t in trades)),
                    "points_per_trade": float(np.mean([t["premium_pts"] for t in trades])) if trades else None,
                    "days_traded": int((pnl != 0).sum()),
                    "winning_days": float((pnl[pnl != 0] > 0).mean() * 100) if (pnl != 0).any() else None,
                    "worst_day_rs": float(pnl.min()), "best_day_rs": float(pnl.max()), "rs_per_point": qty,
                    "charges_per_trade": float(sum(t["charges"] for t in trades) / nt),
                    "spread_at_entry": float(np.mean([t["spread_in"] for t in trades])) if trades else None,
                    "unpriced_signals": stats["unpriced"], "delayed_exits": stats["late_exit_quotes"],
                    "insufficient_capital": stats["insufficient_capital"], "excluded_sessions": left_out})
    # the same entries on the index (futures-like), same sessions: what the option wrapper costs or adds
    irule = Rule.from_dict({**rule.to_dict(), "option": None})
    itr, ipnl = E.simulate(mk, irule, days, ev)
    name = O.describe(rule)
    sell = opt.get("mode") == "sell"
    notes = [f"Option quotes: {len(days)} sessions, {mk.days[days[0]].date()} to {mk.days[days[-1]].date()}"
             + (f" ({left_out} index sessions excluded for missing index bars or option coverage)" if left_out else "") + ".",
             f"In rupees: {pnl.sum():+,.0f} over {len(trades)} trades ({pnl.sum() / nt:+,.0f} a trade, "
             f"{metrics['points_per_trade'] or 0:+.1f} premium points), worst day {pnl.min():+,.0f}. "
             f"{max(rule.lots, 1)} lot of {meta['lot']}; charges {metrics['charges_per_trade']:,.0f} a trade; bid/ask "
             f"spread at entry {metrics['spread_at_entry'] or 0:.1f} points on average.",
             f"Same entries on the index, same sessions (index exits only): {ipnl.sum():+,.0f} points over {len(itr)} "
             f"trades = Rs {ipnl.sum() * qty:+,.0f}. The difference comes from delta, time decay, the bid/ask spread "
             "and charges" + (" (option selling collects the decay)." if sell else "."),
             "Fills: " + ("sell at the bid, buy back at the ask" if sell else "buy at the ask, sell at the bid")
             + " of each minute's quote (taken a few seconds into the minute); index stops/targets touched inside a "
               "minute fill at the next minute's quote.",
             f"Walk-forward is not run: option quotes cover only {len(days)} sessions. The same rule without the "
             "option words is tested on 10 years of index data with walk-forward.",
             "Benchmark (B&H) here = buy the index at 09:15 and sell at 15:25 every day, same lot size."]
    if stats["unpriced"]:
        notes.insert(2, f"{stats['unpriced']} signals had no usable quote for the chosen contract and were skipped.")
    if stats["late_exit_quotes"]:
        notes.insert(2, f"{stats['late_exit_quotes']} exits filled on a later quote, within five minutes of the trigger.")
    if stats["insufficient_capital"]:
        notes.insert(2, f"{stats['insufficient_capital']} entries were skipped for insufficient modeled buying power.")
    if sell:
        notes.append(f"Short-option buying power uses your Rs {rule.short_margin_per_lot:,.0f} per-lot "
                     "margin assumption. Broker margin and intraday margin calls can differ.")
    result = {
        "kind": "backtest", "mode": "intraday_options", "symbol": rule.symbol, "name": meta["name"],
        "asset_class": "index", "interval": "1d", "strategy": "intraday_rule", "strategy_label": "Intraday option rule",
        "strategy_name": name,
        "strategy_description": "Intraday rule on one-minute index bars, traded in real options priced from the labs "
                                "one-minute option quotes: the contract is chosen on the entry minute's quotes, "
                                "filled at the ask / bid, index exits touched inside a minute fill at the next "
                                "minute's quote, premium exits on each minute's quote; NSE/BSE option charges. "
                                f"P&L in rupees on Rs {capital:,.0f} capital.",
        "family": "Intraday", "params": {k: v for k, v in rule.to_dict().items() if v not in (None, [], {})},
        "rule": rule.to_dict(),
        "config": {"capital": capital, "allow_short": sell, "commission_bps": None, "slippage_bps": None,
                   "stop_loss_pct": None, "take_profit_pct": None, "trailing_stop_pct": None, "position_size": 1.0},
        "period": {"start": str(idx[0].date()), "end": str(idx[-1].date())},
        "metrics": metrics, "benchmark": pnl_metrics(bench_rs, None, capital), "notes": notes,
        "benchmark_label": "Open to close daily",
        "data_fingerprint": _input_fingerprint(mk, days, book),
        "trade_evidence": V.trade_evidence(out_trades),
    }
    candles = [{"time": str(mk.days[d].date()), "open": round(float(mk.o[d, 0]), 2), "high": round(float(np.nanmax(mk.h[d])), 2),
                "low": round(float(np.nanmin(mk.l[d])), 2), "close": round(float(mk.c[d, -1]), 2)} for d in days]
    markers = [{"time": t["entry_time"].strftime("%Y-%m-%d"), "position": "belowBar" if t["side"] == "Long" else "aboveBar",
                "shape": "arrowUp" if t["side"] == "Long" else "arrowDown", "kind": "entry",
                "text": t["contract"].split(" ")[0] + " " + t["contract"].split(" ")[2]} for t in out_trades[-400:]]
    result["series"] = {"equity": daily_engine._line(equity, False, 2), "benchmark": daily_engine._line(bench, False, 2),
                        "drawdown": daily_engine._line(_dd_pct(pnl_rs, capital), False, 2),
                        "benchmark_drawdown": daily_engine._line(_dd_pct(bench_rs, capital), False, 2),
                        "price": candles, "overlays": {}}
    result["markers"] = sorted(markers, key=lambda m: m["time"])
    result["trades"] = [{**t, "entry_time": t["entry_time"].strftime("%Y-%m-%d %H:%M"),
                         "exit_time": t["exit_time"].strftime("%Y-%m-%d %H:%M")} for t in out_trades]
    mret, yret, bmret = _period(pnl_rs, "M", capital), _period(pnl_rs, "Y", capital), _period(bench_rs, "M", capital)
    result["monthly"] = _monthly_table(mret, yret)
    result["benchmark_monthly"] = _monthly_table(bmret, _period(bench_rs, "Y", capital))
    val: dict = {"monthly": V.monthly_stability(None, capital, monthly=mret, yearly=yret, bench_monthly=bmret),
                 "sr_stats": V.sr_stats(None, returns=pnl_rs.to_numpy() / capital), "walk_forward": None}
    val["confidence"] = V.sharpe_confidence(val["sr_stats"], 1, None, 252.0)
    val["random"] = O.random_entries(mk, rule, book, trades, days)
    if validate:
        xs_def = [("stop", rule.stop_pts, "Stop (index pts)"), ("stop_pct", opt.get("stop_pct"), "Premium stop (%)"),
                  ("stop_pts", opt.get("stop_pts"), "Premium stop (pts)"),
                  ("trail", rule.trail_pts, "Trailing stop (index pts)"), ("trail_pct", opt.get("trail_pct"), "Premium trail (%)"),
                  ("trail_pts", opt.get("trail_pts"), "Premium trail (pts)")]
        ys_def = [("target", rule.target_pts, "Target (index pts)"), ("target_pct", opt.get("target_pct"), "Premium target (%)"),
                  ("target_pts", opt.get("target_pts"), "Premium target (pts)")]
        xk = next((x for x in xs_def if x[1]), None)
        yk = next((y for y in ys_def if y[1]), None)
        mults = (0.5, 0.75, 1.0, 1.25, 1.5)
        xs = sorted({round(xk[1] * m, 1) for m in mults}) if xk else [None]
        ys = sorted({round(yk[1] * m, 1) for m in mults}) if yk else [None]
        if len(xs) * len(ys) > 1:
            cells = []
            for y in ys:
                row = []
                for x in xs:
                    ov = {}
                    if xk:
                        ov[xk[0]] = x
                    if yk:
                        ov[yk[0]] = y
                    if (not xk or x == xk[1]) and (not yk or y == yk[1]):
                        row.append(round(_sharpe(pnl), 2))
                    else:
                        _, alt_pnl, diagnostics = O.simulate(mk, rule, book, days, ev, ov)
                        row.append(None if diagnostics["unresolved_exit"] else round(_sharpe(alt_pnl), 2))
                cells.append(row)
            result["robustness"] = {"split": None, "sensitivity": _sensitivity(
                xk[2] if xk else "-", xs, yk[2] if yk else None, ys, cells, xk[1] if xk else None,
                yk[1] if yk else None, _sharpe(pnl))}
    result["validation"] = val
    verdict = daily_engine.strategy_verdict(result)
    if len(days) < 250:
        verdict["cons"].append(f"Only {len(days)} sessions of option quotes: too short a history to rely on (no walk-forward).")
    result["verdict"] = verdict
    return result


def run(rule: Rule, start: str | None, end: str | None, validate: bool = True) -> dict:
    if rule.option:
        return run_options(rule, start, end, validate)
    capital = rule.capital
    meta = store.INDICES[rule.symbol]
    mk = market(rule.symbol)
    days = mk.slice_days(start, end)
    excluded_sessions = len(mk.requested_days(start, end)) - len(days)
    if len(days) < 20:
        raise ValueError(f"Not enough {rule.symbol} minute history in the requested period.")
    rs_per_pt = meta["lot"] * max(rule.lots, 1)
    ev = E.events(mk, rule)
    trades, pnl = E.simulate(mk, rule, days, ev)
    pnl_rs = pd.Series(pnl * rs_per_pt, index=mk.days[days])
    equity = capital + pnl_rs.cumsum()
    # benchmark: buy at 09:15, sell at 15:25 every day, same costs - the plain intraday alternative
    cost = sum(E.COST_BPS) / 1e4
    bench_pts = mk.o[days, E.EOD_K] - mk.o[days, 0] - (mk.o[days, E.EOD_K] + mk.o[days, 0]) * cost
    bench = pd.Series(capital + np.cumsum(bench_pts) * rs_per_pt, index=mk.days[days])
    out_trades = [{"side": t["side"], "entry_time": E.stamp(mk, t["day"], t["k_in"]), "exit_time": E.stamp(mk, t["day"], t["k_out"]),
                   "entry_price": t["entry_price"], "exit_price": t["exit_price"],
                   "return_pct": t["net_pts"] / t["entry_price"] * 100, "pnl": t["net_pts"] * rs_per_pt,
                   "points": t["net_pts"], "bars": t["k_out"] - t["k_in"], "exit_reason": t["exit_reason"]} for t in trades]
    metrics = pnl_metrics(pnl_rs, out_trades, capital)
    metrics.update({"points_total": float(pnl.sum()), "points_per_trade": float(np.mean([t["net_pts"] for t in trades])) if trades else None,
                    "days_traded": int((pnl != 0).sum()), "winning_days": float((pnl[pnl != 0] > 0).mean() * 100) if (pnl != 0).any() else None,
                    "worst_day_pts": float(pnl.min()), "best_day_pts": float(pnl.max()), "rs_per_point": rs_per_pt,
                    "excluded_sessions": excluded_sessions})
    bench_rs = pd.Series(bench_pts * rs_per_pt, index=mk.days[days])
    bmetrics = pnl_metrics(bench_rs, None, capital)
    name = E.describe(rule)
    result = {
        "kind": "backtest", "mode": "intraday", "symbol": rule.symbol, "name": meta["name"], "asset_class": "index",
        "interval": "1d", "strategy": "intraday_rule", "strategy_label": "Intraday rule", "strategy_name": name,
        "strategy_description": "Intraday rule on one-minute bars (Kite history): decided on completed minutes, entered at "
                                "the next minute's open, stop counted first when a minute touches stop and target, "
                                f"futures costs ~{sum(E.COST_BPS):.1f} bps a side. P&L in index points x {rs_per_pt} "
                                f"(1 lot = {meta['lot']}), on Rs {capital:,.0f} capital.",
        "family": "Intraday", "params": {k: v for k, v in rule.to_dict().items() if v not in (None, [], {})},
        "rule": rule.to_dict(),
        "config": {"capital": capital, "allow_short": rule.side != "long", "commission_bps": E.COST_BPS[0],
                   "slippage_bps": E.COST_BPS[1], "stop_loss_pct": None, "take_profit_pct": None,
                   "trailing_stop_pct": None, "position_size": 1.0},
        "period": {"start": str(mk.days[days[0]].date()), "end": str(mk.days[days[-1]].date())},
        "metrics": metrics, "benchmark": bmetrics, "benchmark_label": "Open to close daily",
        "data_fingerprint": _input_fingerprint(mk, days),
        "trade_evidence": V.trade_evidence(out_trades),
        "notes": [f"In points: {pnl.sum():+,.0f} over {len(trades):,} trades ({(pnl.sum() / max(len(trades), 1)):+.1f} a trade), "
                  f"worst day {pnl.min():+,.0f}, on {int((pnl != 0).sum()):,} trading days. Rs {rs_per_pt} a point "
                  f"({max(rule.lots, 1)} lot of {meta['lot']}); percentages are of Rs {capital:,.0f} capital.",
                  "Benchmark (B&H) here = buy at 09:15 and sell at 15:25 every day, same size and costs."],
    }
    if excluded_sessions:
        result["notes"].append(f"{excluded_sessions} sessions lacked the 09:15 or 15:25 index bar and were excluded.")
    # daily candles + markers for the price chart (minute bars for years would be too many)
    candles = [{"time": str(mk.days[d].date()), "open": round(float(mk.o[d, 0]), 2), "high": round(float(np.nanmax(mk.h[d])), 2),
                "low": round(float(np.nanmin(mk.l[d])), 2), "close": round(float(mk.c[d, -1]), 2)} for d in days]
    markers = []
    for t in out_trades[-400:]:
        long_ = t["side"] == "Long"
        markers.append({"time": t["entry_time"].strftime("%Y-%m-%d"), "position": "belowBar" if long_ else "aboveBar",
                        "shape": "arrowUp" if long_ else "arrowDown", "kind": "entry", "text": "Buy" if long_ else "Short"})
    result["series"] = {"equity": daily_engine._line(equity, False, 2), "benchmark": daily_engine._line(bench, False, 2),
                        "drawdown": daily_engine._line(_dd_pct(pnl_rs, capital), False, 2),
                        "benchmark_drawdown": daily_engine._line(_dd_pct(bench_rs, capital), False, 2),
                        "price": candles, "overlays": {}}
    result["markers"] = sorted(markers, key=lambda m: m["time"])
    result["trades"] = [{**t, "entry_time": t["entry_time"].strftime("%Y-%m-%d %H:%M"),
                         "exit_time": t["exit_time"].strftime("%Y-%m-%d %H:%M")} for t in out_trades]
    mret, yret, bmret = _period(pnl_rs, "M", capital), _period(pnl_rs, "Y", capital), _period(bench_rs, "M", capital)
    result["monthly"] = _monthly_table(mret, yret)
    result["benchmark_monthly"] = _monthly_table(bmret, _period(bench_rs, "Y", capital))
    val: dict = {"monthly": V.monthly_stability(None, capital, monthly=mret, yearly=yret, bench_monthly=bmret),
                 "sr_stats": V.sr_stats(None, returns=pnl_rs.to_numpy() / capital)}
    val["confidence"] = V.sharpe_confidence(val["sr_stats"], 1, None, 252.0)
    val["random"] = random_entries(mk, rule, trades, days)
    if validate:
        xkey, xs, ys = _grid(rule)
        xbase = rule.stop_pts if xkey == "stop" else rule.trail_pts
        grid_pnl, grid_trade_counts = {}, {}
        cells = []
        for y in ys:
            row = []
            for x in xs:
                key = (x, y)
                if x == xbase and y == rule.target_pts:
                    grid_trades, p = trades, pnl
                else:
                    kw = {"target": y if y is not None else rule.target_pts}
                    if xkey == "stop":
                        kw["stop"] = x
                    elif xkey == "trail":
                        kw["trail"] = x
                    grid_trades, p = E.simulate(mk, rule, days, ev, **kw)
                grid_pnl[key] = p
                trade_days = np.asarray([trade["day"] for trade in grid_trades], dtype=int)
                grid_trade_counts[key] = np.bincount(np.searchsorted(days, trade_days), minlength=len(days))
                row.append(round(_sharpe(p), 2))
            cells.append(row)
        if len(grid_pnl) > 1:
            flat = [v for r_ in cells for v in r_]
            base = _sharpe(pnl)
            stab = sum(1 for v in flat if v > 0 and (base <= 0 or v >= 0.5 * base)) / len(flat)
            result["robustness"] = {"split": None, "sensitivity": {
                "x_param": "Stop (pts)" if xkey == "stop" else "Trailing stop (pts)",
                "y_param": "Target (pts)" if rule.target_pts else None,
                "x_values": xs, "y_values": ys if rule.target_pts else [], "sharpe": cells,
                "base": {"x": xbase, "y": rule.target_pts}, "stability": stab * 100}}
        wf = walk_forward(mk, rule, days, ev, grid_pnl, rs_per_pt, grid_trade_counts)
        if wf:
            result["series"]["walk_forward"] = daily_engine._line(wf.pop("equity"), False, 2)
            result["series"]["walk_forward_drawdown"] = daily_engine._line(wf.pop("drawdown"), False, 2)
        val["walk_forward"] = wf
        val["bootstrap"] = V.bootstrap(None, capital, monthly=mret)
    result["validation"] = val
    result["verdict"] = daily_engine.strategy_verdict(result)
    return result
