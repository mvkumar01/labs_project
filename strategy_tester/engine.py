"""Event-driven bar backtester + performance analytics."""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field, asdict

import numpy as np
import pandas as pd

from . import strategies as strat_lib
from . import validation as V
from .data import PriceData, load

DEFAULT_COSTS_BPS = {  # (commission, slippage) per side, in basis points
    "equity": (5, 2), "etf": (2, 1), "index": (2, 1), "commodity": (3, 3), "forex": (1, 1), "crypto": (10, 5),
}
# Indian statutory charges, per side, averaged over the buy and the sell (discount broker, zero delivery brokerage):
#  cash delivery: STT 0.1% each side, stamp 0.015% on the buy, NSE turnover 0.00297%, SEBI 0.0001%, GST 18% on
#                 the exchange + SEBI fees -> ~11.9 bps buy / ~10.4 bps sell -> 11.2 bps, plus 3 bps slippage;
#  index (traded as futures): STT 0.02% on the sell, stamp 0.002% on the buy, NSE 0.00173%, SEBI, GST, Rs 20 an
#                 order -> ~1.3 bps, plus 1 bp slippage.
INDIA_COSTS_BPS = {"equity": (11.2, 3), "etf": (11.2, 3), "index": (1.3, 1)}


def default_costs(asset_class: str, ticker: str | None = None) -> tuple[float, float]:
    from .data import is_indian
    if ticker and is_indian(ticker) and asset_class in INDIA_COSTS_BPS:
        return INDIA_COSTS_BPS[asset_class]
    return DEFAULT_COSTS_BPS.get(asset_class, (5, 2))


@dataclass
class BacktestConfig:
    capital: float = 100_000.0
    allow_short: bool = False
    commission_bps: float | None = None
    slippage_bps: float | None = None
    stop_loss_pct: float | None = None
    take_profit_pct: float | None = None
    trailing_stop_pct: float | None = None
    position_size: float = 1.0  # fraction of equity per trade

    def resolved(self, asset_class: str, ticker: str | None = None) -> "BacktestConfig":
        c, s = default_costs(asset_class, ticker)
        out = BacktestConfig(**asdict(self))
        if out.commission_bps is None:
            out.commission_bps = c
        if out.slippage_bps is None:
            out.slippage_bps = s
        return out


@dataclass
class RunOutput:
    equity: pd.Series
    position: pd.Series
    trades: list[dict] = field(default_factory=list)


