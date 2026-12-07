"""Framework-agnostic request handling, shared by the FastAPI app (local) and the
Flask blueprint (PythonAnywhere / Labs)."""
from __future__ import annotations

import logging
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

from . import advisor, data, engine, llm, parser, validation
from .strategies import STRATEGIES, catalog

log = logging.getLogger("strategy-tester")

# Threads are not available in some WSGI hosts (e.g. PythonAnywhere web apps); run sequentially there.
PARALLEL = os.environ.get("ST_PARALLEL", "0") == "1"
_pool = ThreadPoolExecutor(max_workers=6) if PARALLEL else None
MAX_JOBS = int(os.environ.get("ST_MAX_JOBS", "12"))
# Wall-clock budget for one request: PA web workers are shared with the rest of the labs site, so a big comparison
# stops starting new runs once this is spent and reports the rest as skipped.
TIME_BUDGET_S = float(os.environ.get("ST_TIME_BUDGET_S", "90"))


class ServiceError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def status() -> dict:
    return {"claude": llm.status(), "strategies": len(STRATEGIES), "data_provider": data.PROVIDER}


def strategies() -> list[dict]:
    return catalog()


class BudgetExceeded(Exception):
    pass


def _map(fn, items, deadline: float | None = None):
    if _pool is None:
        out = []
        for it in items:
            if deadline is not None and time.time() > deadline:
                out.append((it, None, BudgetExceeded("skipped: the request ran out of time")))
                continue
            try:
                out.append((it, fn(it), None))
            except Exception as e:  # keep the other runs
                out.append((it, None, e))
        return out
    futures = [(it, _pool.submit(fn, it)) for it in items]
    res = []
    for it, f in futures:
        try:
            res.append((it, f.result(), None))
        except Exception as e:
            res.append((it, None, e))
    return res


def _resolve_symbols(spec: dict) -> list[str]:
    out = []
    for s in spec.get("symbols") or []:
        s = (s or "").strip()
        if not s:
            continue
        alias = data.ALL_ALIASES.get(s.lower())
        out.append(alias or s.upper())
    return list(dict.fromkeys(out))


def _cfg(spec: dict) -> engine.BacktestConfig:
    c = spec.get("config") or {}
    allowed = engine.BacktestConfig.__dataclass_fields__.keys()
    return engine.BacktestConfig(**{k: v for k, v in c.items() if k in allowed and v is not None})


def _thin(points: list, max_points: int = 800) -> list:
    """Evenly subsample a chart series, always keeping the last point."""
    n = len(points)
    if n <= max_points:
        return points
    step = n / max_points
    out = [points[int(i * step)] for i in range(max_points)]
    if out[-1] is not points[-1]:
        out.append(points[-1])
    return out


def _compact(r: dict) -> dict:
    """Small version of a result for the LLM commentary (no series)."""
    keep = {k: v for k, v in r.items() if k not in ("series", "markers", "trades", "monthly", "benchmark_monthly", "strategy_curves")}
    if "trades" in r:
        keep["recent_trades"] = r["trades"][-8:]
    return keep


def _apply_trial_context(result: dict, context: dict) -> None:
    val = result["validation"]
    stats = val.get("sr_stats")
    years = result["metrics"].get("years") or 1.0
    ppy = stats["T"] / years if stats else 252.0
    val["trial_context"] = context
    val["confidence"] = validation.sharpe_confidence(stats, context["trials"], context["sharpes"], ppy)
    result["verdict"] = engine.strategy_verdict(result)


def _deflate(results: list[dict], spec: dict, attempted: int) -> None:
    """Apply the comparison's selection hurdle across all strategy and market rows."""
    sharpes = [r["metrics"]["sharpe"] for r in results if r["metrics"].get("sharpe") is not None]
    context = {"trials": attempted, "completed": len(results), "sharpes": sharpes}
    for result in results:
        _apply_trial_context(result, context)
        result["detail_context"] = {
            "symbol": result["symbol"], "strategy": result["strategy"], "params": result["params"],
            "start": spec.get("start"), "end": result["period"]["end"], "interval": result["interval"],
            "config": result["config"], "data_fingerprint": result["data_fingerprint"], "trial_context": context,
            "requested_end": spec.get("end"),
        }
    spec.setdefault("notes", []).append(
        f"Sharpe confidence accounts for selection across {attempted} strategy and market trials "
        f"({len(results)} completed).")


