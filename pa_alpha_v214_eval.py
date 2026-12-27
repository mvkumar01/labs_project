"""One-shot, read-only PC50 CALL-to-PUT comparison on PA market archives.

This is a research job. It does not create or update a paper ledger.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

from labs.engine.alpha_v212_tracker import _price_segment, build_executable_book
from labs.engine.alpha_v213_backfill import _historical_ranges
from labs.engine.paper_strategy_tracker import replay_champion_signals


IST = timezone(timedelta(hours=5, minutes=30))
START = "2026-06-01"


def _priced(replay: dict, expiry: str, quotes: dict) -> dict:
    trades = [_price_segment(t, expiry, quotes) for t in replay["sim_trades"]]
    priced = [t for t in trades if t["quote_status"] == "priced"]
    return {
        "segments": len(trades),
        "priced": len(priced),
        "unavailable": [t["quote_status"] for t in trades
                        if t["quote_status"] != "priced"],
        "gross_rs": round(sum(float(t["gross_rs"]) for t in priced), 2),
        "charges_rs": round(sum(float(t["charges_rs"]) for t in priced), 2),
        "net_rs": round(sum(float(t["net_rs"]) for t in priced), 2),
        "trades": [{
            "side": t["side"], "entry_rule": t["entry_rule"],
            "entry_ts": t["entry_ts"], "exit_ts": t["exit_ts"],
            "strike": t["strike"], "quote_status": t["quote_status"],
            "net_rs": round(float(t["net_rs"]), 2) if t["net_rs"] is not None else None,
        } for t in trades],
    }


def evaluate(end_date: str) -> dict:
    ranges = _historical_ranges(START, end_date)
    pc50 = {d: override for d, override in ranges.items()
            if override.get("bucket") == "PC50"}
    rows = []
    errors = {}
    for index, (day, override) in enumerate(sorted(pc50.items()), 1):
        try:
            baseline = replay_champion_signals(
                day, override, suppress_pc50_call_entries=True)
            flip = replay_champion_signals(
                day, override, flip_pc50_call_to_put=True)
            expiry, quotes = build_executable_book(day)
            b = _priced(baseline, expiry, quotes)
            f = _priced(flip, expiry, quotes)
            rows.append({"date": day, "tier": baseline["tier"],
                         "baseline": b, "alpha214": f,
                         "delta_net_rs": round(f["net_rs"] - b["net_rs"], 2),
                         "complete": not b["unavailable"] and not f["unavailable"]})
            print(f"{index}/{len(pc50)} {day}: B {b['net_rs']:+.2f}, "
                  f"2.14 {f['net_rs']:+.2f}, complete={rows[-1]['complete']}",
                  flush=True)
        except Exception as exc:
            errors[day] = f"{type(exc).__name__}: {exc}"
            print(f"{index}/{len(pc50)} {day}: {errors[day]}", flush=True)
    complete = [row for row in rows if row["complete"]]
    return {
        "start": START, "end": end_date, "generated_at": datetime.now(IST).isoformat(),
        "pc50_dates": len(pc50), "evaluated_dates": len(rows),
        "complete_dates": len(complete), "errors": errors,
        "summary": {
            "baseline_pc50_net_rs": round(sum(r["baseline"]["net_rs"] for r in complete), 2),
            "alpha214_pc50_net_rs": round(sum(r["alpha214"]["net_rs"] for r in complete), 2),
            "delta_net_rs": round(sum(r["delta_net_rs"] for r in complete), 2),
            "incomplete_dates": [r["date"] for r in rows if not r["complete"]],
        },
        "rows": rows,
    }


if __name__ == "__main__":
    output = Path(sys.argv[1])
    end = sys.argv[2] if len(sys.argv) > 2 else (datetime.now(IST).date() - timedelta(days=1)).isoformat()
    output.write_text(json.dumps(evaluate(end), indent=2), encoding="utf-8")
    print(f"wrote {output}", flush=True)
