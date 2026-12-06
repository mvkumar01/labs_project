"""Build the Strategy Tester's NSE files for 2008 .. Jan 2020 (one-off, on a machine with Market Lab's data).

Market Lab's files on PA start in January 2020 (locally they start in 2018), so the early store runs to the end of
January 2020 and the tester joins the two at their last common session. 2018-2019 come from Market Lab's raw NSE files.

    python -m strategy_tester.tools.build_nse_store download <work_dir>   # NSE bhavcopies + corporate actions 2008-01 .. 2018-01
    python -m strategy_tester.tools.build_nse_store build <work_dir>      # <work_dir>/out: early_bars.zip, dividends.csv,
                                                                           #   schemes.csv, ml_fixes.csv

Upload the four files in <work_dir>/out to labs data/strategy_tester/nse/ (see strategy_tester/india.py for how they are
read). Uses Market Lab's own NSE code (MARKET_LAB env var, default ~/market-lab) and only reads Market Lab's files.
"""
import os
import sys
from pathlib import Path

MARKET_LAB = Path(os.environ.get("MARKET_LAB") or Path.home() / "market-lab")


def download(work: Path) -> None:

    import json, sys, time
    from pathlib import Path
    import pandas as pd
    sys.path.insert(0, str(MARKET_LAB))
    from lab import nse_history as H
    B = work / "nse_early"
    H.ROOT, H.RAW, H.IDX, H.CA_DIR = B, B / "raw", B / "indices", B / "ca"
    H.CA_DIR.mkdir(parents=True, exist_ok=True)
    m, stop = pd.Period("2008-01", "M"), pd.Period("2018-01", "M")
    while m <= stop:
        p = H.CA_DIR / f"{m}.json"
        if not p.exists():
            a, b = m.start_time, m.end_time
            rows = H._nse_json(f"https://www.nseindia.com/api/corporates-corporateActions?index=equities&from_date={a:%d-%m-%Y}&to_date={b:%d-%m-%Y}")
            p.write_text(json.dumps(rows)); time.sleep(0.5)
        m += 1
    print("actions done", flush=True)
    n = H.download("2008-01-01", "2018-01-31", log=lambda s: print(s, flush=True), workers=4)
    print("bhav done", n, flush=True)