def intraday_query(prompt: str, t0: float, spec: dict) -> dict:
    """NIFTY / BANKNIFTY / SENSEX intraday rule on one-minute bars."""
    from .intraday import rules as irules, run as irun, store as istore
    rule = irules.Rule.from_dict(spec["rule"])
    try:
        result = irun.run(rule, spec["start"], spec["end"])
    except istore.StoreUnavailable as e:
        raise ServiceError(503, f"Intraday history is not available yet: {e}")
    except ValueError as e:
        raise ServiceError(422, str(e))
    commentary = None
    if result.get("verdict", {}).get("label") != "Insufficient evidence":
        commentary = llm.commentary(prompt, {"results": [_compact(result)]})
    response = {"prompt": prompt, "spec": spec, "intent": "backtest", "results": [result], "errors": [],
                "commentary": commentary}
    response["elapsed"] = round(time.time() - t0, 2)
    log.info("intraday query '%s' -> %s in %.2fs", prompt[:80], rule.to_dict(), response["elapsed"])
    return response


def prepare(prompt: str) -> dict:
    prompt = prompt.strip() if isinstance(prompt, str) else ""
    if not prompt:
        raise ServiceError(400, "Type a request first.")
    if len(prompt) > 600:
        raise ServiceError(400, "That request is too long. Keep it under 600 characters.")
    from .intraday import rules as irules
    if irules.is_intraday(prompt):
        try:
            rule, notes = irules.parse(prompt)
            date_text = re.sub(r"(?i)(?:previous|prior|last|yesterday'?s?)\s+(?:trading\s+)?(?:day|session)'?s?\s*"
                               r"(?:high|low|close|range)?|yesterday'?s?\s+(?:high|low|close)", " ", prompt)
            start, end = parser._dates(date_text, "1d", notes)
            if start and end and start > end:
                raise ValueError("The start date must be on or before the end date.")
        except ValueError as exc:
            raise ServiceError(422, str(exc)) from exc
        return {"intent": "backtest", "evaluate": False, "symbols": [rule.symbol],
                "strategies": [{"key": "intraday_rule", "params": rule.to_dict()}], "start": start, "end": end,
                "interval": "1m", "config": {"capital": rule.capital}, "notes": notes, "parser": "rules",
                "rule": rule.to_dict()}
    spec = llm.parse(prompt) or parser.parse(prompt)
    if spec.get("parser") == "claude":
        rb = parser.parse(prompt)  # fill gaps Claude may have left
        if not spec.get("symbols"):
            spec["symbols"] = rb["symbols"]
        if not spec.get("start") and spec.get("intent") != "analyze":
            spec["start"] = rb["start"]
    symbols = _resolve_symbols(spec)
    if not symbols:
        raise ServiceError(422, "I couldn't tell which instrument you mean. Try a ticker like AAPL, RELIANCE.NS, "
                                "GC=F (gold), EURUSD or ^NSEI (Nifty 50).")
    spec["symbols"] = symbols
    if spec.get("intent") != "analyze":
        strategies = spec.get("strategies") or []
        if not strategies or any(st["key"] not in STRATEGIES for st in strategies):
            raise ServiceError(422, "Choose a supported strategy from the library.")
        for st in strategies:
            st["params"] = engine.strategy_parameters(st["key"], st.get("params"))
        _cfg(spec)
        if spec.get("config", {}).get("allow_short"):
            spec.setdefault("notes", []).append("Indian cash-share backtests disable overnight short selling.")
    return spec