# ======================================================================================
# Core simulation
# ======================================================================================
def simulate(df: pd.DataFrame, target: pd.Series, start_i: int, cfg: BacktestConfig) -> RunOutput:
    o, h, l, c = (df[k].to_numpy(float) for k in ("Open", "High", "Low", "Close"))
    tgt = np.nan_to_num(target.to_numpy(float), nan=0.0)
    idx = df.index
    n = len(df)
    comm = cfg.commission_bps / 1e4
    slip = cfg.slippage_bps / 1e4
    sl = (cfg.stop_loss_pct or 0) / 100
    tp = (cfg.take_profit_pct or 0) / 100
    tr = (cfg.trailing_stop_pct or 0) / 100

    cash = cfg.capital
    units = 0.0
    direction = 0
    entry_px = entry_cost = 0.0
    entry_i = -1
    extreme = 0.0
    lock = None  # after a stop-out, wait for the signal to change before re-entering
    equity = np.empty(n - start_i)
    posarr = np.zeros(n - start_i)
    trades: list[dict] = []

    def close_position(i: int, raw_px: float, reason: str, mark_only: bool = False):
        nonlocal cash, units, direction
        # mark_only: position is still open at the end of the test, so value it at the close
        # without charging exit costs (keeps trade P&L reconciled with the equity curve)
        px = raw_px if mark_only else (raw_px * (1 - slip) if direction > 0 else raw_px * (1 + slip))
        notional = abs(units) * px
        fee = 0.0 if mark_only else notional * comm
        cash += units * px - fee
        gross = (px / entry_px - 1) * direction
        pnl = (px - entry_px) * units - fee - entry_cost
        trades.append({
            "side": "Long" if direction > 0 else "Short",
            "entry_time": idx[entry_i], "exit_time": idx[i],
            "entry_price": entry_px, "exit_price": px,
            "return_pct": (gross - comm * (1 if mark_only else 2)) * 100, "pnl": pnl,
            "bars": i - entry_i, "exit_reason": reason,
        })
        units = 0.0
        direction = 0

    def open_position(i: int, d: int, raw_px: float):
        nonlocal cash, units, direction, entry_px, entry_cost, entry_i, extreme
        px = raw_px * (1 + slip) if d > 0 else raw_px * (1 - slip)
        eq = cash  # flat at this point
        notional = eq * cfg.position_size / (1 + comm)
        units = d * notional / px
        entry_cost = notional * comm
        cash -= units * px + entry_cost
        direction, entry_px, entry_i, extreme = d, px, i, px

    for k, i in enumerate(range(start_i, n)):
        desired = int(np.sign(tgt[i - 1])) if i > 0 else 0
        if lock is not None:
            if desired != lock:
                lock = None
            else:
                desired = 0
        # 1) execute signal changes at the open
        if desired != direction:
            if direction != 0:
                close_position(i, o[i], "Signal")
            if desired != 0 and cash > 0:
                open_position(i, desired, o[i])
        # 2) intrabar risk exits
        if direction != 0 and (sl or tp or tr):
            exit_px, reason = None, None
            if direction > 0:
                stops = []
                if sl: stops.append((entry_px * (1 - sl), "Stop loss"))
                if tr: stops.append((extreme * (1 - tr), "Trailing stop"))
                if stops:
                    lvl, why = max(stops, key=lambda s: s[0])
                    if l[i] <= lvl:
                        exit_px, reason = min(o[i], lvl), why
                if exit_px is None and tp and h[i] >= entry_px * (1 + tp):
                    exit_px, reason = max(o[i], entry_px * (1 + tp)), "Take profit"
                if exit_px is None:
                    extreme = max(extreme, h[i])
            else:
                stops = []
                if sl: stops.append((entry_px * (1 + sl), "Stop loss"))
                if tr: stops.append((extreme * (1 + tr), "Trailing stop"))
                if stops:
                    lvl, why = min(stops, key=lambda s: s[0])
                    if h[i] >= lvl:
                        exit_px, reason = max(o[i], lvl), why
                if exit_px is None and tp and l[i] <= entry_px * (1 - tp):
                    exit_px, reason = min(o[i], entry_px * (1 - tp)), "Take profit"
                if exit_px is None:
                    extreme = min(extreme, l[i])
            if exit_px is not None:
                lock = direction
                close_position(i, exit_px, reason)
        if direction != 0 and cash + units * c[i] <= 0:
            close_position(i, c[i], "Capital exhausted")
        equity[k] = cash + units * c[i]
        posarr[k] = direction

    if direction != 0:  # mark open position at the final close
        close_position(n - 1, c[-1], "Open at end", mark_only=True)
        trades[-1]["open"] = True
    return RunOutput(pd.Series(equity, index=idx[start_i:]), pd.Series(posarr, index=idx[start_i:]), trades)


# ======================================================================================
# Analytics
# ======================================================================================
def _years(index: pd.DatetimeIndex) -> float:
    return max((index[-1] - index[0]).days / 365.25, 1 / 365.25)


def periods_per_year(index: pd.DatetimeIndex) -> float:
    return max(len(index) / _years(index), 1.0)


def drawdown(equity: pd.Series, capital: float) -> pd.Series:
    return equity / equity.cummax().clip(lower=capital) - 1


def data_fingerprint(frame: pd.DataFrame) -> str:
    values = pd.util.hash_pandas_object(frame, index=True).to_numpy(dtype="<u8")
    return hashlib.sha256(values.tobytes()).hexdigest()


def _safe(x):
    if x is None:
        return None
    if isinstance(x, (np.floating, np.integer)):
        x = x.item()
    if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
        return None
    return x


def equity_sharpe(returns: pd.Series, ppy: float) -> float:
    std = returns.std()
    return float(returns.mean() / std * math.sqrt(ppy)) if std > 0 else 0.0


