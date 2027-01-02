"""Export the frozen research paths and verify the production replay, offline only.

Usage: python scripts/build_gold_breakout_seed.py <research folder>
"""
from __future__ import annotations

import contextlib
import gzip
import io
import json
import pickle
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from live.engine import gold_breakout_engine as engine


def compact(row):
    return dict(side=int(row["side"]), depth=float(row["depth"]), vr=float(row["vr"]), pos=float(row["pos"]),
                gap=float(row["gap"]), prior_range_pct=float(row["prp"]), med=float(row["med"]),
                entry_minute=int(row["path"][0][0]), entry_open=float(row["path"][0][1]), path=row["path"].tolist())


def main(research):
    import numpy as np
    sys.path.insert(0, str(research))
    from gold_stress_engine import Set, DEF, champ, recal
    with contextlib.redirect_stdout(io.StringIO()):
        import gold_refresh_winrate as refresh
    with (research / "gold_stress_data.pkl").open("rb") as file:
        raw = pickle.load(file)
    source = raw["T"][10]
    records = [dict(date=d, signal=compact(source[d]) if d in source else None) for d in sorted(raw["days"])]
    # The six forward sessions in the independently stored candle replay are calibration data only.
    fw_days = ("2026-12-17", "2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24")
    records.extend(dict(date=d, signal=compact(raw["fw"][d]) if d in raw["fw"] else None) for d in fw_days)
    records.sort(key=lambda r:r["date"])
    stress = Set(source)
    expected_champ = dict(zip(stress.days, champ(stress, DEF)))
    expected_refined = dict(zip(stress.days, recal(stress, DEF)[0]))
    expected_refresh = dict(zip(refresh.days, refresh.run(6, .8)))
    plans={}; history=[]; previous=None
    for month in sorted({r["date"][:7] for r in records}):
        if month < "2025-04":
            plan = engine.december_plan()
            plan["refresh"] = {}
        else:
            plan = engine.calibrate(month, records, previous)
            previous = plan
            if month == "2026-12":
                assert plan["refresh"] == engine.december_plan()["refresh"], plan
        plans[month] = plan
        for record in [r for r in records if r["date"].startswith(month)]:
            day, signal = record["date"], record["signal"]
            for book in engine.BOOKS:
                if book=="refresh80" and month<"2025-07":continue
                exit_plan=engine.plan_for(book, signal, plan) if signal else None
                result=engine.replay(signal, exit_plan, refined=book=="refined") if exit_plan else None
                expected={"champion":expected_champ,"refined":expected_refined,"refresh80":expected_refresh}[book].get(day)
                if expected is not None and not np.isnan(expected):
                    assert result is not None and abs(result["net"]-expected)<.011,(day,book,result,expected)
                elif day<"2026-12-17":
                    assert result is None,(day,book,result,expected)
                history.append(dict(date=day,book=book,source="backtest" if day<"2026-12-17" else "forward_replay",
                                    result=result))
        print("Verified",month,flush=True)
    seed=ROOT/"labs"/"engine"/"seeds"/"gold_breakout_calibration.json.gz"
    with gzip.open(seed,"wt",encoding="utf-8") as file:
        json.dump(dict(through=records[-1]["date"],records=records,plans=plans,history=history),file,separators=(",",":"),allow_nan=False)
    print("Seed written",seed,"bytes",seed.stat().st_size,"historical market days",len(records),flush=True)


if __name__=="__main__":
    main(Path(sys.argv[1]).resolve())