def build(work: Path) -> None:

    import io
    import json
    import re
    import sys
    import zipfile
    from pathlib import Path

    import numpy as np
    import pandas as pd

    sys.path.insert(0, str(MARKET_LAB))
    from lab import nse_history as H

    from strategy_tester.india import dividend_amount

    EARLY = work / "nse_early"
    OUT = work / "out"
    OUT.mkdir(exist_ok=True)
    ML_DATA = MARKET_LAB / "data"
    ML_RAW, ML_CA, ML_BARS = ML_DATA / "bhav" / "raw", ML_DATA / "bhav" / "ca", ML_DATA / "bars" / "1d"
    CUT = pd.Timestamp("2020-01-31")

    # ---- old-style split wording ("Fv Split Rs.10/- To Re.1/", "Face Value Split Rs 10 To Rs 5", "fv spl-rs10tors2")
    _orig_parse = H.parse_action
    _N = r"(\d+(?:\.\d+)?)"
    _OLD_SPLIT = re.compile(r"(?:fv|face value)\s*(?:spl(?:it)?)?[^0-9]*?" + _N + r"\s*(?:/-?)?\s*(?:per share\s*)?to\s*r[se]?\.?\s*" + _N)
    _NEW_SPLIT = re.compile(r"from\s*r[se]\.?\s*" + _N + r".*?to\s*r[se]\.?\s*" + _N)
    _BONUS = re.compile(r"\bbon(?:us)?\b\s*[-:]?\s*(?:issue\s*)?(?:of\s*)?" + _N + r"\s*:\s*" + _N)


    def parse_action(subject):
        """Market Lab's parser plus the pre-2018 wording: old split forms ('Fv Split Rs.10/- To Re.1/', 'Div-Rs.2/Fv
        Rs10tors5'), a bonus and a split in one line (both apply), and no 'bonus' for bonus debentures/preference/DVR."""
        s = " ".join(str(subject).split()).lower()
        if "consolidat" in s or "rights" in s or "demerg" in s:
            return _orig_parse(subject)
        if "scheme of arrangement" in s and not any(k in s for k in ("debenture", "bonus", "preference")):
            # NSE often lists a demerger only as 'Scheme Of Arrangement'. Treated as one: adjust() applies it only when
            # the ex-date open is 3% to 70% below the previous close (the price discovered for the remaining business).
            return "demerger", None
        f, kinds = 1.0, []
        if any(k in s for k in ("split", "sub-div", "sub div", "fv", "face value")):
            m = _NEW_SPLIT.search(s) or _OLD_SPLIT.search(s)
            if m and 0 < float(m.group(2)) < float(m.group(1)):
                f *= float(m.group(2)) / float(m.group(1)); kinds.append("split")
        m = _BONUS.search(s)
        if m and not any(k in s for k in ("debenture", "preference", "dvr", "ncd", "warrant", "pref ")) and float(m.group(2)) > 0:
            a, b = float(m.group(1)), float(m.group(2))
            f *= b / (a + b); kinds.append("bonus")
        if kinds:
            return ("split" if "split" in kinds else "bonus"), f
        return None


    H.parse_action = parse_action

    _orig_read = H.read_day


    def read_day(p):
        """Early bhavcopies (before about 2011) have no ISIN column."""
        try:
            return _orig_read(p)
        except AttributeError:
            z = zipfile.ZipFile(p)
            df = pd.read_csv(io.BytesIO(z.read(z.namelist()[0])), dtype=str)
            df.columns = [c.strip() for c in df.columns]
            if "ISIN" not in df.columns:
                df["ISIN"] = ""
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as w:
                w.writestr("x.csv", df.to_csv(index=False))
            tmp = OUT / "_tmp" / p.name
            tmp.parent.mkdir(exist_ok=True)
            tmp.write_bytes(buf.getvalue())
            return _orig_read(tmp)


    H.read_day = read_day

    print("symbol changes ...", flush=True)
    ch = H.symbol_changes()

    print("reading early raw files ...", flush=True)
    early_files = sorted((EARLY / "raw").glob("*.zip"))
    seen = {p.stem for p in early_files}
    early_files += [p for p in sorted(ML_RAW.glob("*.zip")) if p.stem not in seen and p.stem <= CUT.strftime("%Y-%m-%d")]
    early = pd.concat([H.read_day(p) for p in early_files], ignore_index=True)
    early = early[early.date <= CUT]
    print("reading Market Lab raw files (closes only) ...", flush=True)
    late = pd.concat([H.read_day(p)[["symbol", "series", "date", "close", "turnover"]] for p in sorted(ML_RAW.glob("*.zip"))
                      if p.stem > CUT.strftime("%Y-%m-%d")], ignore_index=True)

    allsym = pd.concat([early[["symbol", "date"]], late[["symbol", "date"]]]).drop_duplicates("symbol", keep="last")
    allsym = allsym.sort_values("date").drop_duplicates("symbol", keep="last")
    last_seen = dict(zip(allsym.symbol, allsym.date))
    sid = lambda s: H._final_symbol(s, last_seen[s] - pd.Timedelta(days=3650), ch) if s in ch else s
    early["sid"] = early.symbol.map(sid)
    late["sid"] = late.symbol.map(sid)
    early = early.sort_values("turnover").drop_duplicates(["sid", "date"], keep="last")
    late = late.sort_values("turnover").drop_duplicates(["sid", "date"], keep="last")

    # ---- early adjustment with early actions
    import shutil
    ca_all = work / "ca_all"
    shutil.rmtree(ca_all, ignore_errors=True)
    ca_all.mkdir()
    for f in sorted((EARLY / "ca").glob("*.json")):
        shutil.copy(f, ca_all / f.name)
    for f in sorted(ML_CA.glob("*.json")):
        if f.stem <= CUT.strftime("%Y-%m") and not (ca_all / f.name).exists():
            shutil.copy(f, ca_all / f.name)
    H.CA_DIR = ca_all
    ca = H.actions()
    ca["sid"] = [H._final_symbol(s, d, ch) if s in ch else s for s, d in zip(ca.symbol, ca.ex)]
    ca = ca[ca.ex <= CUT]
    # a 'Scheme Of Arrangement' from 2018 is left to the tester at run time (schemes.csv), which also covers Market Lab's rows
    ca = ca[~((ca.ex >= "2018-01-01") & (ca.kind == "demerger") & ~ca.subject.str.lower().str.contains("demerg"))]
    print(f"{len(ca)} early actions:", ca.kind.value_counts().to_dict(), flush=True)
    ca.to_csv(OUT / "early_actions.csv", index=False)
    adj = H.adjust(early.copy(), ca)

    current = {p.stem for p in ML_BARS.glob("*.pkl") if not p.stem.startswith("IDX_")}
    adj = adj[adj.sid.isin(current)]
    zpath = OUT / "early_bars.zip"
    n = 0
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for s, g in adj.groupby("sid"):
            g = g.sort_values("date").set_index("date")[["open", "high", "low", "close", "volume"]]
            g.index = g.index.strftime("%Y-%m-%d")
            z.writestr(f"{s}.csv", g.to_csv(float_format="%.4f"))
            n += 1
    print(f"early store: {n} shares, {len(adj):,} rows, {zpath.stat().st_size / 1e6:.1f} MB", flush=True)

    # ---- dividends 2008 .. today, ratio against the raw close before the ex-date
    raw = pd.concat([early[["sid", "date", "close"]], late[["sid", "date", "close"]]], ignore_index=True)
    raw = raw.drop_duplicates(["sid", "date"]).sort_values(["sid", "date"])
    by_sid = {s: g for s, g in raw.groupby("sid")}
    rows = []
    for f in sorted((EARLY / "ca").glob("*.json")) + sorted(ML_CA.glob("*.json")):
        for r in json.loads(f.read_text()):
            if str(r.get("series", "")).strip() not in ("EQ", "BE", "BZ"):
                continue
            ex = pd.to_datetime(r.get("exDate"), format="%d-%b-%Y", errors="coerce")
            if pd.isna(ex):
                continue
            fv = pd.to_numeric(str(r.get("faceVal", "")).strip(), errors="coerce")
            a = dividend_amount(r.get("subject", ""), float(fv) if np.isfinite(fv) else None)
            if not a:
                continue
            sym = str(r.get("symbol", "")).strip()
            s = H._final_symbol(sym, ex, ch) if sym in ch else sym
            g = by_sid.get(s)
            if g is None:
                continue
            before = g[g.date < ex]
            if not len(before) or not before.close.iloc[-1] > 0:
                continue
            rows.append({"sid": s, "ex": ex.date(), "amount": round(a, 4), "prev_close": float(before.close.iloc[-1]),
                         "ratio": a / float(before.close.iloc[-1]), "subject": " ".join(str(r.get("subject", "")).split())})
    dv = pd.DataFrame(rows).drop_duplicates(["sid", "ex", "amount"])
    dv = dv[dv.sid.isin(current)]
    bad = dv[~((dv.ratio > 0) & (dv.ratio < 0.3))]
    print(f"dividends: {len(dv)} (left out as implausible >= 30% of price: {len(bad)})", flush=True)
    print(bad.sort_values("ratio", ascending=False).head(10)[["sid", "ex", "amount", "prev_close", "subject"]].to_string(), flush=True)
    dv = dv[(dv.ratio > 0) & (dv.ratio < 0.3)]
    dv[["sid", "ex", "amount", "ratio"]].sort_values(["sid", "ex"]).to_csv(OUT / "dividends.csv", index=False, float_format="%.6f")
    dv.to_csv(OUT / "dividends_audit.csv", index=False)
    print("done", flush=True)

    # ---- 2018+ demergers NSE lists only as 'Scheme Of Arrangement' (Market Lab's parser needs the word 'demerger').
    # Only the (sid, ex-date) list is shipped; the tester checks the ex-date open against the previous close itself.
    sch = []
    for f in sorted((EARLY / "ca").glob("2018-01.json")) + sorted(ML_CA.glob("*.json")):
        for r in json.loads(f.read_text()):
            if str(r.get("series", "")).strip() not in ("EQ", "BE", "BZ"):
                continue
            s = " ".join(str(r.get("subject", "")).split()).lower()
            if "scheme of arrangement" not in s or any(k in s for k in ("demerg", "debenture", "bonus", "preference")):
                continue
            ex = pd.to_datetime(r.get("exDate"), format="%d-%b-%Y", errors="coerce")
            if pd.isna(ex) or ex < pd.Timestamp("2018-01-01"):
                continue
            sym = str(r.get("symbol", "")).strip()
            sch.append({"sid": H._final_symbol(sym, ex, ch) if sym in ch else sym, "ex": ex.date()})
    sch = pd.DataFrame(sch).drop_duplicates()
    sch = sch[sch.sid.isin(current)].sort_values(["sid", "ex"])
    sch.to_csv(OUT / "schemes.csv", index=False)
    print(f"schemes of arrangement 2018+: {len(sch)}", flush=True)

    # ---- Market Lab actions it misreads: a bonus of preference shares (NCRPS) or debentures is not a share bonus.
    mlc = pd.read_csv(ML_DATA / "bhav" / "corporate_actions.csv")
    bad = mlc[mlc.kind.isin(["bonus", "split", "consolidation"]) &
              mlc.subject.str.lower().str.contains("ncrps|preference|debenture|dvr|warrant|ncd|pref ")]
    bad[["sid", "ex", "factor", "subject"]].to_csv(OUT / "ml_fixes.csv", index=False)
    print(f"Market Lab misread actions to undo: {len(bad)}", flush=True)


if __name__ == "__main__":
    {"download": download, "build": build}[sys.argv[1]](Path(sys.argv[2]).resolve())