def perf_metrics(equity: pd.Series, capital: float, trades: list[dict] | None = None,
                 position: pd.Series | None = None, bench_equity: pd.Series | None = None,
                 *, ppy: float | None = None) -> dict:
    rets = V.equity_returns(equity, capital)
    ppy = ppy if ppy is not None else periods_per_year(equity.index)
    yrs = _years(equity.index)
    total = equity.iloc[-1] / capital - 1
    cagr = (equity.iloc[-1] / capital) ** (1 / yrs) - 1 if equity.iloc[-1] > 0 else -1.0
    vol = rets.std() * math.sqrt(ppy)
    sharpe = equity_sharpe(rets, ppy)
    downside = rets[rets < 0]
    dstd = math.sqrt((downside ** 2).sum() / max(len(rets), 1)) * math.sqrt(ppy)
    sortino = rets.mean() * ppy / dstd if dstd > 0 else 0.0
    dd = drawdown(equity, capital)
    max_dd = dd.min()
    # longest drawdown duration in days
    underwater = dd < 0
    longest, cur_start = 0, None
    for t, u in underwater.items():
        if u and cur_start is None:
            cur_start = t
        elif not u and cur_start is not None:
            longest = max(longest, (t - cur_start).days); cur_start = None
    if cur_start is not None:
        longest = max(longest, (equity.index[-1] - cur_start).days)
    m = {
        "total_return": total * 100, "cagr": cagr * 100, "volatility": vol * 100, "sharpe": sharpe,
        "sortino": sortino, "max_drawdown": max_dd * 100, "max_dd_days": longest,
        "calmar": (cagr / abs(max_dd)) if max_dd < 0 else None,
        "final_equity": equity.iloc[-1], "years": yrs,
        "best_day": rets.max() * 100 if len(rets) else None, "worst_day": rets.min() * 100 if len(rets) else None,
    }
    if trades is not None:
        r = np.array([t["return_pct"] for t in trades]) if trades else np.array([])
        pnl = np.array([t["pnl"] for t in trades]) if trades else np.array([])
        wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
        m.update({
            "trades": len(trades),
            "win_rate": (len(wins) / len(trades) * 100) if trades else None,
            "profit_factor": (wins.sum() / abs(losses.sum())) if len(losses) and losses.sum() != 0 else (None if not len(wins) else float("inf")),
            "avg_trade": r.mean() if len(r) else None,
            "avg_win": r[r > 0].mean() if (r > 0).any() else None,
            "avg_loss": r[r <= 0].mean() if (r <= 0).any() else None,
            "best_trade": r.max() if len(r) else None, "worst_trade": r.min() if len(r) else None,
            "avg_bars": float(np.mean([t["bars"] for t in trades])) if trades else None,
            "trades_per_year": len(trades) / yrs,
        })
        if m["profit_factor"] == float("inf"):
            m["profit_factor"] = None
    if position is not None:
        m["exposure"] = float((position != 0).mean() * 100)
    if bench_equity is not None:
        br = V.equity_returns(bench_equity, capital).reindex(rets.index).fillna(0)
        if br.std() > 0 and rets.std() > 0:
            beta = np.cov(rets, br)[0, 1] / br.var()
            m["beta"] = beta
            m["correlation"] = float(np.corrcoef(rets, br)[0, 1])
            m["alpha"] = (rets.mean() - beta * br.mean()) * ppy * 100
    return {k: _safe(v) for k, v in m.items()}


def _period_end(s: pd.Series, kind: str) -> pd.Series:
    """Resample to month/year end; 'ME'/'YE' need pandas >= 2.2, older pandas uses 'M'/'Y'."""
    for alias in (("ME", "M") if kind == "M" else ("YE", "Y")):
        try:
            return s.resample(alias).last()
        except ValueError:
            continue
    raise ValueError(f"Cannot resample to {kind}")


def monthly_table(equity: pd.Series, capital: float) -> dict:
    me = _period_end(equity, "M")
    prev = me.shift(1)
    prev.iloc[0] = capital
    mr = (me / prev - 1) * 100
    ye = _period_end(equity, "Y")
    yprev = ye.shift(1)
    yprev.iloc[0] = capital
    yr = (ye / yprev - 1) * 100
    rows = []
    for y in sorted(set(mr.index.year)):
        months = [None] * 12
        for t, v in mr[mr.index.year == y].items():
            months[t.month - 1] = _safe(round(float(v), 2))
        tot = yr[yr.index.year == y]
        rows.append({"year": int(y), "months": months, "total": _safe(round(float(tot.iloc[0]), 2)) if len(tot) else None})
    return {"rows": rows}


