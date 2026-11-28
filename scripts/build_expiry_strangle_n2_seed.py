"""Build labs/engine/seeds/expiry_strangle_n2_backtest.csv: the backtest rows of the 2-session NIFTY strangle books
(n2_k3, n2_k35) for expiries from 2025 whose entry was before 1 June 2026, from the alphaIMB study's NSE-daily-close
events (alphaIMB research/experiments/2026-11-21_capped_option_selling/cache/farotm_trades.parquet, slip 0.25).
Charges are recomputed with the labs model so the seed matches the bid/ask rows.

  python scripts/build_expiry_strangle_n2_seed.py <farotm_trades.parquet>
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from labs.engine import expiry_strangle_n2 as n2          # noqa: E402
from labs.engine import expiry_strangle_tracker as es     # noqa: E402

SLIP = 0.25


def main(src: str) -> None:
    t = pd.read_parquet(src)
    t = t[(t.N == n2.N_SESSIONS) & (t.slip == SLIP) & t.k.isin(n2.VARIANTS.values())
          & (t.expiry >= "2025-01-01") & (t.entry < n2.BIDASK_FROM)]
    qty = es.lot_size(n2.UND)
    name = {k: v for v, k in n2.VARIANTS.items()}
    rows = []
    for x in t.itertuples():
        base = {"und": n2.UND, "expiry": x.expiry, "variant": name[x.k], "k": x.k, "n_sessions": n2.N_SESSIONS,
                "entry_date": x.entry, "period": "backtest", "source": n2.SOURCES["backtest"],
                "strategy_version": n2.STRATEGY_VERSION, "updated_at": "seed"}
        if not x.ok:
            rows.append({**base, "status": "skipped", "reason": "no traded strike within 0.5% of the target (NSE daily file)"})
            continue
        cin, pin = max(x.cprem - SLIP, 0.05), max(x.pprem - SLIP, 0.05)
        cout, pout = max(x.S_exp - x.kc, 0.0), max(x.kp - x.S_exp, 0.0)
        gross = (cin + pin - cout - pout) * qty
        charges = sum(es._charges(n2.UND, a, b, qty) + n2.STT_EXERCISE * b * qty for a, b in ((cin, cout), (pin, pout)))
        net = gross - charges
        notional = x.S * qty
        rows.append({**base, "status": "closed", "reason": "daily closes: no intraday path", "spot0": x.S, "sigma": x.sigma,
                     "call_strike": x.kc, "put_strike": x.kp, "call_in": cin, "put_in": pin, "credit": cin + pin,
                     "entry_minute": f"{x.entry} close", "close_exit": x.S_exp, "call_out": cout, "put_out": pout,
                     "buyback": cout + pout, "qty": qty, "notional_rs": notional, "margin_rs": notional * es.MARGIN_RATE,
                     "gross_rs": gross, "charges_rs": charges, "net_rs": net, "net_bps": net / notional * 1e4})
    out = pd.DataFrame(rows, columns=n2.COLUMNS).sort_values(["expiry", "variant"])
    out.to_csv(n2.SEED, index=False, float_format="%.6g")
    c = out[out.status == "closed"]
    print(len(out), "rows,", out.expiry.nunique(), "expiries", out.expiry.min(), "->", out.expiry.max())
    print(c.groupby("variant").agg(n=("net_bps", "size"), mean_bps=("net_bps", "mean"), net_rs=("net_rs", "sum"),
                                   up=("net_rs", lambda s: (s > 0).sum()), worst=("net_bps", "min")).round(2))
    print("skipped:", (out.status == "skipped").sum())


if __name__ == "__main__":
    main(sys.argv[1])