def query(prompt: str, spec: dict | None = None) -> dict:
    t0 = time.time()
    if spec is None:
        spec = prepare(prompt)
    if "rule" in spec:
        return intraday_query(prompt, t0, spec)
    symbols = spec["symbols"]
    intent = spec.get("intent", "backtest")
    cfg = _cfg(spec)
    if cfg.stop_loss_pct or cfg.trailing_stop_pct or cfg.take_profit_pct:
        spec.setdefault("notes", []).append(
            "After a stop or target closes a trade, the strategy waits for a fresh entry signal before re-entering.")
    response: dict = {"prompt": prompt, "spec": spec, "intent": intent}

    try:
        if intent == "analyze":
            done = _map(advisor.analyze, symbols[:3])
            results = [r for _, r, e in done if r is not None]
            errors = [f"{s}: {e}" for s, _, e in done if e is not None]
            if not results:
                raise ValueError("; ".join(errors) or "No results")
            response["results"] = results
            response["errors"] = errors
            response["commentary"] = llm.commentary(prompt, {"analyses": [_compact(r) for r in results]})
        else:
            strats = spec["strategies"]
            all_jobs = [(s, st) for s in symbols for st in strats]
            jobs = all_jobs[:MAX_JOBS]
            if len(all_jobs) > len(jobs):
                spec.setdefault("notes", []).append(
                    f"Only the first {len(jobs)} of {len(all_jobs)} strategy x market runs were made (limit per request).")
            single = len(jobs) == 1

            def run(job):
                sym, st = job
                return engine.run_backtest(sym, st["key"], st.get("params"), spec.get("start"), spec.get("end"),
                                           spec.get("interval", "1d"), cfg, robustness=single, detail=True)
            done = _map(run, jobs, deadline=t0 + TIME_BUDGET_S)
            results = [r for _, r, e in done if r is not None]
            errors = [f"{j[0]} / {j[1]['key']}: {e}" for j, _, e in done if e is not None]
            if not results:
                raise ValueError("; ".join(errors) or "No results")
            if not single:
                _deflate(results, spec, len(jobs))
                results.sort(key=lambda r: r["metrics"]["sharpe"] if r["metrics"].get("sharpe") is not None else -math.inf,
                             reverse=True)
                one_symbol = len({r["symbol"] for r in results}) == 1
                for i, r in enumerate(results):
                    # The comparison view only draws equity curves (drilling into a row refetches
                    # the full report), so drop candles/overlays/trades and thin the curves.
                    s = r.get("series", {})
                    r["series"] = {"equity": _thin(s.get("equity", []))}
                    if i == 0 and one_symbol and s.get("benchmark"):
                        r["series"]["benchmark"] = _thin(s["benchmark"])
                    for k in ("monthly", "benchmark_monthly", "markers", "trades", "robustness"):
                        r.pop(k, None)
                response["intent"] = "compare"
            response["results"] = results
            response["errors"] = errors
            if spec.get("evaluate") or single:
                response["commentary"] = llm.commentary(prompt, {"results": [_compact(r) for r in results[:8]]})
    except ValueError as e:
        raise ServiceError(422, str(e))
    response["elapsed"] = round(time.time() - t0, 2)
    log.info("query '%s' -> %s %s in %.2fs (%s)", prompt[:80], intent, symbols, response["elapsed"], spec.get("parser"))
    return response


def detail(req: dict, *, verified_context: dict | None = None) -> dict:
    """Full single backtest (used when drilling into a row of a comparison)."""
    if verified_context is not None:
        req = verified_context
    sym, strat = (req.get("symbol") or "").strip(), req.get("strategy")
    if not sym or strat not in STRATEGIES:
        raise ServiceError(400, "symbol and a valid strategy are required.")
    try:
        cfg = _cfg({"config": req.get("config") or {}})
        r = engine.run_backtest(sym, strat, req.get("params"), req.get("start"), req.get("end"),
                                req.get("interval") or "1d", cfg)
    except ValueError as e:
        raise ServiceError(422, str(e))
    notes = []
    if verified_context is not None:
        if req["data_fingerprint"] != r["data_fingerprint"]:
            raise ServiceError(409, "The comparison used a different data snapshot. Run the comparison again to open a matching detail.")
        _apply_trial_context(r, req["trial_context"])
        notes.append(f"Sharpe confidence retains the original comparison's {req['trial_context']['trials']} trials "
                     f"({req['trial_context']['completed']} completed).")
    return {"intent": "backtest", "results": [r], "spec": {
        "symbols": [sym], "strategies": [{"key": strat, "params": req.get("params") or {}}],
        "start": req.get("start"), "end": req.get("requested_end", req.get("end")), "interval": req.get("interval") or "1d",
        "config": req.get("config") or {}, "notes": notes, "parser": "direct"}}