def _time(ts: pd.Timestamp, intraday: bool):
    return int(ts.timestamp()) if intraday else ts.strftime("%Y-%m-%d")


def _line(series: pd.Series, intraday: bool, digits: int = 4) -> list[dict]:
    s = series.dropna()
    return [{"time": _time(t, intraday), "value": round(float(v), digits)} for t, v in s.items()]


# ======================================================================================
# High-level API
# ======================================================================================
def data_source_note(ticker: str, interval: str, df: pd.DataFrame) -> str:
    from .data import source_of
    return f"Prices: {source_of(ticker, interval)}, last bar {df.index[-1]:%Y-%m-%d}."


def strategy_parameters(strategy_key: str, params: dict | None) -> dict:
    p = strat_lib.get(strategy_key).clean(params)
    if strategy_key in ("sma_cross", "ema_cross", "macd") and p["fast"] >= p["slow"]:
        p["fast"], p["slow"] = min(p["fast"], p["slow"]), max(p["fast"], p["slow"])
        if p["fast"] == p["slow"]:
            p["slow"] = p["fast"] + 1
    return p


def run_backtest(ticker: str, strategy_key: str, params: dict | None, start: str | None, end: str | None,
                 interval: str = "1d", cfg: BacktestConfig | None = None, robustness: bool = True,
                 detail: bool = True) -> dict:
    strat = strat_lib.get(strategy_key)
    p = strategy_parameters(strategy_key, params)
    pdata, trade_start = load(ticker, start, end, interval, warmup_bars=strat.warmup(p))
    cfg = (cfg or BacktestConfig()).resolved(pdata.asset_class, ticker)
    notes: list[str] = []
    from .data import is_indian
    if cfg.allow_short and pdata.asset_class in ("equity", "etf") and is_indian(ticker) and interval in ("1d", "1wk", "1mo"):
        cfg.allow_short = False   # Indian cash shares cannot be shorted overnight (only intraday, or via F&O)
        notes.append("Short selling was switched off: Indian cash shares cannot be held short overnight.")
    df = pdata.df
    start_i = int(df.index.searchsorted(trade_start))
    target = strat.fn(df, p, cfg.allow_short)
    out = simulate(df, target, start_i, cfg)

    first_open = df["Open"].iloc[start_i]
    bench = cfg.capital * df["Close"].iloc[start_i:] / first_open
    metrics = perf_metrics(out.equity, cfg.capital, out.trades, out.position, bench)
    bmetrics = perf_metrics(bench, cfg.capital)

    result = {
        "kind": "backtest",
        "symbol": ticker, "name": pdata.name, "asset_class": pdata.asset_class, "interval": interval,
        "strategy": strategy_key, "strategy_label": strat.label, "strategy_name": strat.name(p),
        "strategy_description": strat.description, "family": strat.family, "params": p,
        "config": asdict(cfg),
        "period": {"start": out.equity.index[0].strftime("%Y-%m-%d"), "end": out.equity.index[-1].strftime("%Y-%m-%d")},
        "metrics": metrics, "benchmark": bmetrics, "notes": notes,
        "trade_evidence": V.trade_evidence(out.trades),
        "data_source": data_source_note(ticker, interval, df),
        "data_fingerprint": data_fingerprint(df[["Open", "High", "Low", "Close"]]),
    }
    ppy = periods_per_year(out.equity.index)
    val: dict = {"monthly": V.monthly_stability(out.equity, cfg.capital, bench, position=out.position),
                 "sr_stats": V.sr_stats(None, returns=V.equity_returns(out.equity, cfg.capital).to_numpy())}
    val["confidence"] = V.sharpe_confidence(val["sr_stats"], 1, None, ppy)
    if strategy_key != "buy_hold":
        val["random"] = V.random_entries(df, out.trades, start_i, 2 * (cfg.commission_bps + cfg.slippage_bps) / 1e4)
    result["validation"] = val
    if not detail:
        result["series"] = {"equity": _line(out.equity, interval not in ("1d", "1wk", "1mo"), 2)}
        return result

    intraday = interval not in ("1d", "1wk", "1mo")
    px = df.iloc[start_i:]
    result["series"] = {
        "equity": _line(out.equity, intraday, 2),
        "benchmark": _line(bench, intraday, 2),
        "drawdown": _line(drawdown(out.equity, cfg.capital) * 100, intraday, 2),
        "benchmark_drawdown": _line(drawdown(bench, cfg.capital) * 100, intraday, 2),
        "price": [{"time": _time(t, intraday), "open": round(r.Open, 6), "high": round(r.High, 6),
                   "low": round(r.Low, 6), "close": round(r.Close, 6)} for t, r in px.iterrows()],
        "overlays": {k: _line(v.iloc[start_i:], intraday, 6) for k, v in strat.overlays(df, p).items()},
    }
    markers = []
    for t in out.trades:
        long_ = t["side"] == "Long"
        markers.append({"time": _time(t["entry_time"], intraday), "position": "belowBar" if long_ else "aboveBar",
                        "shape": "arrowUp" if long_ else "arrowDown", "kind": "entry",
                        "text": "Buy" if long_ else "Short"})
        if not t.get("open"):
            markers.append({"time": _time(t["exit_time"], intraday), "position": "aboveBar" if long_ else "belowBar",
                            "shape": "arrowDown" if long_ else "arrowUp", "kind": "exit",
                            "text": "Sell" if long_ else "Cover"})
    markers.sort(key=lambda m: (m["time"], m["kind"] != "exit"))
    result["markers"] = markers
    result["trades"] = [{**t, "entry_time": t["entry_time"].strftime("%Y-%m-%d %H:%M" if intraday else "%Y-%m-%d"),
                         "exit_time": t["exit_time"].strftime("%Y-%m-%d %H:%M" if intraday else "%Y-%m-%d"),
                         "entry_price": _safe(t["entry_price"]), "exit_price": _safe(t["exit_price"]),
                         "return_pct": _safe(t["return_pct"]), "pnl": _safe(t["pnl"])} for t in out.trades]
    result["monthly"] = monthly_table(out.equity, cfg.capital)
    result["benchmark_monthly"] = monthly_table(bench, cfg.capital)
    if robustness and strategy_key != "buy_hold":
        costly = BacktestConfig(**asdict(cfg))
        costly.commission_bps *= 2
        costly.slippage_bps *= 2
        stressed = simulate(df, target, start_i, costly)
        delayed = simulate(df, target.shift(1), start_i, cfg)
        result["execution_sensitivity"] = {
            "double_cost_return_pct": 100 * (stressed.equity.iloc[-1] / cfg.capital - 1),
            "extra_bar_signal_delay_return_pct": 100 * (delayed.equity.iloc[-1] / cfg.capital - 1),
        }
        result["robustness"] = robustness_report(df, strat, p, start_i, cfg, out.equity)
        wf = V.walk_forward(df, strat, p, start_i, cfg, ppy, simulate)
        if wf:
            oos_equity = wf.pop("equity")
            result["series"]["walk_forward"] = _line(oos_equity, intraday, 2)
            result["series"]["walk_forward_drawdown"] = _line(drawdown(oos_equity, cfg.capital) * 100, intraday, 2)
        val["walk_forward"] = wf
        val["bootstrap"] = V.bootstrap(out.equity, cfg.capital)
    result["verdict"] = strategy_verdict(result)
    return result


def robustness_report(df: pd.DataFrame, strat, p: dict, start_i: int, cfg: BacktestConfig,
                      equity: pd.Series) -> dict:
    # 1) in-sample vs out-of-sample (chronological 70/30 split of the same run)
    split = int(len(equity) * 0.7)
    def segment_metrics(equity, capital):
        metrics = perf_metrics(equity, capital)
        return {key: metrics[key] for key in ("sharpe", "cagr")}

    ins, oos = equity.iloc[:split], equity.iloc[split:]
    split_info = {
        "split_date": equity.index[split].strftime("%Y-%m-%d"),
        "in_sample": segment_metrics(ins, cfg.capital),
        "out_of_sample": segment_metrics(oos, ins.iloc[-1]) if ins.iloc[-1] > 0 else None,
    }
    # 2) parameter sensitivity grid over the first two numeric params
    grid = None
    numeric = [x for x in strat.params if x.name not in ("exit_level",)]
    if numeric:
        mults = [0.5, 0.75, 1.0, 1.25, 1.5]
        px = numeric[0]
        py = numeric[1] if len(numeric) > 1 else None
        def val(prm, m):
            v = p[prm.name] * m
            v = min(max(v, prm.lo), prm.hi)
            return int(round(v)) if prm.integer else round(v, 2)
        xs = sorted(set(val(px, m) for m in mults))
        ys = sorted(set(val(py, m) for m in mults)) if py else [None]
        cells = []
        base_df = df
        for yv in ys:
            row = []
            for xv in xs:
                q = dict(p); q[px.name] = xv
                if py:
                    q[py.name] = yv
                if "fast" in q and "slow" in q and q["fast"] >= q["slow"]:
                    row.append(None); continue
                tgt = strat.fn(base_df, q, cfg.allow_short)
                eq = simulate(base_df, tgt, start_i, cfg).equity
                row.append(round(equity_sharpe(V.equity_returns(eq, cfg.capital), periods_per_year(eq.index)), 2))
            cells.append(row)
        flat = [v for r in cells for v in r if v is not None]
        base = equity_sharpe(V.equity_returns(equity, cfg.capital), periods_per_year(equity.index))
        stable = sum(1 for v in flat if v > 0 and (base <= 0 or v >= 0.5 * base)) / len(flat) if flat else None
        grid = {"x_param": px.label or px.name, "y_param": (py.label or py.name) if py else None,
                "x_values": xs, "y_values": ys if py else [], "sharpe": cells,
                "base": {"x": p[px.name], "y": p[py.name] if py else None},
                "stability": stable * 100 if stable is not None else None}
    return {"split": split_info, "sensitivity": grid}


def strategy_verdict(r: dict) -> dict:
    m, b = r["metrics"], r["benchmark"]
    rob = r.get("robustness") or {}
    pros, cons = [], []
    score = 50.0
    if r["strategy"] == "buy_hold":
        return {"label": "Benchmark", "score": None, "pros": [], "cons": [],
                "summary": "Buy & hold is the benchmark other strategies are measured against."}
    val = r.get("validation") or {}
    wf = val.get("walk_forward") or {}
    rnd = val.get("random") or {}
    conf = val.get("confidence") or {}
    split = rob.get("split") or {}
    oos = wf.get("oos") or {}
    recent = split.get("out_of_sample") or {}
    evidence = r.get("trade_evidence") or {}
    nt = evidence.get("completed_trades", 0)
    trade_days = evidence.get("trade_days", 0)
    folds = wf.get("folds", [])
    def available(value):
        return isinstance(value, (int, float)) and math.isfinite(value)

    missing = []
    if not all(available(m.get(key)) for key in ("sharpe", "cagr", "max_drawdown")):
        missing.append("The headline return, drawdown, or Sharpe is unavailable.")
    if nt < 10:
        missing.append(f"Only {nt} completed trades. At least 10 are required.")
    if trade_days < 5:
        missing.append(f"Completed trades started on {trade_days} distinct days. At least 5 are required.")
    if len(folds) < 2:
        missing.append("Independent validation needs at least two walk-forward test periods.")
    elif any(fold.get("test_trade_days", 0) < 2 for fold in folds):
        missing.append("Each walk-forward period needs completed trades started on at least two distinct days.")
    if not all(available(oos.get(key)) for key in ("sharpe", "cagr")):
        missing.append("Walk-forward return and Sharpe are unavailable.")
    if r.get("mode") not in ("intraday", "intraday_options") and not available(recent.get("sharpe")):
        missing.append("The recent-period Sharpe is unavailable.")
    if not all(available(rnd.get(key)) for key in ("p_value", "actual_avg_trade")):
        missing.append("The random-entry comparison is unavailable.")
    if not available(conf.get("probability")):
        missing.append("Sharpe confidence is unavailable.")
    if missing:
        return {"label": "Insufficient evidence", "score": None, "pros": [], "cons": missing,
                "summary": "These results describe the tested sample. Validation evidence is incomplete."}
    # An intraday rule is judged against cash (zero), not against buying at the open and selling at the close every
    # day: that "benchmark" pays its costs every session and loses heavily, so beating it proves nothing.
    vs_bh = r.get("mode") not in ("intraday", "intraday_options")
    cagr, bcagr = m.get("cagr") or 0, b.get("cagr") or 0
    sh, bsh = m.get("sharpe") or 0, b.get("sharpe") or 0
    dd, bdd = m.get("max_drawdown") or 0, b.get("max_drawdown") or 0
    calmar, bcalmar = m.get("calmar"), b.get("calmar")
    expo = m.get("exposure")
    if cagr <= 0:
        score -= 25; cons.append(f"Lost money overall ({cagr:.1f}% a year).")
    if sh >= 1.0:
        score += 10; pros.append(f"Strong absolute risk-adjusted return (Sharpe {sh:.2f}).")
    elif sh < 0.3:
        score -= 15; cons.append(f"Low absolute risk-adjusted return (Sharpe {sh:.2f}; 0.5 or more is a common minimum bar).")
    if dd < -40:
        score -= 10; cons.append(f"A {dd:.0f}% drawdown is very hard to sit through in practice.")
    dominated = False
    if vs_bh:
        if sh > bsh + 0.1:
            score += 15; pros.append(f"Better risk-adjusted return than buy & hold (Sharpe {sh:.2f} vs {bsh:.2f}).")
        elif sh < bsh - 0.1:
            score -= 15; cons.append(f"Worse risk-adjusted return than buy & hold (Sharpe {sh:.2f} vs {bsh:.2f}).")
        if cagr > bcagr:
            score += 10; pros.append(f"Higher annual return than buy & hold ({cagr:.1f}% vs {bcagr:.1f}%).")
        else:
            cons.append(f"Lower annual return than simply holding ({cagr:.1f}% vs {bcagr:.1f}%).")
        # return per point of drawdown (Calmar); within 10% of holding's counts as the same
        better_calmar = calmar is None or bcalmar is None or calmar >= bcalmar - 0.1 * abs(bcalmar)
        if dd > bdd * 0.75:
            if better_calmar:
                score += 10; pros.append(f"Shallower worst drawdown ({dd:.1f}% vs {bdd:.1f}%)" + (
                    f" and {'more' if calmar >= bcalmar else 'about as much'} return for each point of drawdown "
                    f"(Calmar {calmar:.2f} vs {bcalmar:.2f})." if calmar is not None
                    and bcalmar is not None else "."))
            else:
                out = f", out of the market {100 - expo:.0f}% of the time" if expo is not None and expo < 95 else ""
                cons.append(f"The shallower drawdown ({dd:.1f}% vs {bdd:.1f}%) comes from holding less{out}: for each point "
                            f"of drawdown it earned less than holding (Calmar {calmar:.2f} vs {bcalmar:.2f}).")
        elif dd < bdd:
            score -= 10; cons.append(f"Deeper worst drawdown than buy & hold ({dd:.1f}% vs {bdd:.1f}%).")
        dominated = cagr < bcagr and sh < bsh - 0.1 and not better_calmar
    if nt >= 30:
        pros.append(f"{nt} trades gives a reasonable sample size.")
    if split:
        o = split["out_of_sample"]["sharpe"]
        if o > 0.3:
            score += 5; pros.append(f"Still worked in the most recent 30% of the data (Sharpe {o:.2f} after {split['split_date']}).")
        elif o <= 0:
            score -= 10; cons.append(f"Did not work in the most recent 30% of the data (Sharpe {o:.2f} after {split['split_date']}).")
    wf_lags = False
    if wf:
        o, c_ = wf["oos"]["sharpe"], wf["oos"]["cagr"] or 0
        nf = len(wf["folds"])
        ob = wf.get("oos_benchmark") or {}
        # "Passed" means it was worth trading over the alternative, not only that it made money: a strategy that
        # earns less than holding, with a lower Sharpe, on the unseen periods did not pass.
        wf_lags = vs_bh and ob.get("cagr") is not None and c_ < ob["cagr"] and o < (ob.get("sharpe") or 0)
        if o > 0.3 and c_ > 0 and not wf_lags:
            held = (f"; holding made {ob['cagr']:.1f}% a year, Sharpe {ob['sharpe']:.2f}" if vs_bh and ob.get("cagr") is not None
                    else "")
            score += 15; pros.append(f"Passed walk-forward: settings picked on past data only made {c_:.1f}% a year on "
                                     f"{nf} unseen periods (Sharpe {o:.2f}; {wf['folds_positive']}/{nf} periods positive{held}).")
        elif o <= 0:
            score -= 20; cons.append(f"Failed walk-forward: with settings picked on past data only, the unseen periods "
                                     f"lost money (Sharpe {o:.2f}; {wf['folds_positive']}/{nf} periods positive).")
        elif wf_lags and c_ > 0:
            score -= 10; cons.append(f"Walk-forward made money on {nf} unseen periods ({c_:.1f}% a year, Sharpe {o:.2f}), but "
                                     f"simply holding made {ob['cagr']:.1f}% a year (Sharpe {ob['sharpe']:.2f}) over the same "
                                     f"periods; it beat holding in {wf.get('folds_beat_bh', 0)}/{nf}.")
        else:
            cons.append(f"Weak walk-forward result on {nf} unseen periods (Sharpe {o:.2f}).")
    if rnd:
        if rnd["p_value"] <= 0.05:
            if (rnd.get("actual_avg_trade") or 0) > 0:
                score += 10; pros.append(f"Entry timing beat {rnd['percentile']:.0f}% of random entries with the same holding times.")
            else:
                cons.append(f"Entry timing beat {rnd['percentile']:.0f}% of random entries, but its trades still lost money "
                            f"on average after costs: better than chance is not yet a profit.")
        elif rnd["p_value"] > 0.3:
            score -= 15; cons.append(f"Random entries with the same holding times did about as well (the strategy beat only "
                                     f"{rnd['percentile']:.0f}% of them) - the result may come from the market, not the signal.")
    if conf:
        pr, tr_ = conf["probability"], conf["trials"]
        what = f"after allowing for selection across {tr_} backtest trials" if tr_ > 1 else "from this sample"
        if pr < 70:
            score -= 10; cons.append(f"Only {pr:.0f}% likely that the true Sharpe is above zero {what}.")
        elif pr >= 95:
            pros.append(f"{pr:.0f}% likely that the true Sharpe is above zero {what}.")
    mon = val.get("monthly") or {}
    held = mon.get("invested_months", mon.get("months") or 0)
    if mon.get("positive_months") is not None and held >= 12:
        if mon["positive_months"] < 45:
            of = (f"of the {held} months it held a position" if held < (mon.get("months") or 0) else "of months")
            cons.append(f"Only {mon['positive_months']:.0f}% {of} were positive (worst {mon['worst_month']:.1f}%).")
    sens = rob.get("sensitivity")
    if sens and sens.get("stability") is not None:
        st = sens["stability"]
        if st >= 70:
            score += 10; pros.append(f"Robust to parameter changes ({st:.0f}% of nearby settings also work).")
        elif st < 40:
            score -= 15; cons.append(f"Fragile: only {st:.0f}% of nearby parameter settings work, a sign of curve-fitting.")
    score = max(0, min(100, score))
    oos_ok = not vs_bh or recent["sharpe"] > 0
    wf_ok = oos["sharpe"] > 0 and oos["cagr"] > 0 and not wf_lags
    rnd_ok = rnd["p_value"] <= 0.2 and rnd["actual_avg_trade"] > 0
    conf_ok = conf["probability"] >= 80
    bh_ok = not vs_bh or sh >= bsh - 0.1    # "Promising" says it beat or matched holding risk-adjusted
    if (cagr <= 0 or sh < 0.5 or not oos_ok or not wf_ok or not rnd_ok or not conf_ok or not bh_ok) and score >= 65:
        score = 60  # gate: "Promising" needs a decent Sharpe, a working recent period, a passed walk-forward,
        #             timing better than random entries, a Sharpe that is likely real and no worse than holding
    if sh < 0:
        score = min(score, 35)
    if dominated:
        score = min(score, 39)  # holding beat it on return, risk-adjusted return and return per point of drawdown
    label = "Promising" if score >= 65 else ("Mixed" if score >= 40 else "Weak")
    summary = {
        "Promising": "The strategy beat or matched buy & hold on a risk-adjusted basis and held up in robustness checks.",
        "Mixed": "There is some evidence for this strategy, but it has real weaknesses. Treat it as a starting point for research, not a ready system.",
        "Weak": "The evidence does not support trading this strategy as configured.",
    }[label]
    if dominated:
        summary = ("Simply holding did better on return, on risk-adjusted return and on return for each point of "
                   "drawdown. The evidence does not support trading this strategy as configured.")
    if not vs_bh and label == "Promising":
        summary = "The rule made money after costs and held up in the robustness checks."
    return {"label": label, "score": round(score), "pros": pros, "cons": cons, "summary": summary}
