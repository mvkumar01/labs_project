"""Indian prices from the exchanges' own records instead of Yahoo Finance.

Shares (SYMBOL.NS; daily, weekly and monthly bars):
  * Recent years: Market Lab's NSE store, ~/market-lab/data/bars/1d/<SYMBOL>.pkl (from 2020 on PA). NSE's end-of-day
    file (bhavcopy) for every session, adjusted for splits, bonuses, consolidations, rights and demergers from NSE's
    corporate-action list, and appended after each close by Market Lab.
  * 2008 to Jan 2020: the tester's own store, built once from the same NSE files with the same adjustment
    (data/strategy_tester/nse/early_bars.zip, one CSV per share; tools/build_nse_store.py), joined to the Market Lab
    file at their last common session so the two read as one series.
  * Dividends come from NSE's corporate-action list (data/strategy_tester/nse/dividends.csv, plus any newer months
    Market Lab has fetched) and are added back the way Yahoo's adjusted close does it: on each ex-date every earlier
    price is scaled by (1 - dividend / previous close). A holding therefore earns its dividends.
Indices (^NSEI, ^NSEBANK, ^BSESN, ^CNXIT, ^CNXFIN): Kite day candles, cached under data/strategy_tester/daily/;
hourly bars for NIFTY, BANKNIFTY and SENSEX are built from the Kite minute store.

Anything else (BSE listings, ETFs, shares NSE does not list, hourly bars for shares) stays on Yahoo. history() raises
Unavailable whenever this module cannot serve a ticker, and the caller falls back to Yahoo.
Nothing here places orders or calls Kite's quote endpoints: only historical candles.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import threading
import time as _time
import zipfile
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

log = logging.getLogger("strategy-tester.india")

LABS_DATA = Path(__file__).resolve().parents[1] / "data" / "strategy_tester"
ML_BARS = Path(os.environ.get("ST_NSE_BARS") or Path.home() / "market-lab" / "data" / "bars" / "1d")
ML_CA = Path(os.environ.get("ST_NSE_CA") or ML_BARS.parents[1] / "bhav" / "ca")
NSE_DIR = Path(os.environ.get("ST_NSE_DIR") or LABS_DATA / "nse")
DAILY_DIR = Path(os.environ.get("ST_DAILY_DIR") or LABS_DATA / "daily")
IST = timezone(timedelta(hours=5, minutes=30))

# Yahoo-style index tickers -> (store name, Kite instrument token)
KITE_INDEX = {"^NSEI": ("NIFTY", 256265), "^NSEBANK": ("BANKNIFTY", 260105), "^BSESN": ("SENSEX", 265),
              "^CNXIT": ("NIFTYIT", 259849), "^CNXFIN": ("FINNIFTY", 257801)}
MINUTE_INDEX = {"^NSEI": "NIFTY", "^NSEBANK": "BANKNIFTY", "^BSESN": "SENSEX"}
KITE_FIRST = date(2005, 1, 1)
KITE_CHUNK_DAYS = 1900          # Kite returns up to 2000 day candles per request

SRC_NSE = "NSE end-of-day files (splits, bonuses, rights and demergers adjusted; dividends added back)"
SRC_KITE_DAY = "Kite daily index candles"
SRC_KITE_MIN = "Kite one-minute index bars, grouped into hours"


class Unavailable(RuntimeError):
    """This module has no data for the ticker/interval: use Yahoo instead."""


# --------------------------------------------------------------------------------------------------- routing
def nse_symbol(ticker: str) -> str | None:
    t = ticker.upper()
    if t.endswith(".NS"):
        return t[:-3]
    return None


def source(ticker: str, interval: str) -> str | None:
    """Which exchange-data route serves this ticker/interval (None = Yahoo)."""
    t = ticker.upper()
    if interval in ("1d", "1wk", "1mo"):
        if nse_symbol(t):
            return "nse"
        if t in KITE_INDEX:
            return "kite_day"
    elif interval in ("1h", "60m") and t in MINUTE_INDEX:
        return "kite_minute"
    return None


def history(ticker: str, interval: str) -> tuple[pd.DataFrame, str]:
    """(bars with Open High Low Close Volume on a tz-naive exchange-clock index, source label)."""
    route = source(ticker, interval)
    if route is None:
        raise Unavailable(ticker)
    if route == "kite_minute":
        return hourly_index(MINUTE_INDEX[ticker.upper()]), SRC_KITE_MIN
    daily = nse_share(nse_symbol(ticker)) if route == "nse" else kite_daily(ticker.upper())
    label = SRC_NSE if route == "nse" else SRC_KITE_DAY
    return (daily if interval == "1d" else resample(daily, interval)), label


def resample(daily: pd.DataFrame, interval: str) -> pd.DataFrame:
    """Weekly (Monday-Sunday) or monthly bars from daily ones, each stamped with its first session (as Yahoo does)."""
    key = daily.index.to_period("W-SUN" if interval == "1wk" else "M")
    g = daily.groupby(key)
    out = pd.DataFrame({"Open": g["Open"].first(), "High": g["High"].max(), "Low": g["Low"].min(),
                        "Close": g["Close"].last(), "Volume": g["Volume"].sum()})
    out.index = pd.DatetimeIndex(g.apply(lambda x: x.index[0]).to_numpy())
    return out


# --------------------------------------------------------------------------------------------------- shares
def _read_ml_pickle(path: Path) -> pd.DataFrame:
    """Market Lab writes its pickles with numpy 2; the labs interpreter may run numpy 1, whose modules are named
    numpy.core rather than numpy._core. Map the names while unpickling."""
    from pandas.compat.pickle_compat import Unpickler

    class _U(Unpickler):
        def find_class(self, module, name):
            if module.startswith("numpy._core"):
                try:
                    import numpy._core  # noqa: F401  (numpy 2: nothing to map)
                except ImportError:
                    module = "numpy.core" + module[len("numpy._core"):]
            return super().find_class(module, name)

    with open(path, "rb") as f:
        return _U(f).load()


def _frame(d: pd.DataFrame) -> pd.DataFrame:
    idx = pd.DatetimeIndex(d.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    out = pd.DataFrame({"Open": d["open"].astype(float).to_numpy(), "High": d["high"].astype(float).to_numpy(),
                        "Low": d["low"].astype(float).to_numpy(), "Close": d["close"].astype(float).to_numpy(),
                        "Volume": d["volume"].astype(float).fillna(0).to_numpy()},
                       index=pd.DatetimeIndex(idx.normalize().to_numpy(dtype="datetime64[ns]")))
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out.dropna(subset=["Close"])


_early_lock = threading.Lock()
_early_zip: dict = {}


def _early(sym: str) -> pd.DataFrame | None:
    p = NSE_DIR / "early_bars.zip"
    if not p.is_file():
        return None
    with _early_lock:
        z = _early_zip.get("z")
        if z is None or _early_zip.get("mtime") != p.stat().st_mtime:
            z = zipfile.ZipFile(p)
            _early_zip.update(z=z, mtime=p.stat().st_mtime, names=set(z.namelist()))
        name = f"{sym}.csv"
        if name not in _early_zip["names"]:
            return None
        raw = z.read(name)
    t = pd.read_csv(io.BytesIO(raw), index_col=0, parse_dates=True)
    return _frame(t)


def _join(early: pd.DataFrame | None, ml: pd.DataFrame) -> pd.DataFrame:
    """Scale the early store to the Market Lab file's adjustment level at the switch-over (their first common session),
    then append. Scaling there, not later in the overlap, keeps the seam continuous even when the two stores treat an
    action inside the overlap differently (Market Lab adjusts 2018-19 scheme-of-arrangement demergers since its fix)."""
    if early is None or not len(early):
        return ml
    common = early.index.intersection(ml.index)
    if not len(common):
        return ml
    d = common[0]
    k = float(ml.at[d, "Close"]) / float(early.at[d, "Close"])
    if not np.isfinite(k) or k <= 0:
        return ml
    old = early[early.index < ml.index[0]].copy()
    for c in ("Open", "High", "Low", "Close"):
        old[c] = old[c] * k
    old["Volume"] = old["Volume"] / k
    return pd.concat([old, ml])


_DIV_WORD = re.compile(r"div(?!is)")
_DIV_STOP = re.compile(r"bonus|split|rights|face value|\bfv\b|purpose|record|\brd\b|\bbc\b|book clos|date|revised|demerg|"
                       r"consolid|buy ?back|\bagm\b|\begm\b|\bfy\b|\bfor\b|financial year|\(")
_NUM = re.compile(r"\d+(?:\.\d+)?")


def dividend_amount(subject: str, face_value: float | None = None) -> float | None:
    """Rupees per share from an NSE corporate-action subject. Handles the current wording ('Interim Dividend - Rs 5
    Per Share'), the pre-2018 short forms ('Int Div-Rs.3/-', 'Div Fin-Rs18+Spl-18 Pr Sh', 'Div-Fin Re0.25+Spl Re0.35')
    and percentages of face value ('AGM/Div Fin 20% + Int 80%'). Several dividends on one line are added.
    None if the line is not a dividend or names no amount."""
    s = " ".join(str(subject).split()).lower().replace("sub-division", "").replace("sub division", "")
    s = re.sub(r"(\d)\s*\.\s*\.?\s*(\d)", r"\1.\2", s)          # 'Rs 0 .70', 'Re 0..30' -> 0.70, 0.30
    s = re.sub(r"(?<=\s)\.(\d)", r"0.\1", s)                    # 'Re .50' -> 0.50 ('Rs.5' stays 5)
    m = _DIV_WORD.search(s)
    if not m:
        return None
    sub = s[m.start():]
    stop = _DIV_STOP.search(sub, 3)
    if stop:
        sub = sub[:stop.start()]
    if "%" in sub:
        pct = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*%", sub)]
        return sum(pct) * face_value / 100.0 if pct and face_value and face_value > 0 else None
    nums = [float(x) for x in _NUM.findall(sub)]
    return sum(nums) if nums and sum(nums) > 0 else None


_div_cache: dict = {}


def _dividends() -> pd.DataFrame:
    """sid, ex, amount, ratio (dividend / previous raw close), built offline, plus newer months from Market Lab's
    corporate-action files (their ratio is worked out later against the served prices)."""
    p = NSE_DIR / "dividends.csv"
    key = (p.stat().st_mtime if p.is_file() else 0, max((f.stat().st_mtime for f in ML_CA.glob("*.json")), default=0)
           if ML_CA.is_dir() else 0)
    if _div_cache.get("key") == key:
        return _div_cache["df"]
    base = pd.read_csv(p, parse_dates=["ex"]) if p.is_file() else pd.DataFrame(columns=["sid", "ex", "amount", "ratio"])
    upto = base["ex"].max() if len(base) else pd.Timestamp("2018-01-01")
    rows = []
    if ML_CA.is_dir():
        for f in sorted(ML_CA.glob("*.json")):
            try:
                if pd.Period(f.stem, "M").end_time < upto:
                    continue
                items = json.loads(f.read_text())
            except Exception:
                continue
            for r in items:
                if str(r.get("series", "")).strip() not in ("EQ", "BE", "BZ"):
                    continue
                ex = pd.to_datetime(r.get("exDate"), format="%d-%b-%Y", errors="coerce")
                if pd.isna(ex) or ex <= upto:
                    continue
                fv = pd.to_numeric(str(r.get("faceVal", "")).strip(), errors="coerce")
                a = dividend_amount(r.get("subject", ""), float(fv) if np.isfinite(fv) else None)
                if a:
                    rows.append({"sid": str(r.get("symbol", "")).strip(), "ex": ex, "amount": a, "ratio": np.nan})
    df = pd.concat([base, pd.DataFrame(rows)], ignore_index=True) if rows else base
    df = df.drop_duplicates(["sid", "ex", "amount"])
    _div_cache.update(key=key, df=df)
    return df


def add_dividends(px: pd.DataFrame, divs: pd.DataFrame) -> pd.DataFrame:
    """Back-adjust OHLC for cash dividends (total return), as Yahoo's adjusted close does."""
    if divs is None or not len(divs) or not len(px):
        return px
    f = np.ones(len(px))
    idx = px.index
    close = px["Close"].to_numpy()
    for r in divs.sort_values("ex").itertuples():
        k = int(idx.searchsorted(pd.Timestamp(r.ex)))     # first session on/after the ex-date
        if k <= 0 or k >= len(idx):
            continue
        ratio = r.ratio if np.isfinite(r.ratio) else r.amount / close[k - 1] if close[k - 1] > 0 else np.nan
        if not np.isfinite(ratio) or not 0 < ratio < 0.3:   # a dividend above 30% of the price is a data error
            continue
        f[:k] *= 1 - ratio
    out = px.copy()
    for c in ("Open", "High", "Low", "Close"):
        out[c] = out[c] * f
    return out


_fix_cache: dict = {}


def _ml_fixes() -> pd.DataFrame:
    """sid, ex, factor: adjustments Market Lab applied for actions that do not change the share count (a bonus of
    preference shares or debentures, e.g. TVS Motor's 'Bonus NCRPS 4:1' of Aug 2025, read as a 4:1 share bonus)."""
    p = NSE_DIR / "ml_fixes.csv"
    key = p.stat().st_mtime if p.is_file() else 0
    if _fix_cache.get("key") != key:
        _fix_cache.update(key=key, df=pd.read_csv(p, parse_dates=["ex"]) if p.is_file()
                          else pd.DataFrame(columns=["sid", "ex", "factor"]))
    return _fix_cache["df"]


def undo_misread(px: pd.DataFrame, fixes: pd.DataFrame) -> pd.DataFrame:
    """Reverse a wrong back-adjustment, but only while the data still shows it: the ex-date open is about
    1/factor times the previous close (a fake jump). Once Market Lab corrects its file nothing is reversed twice."""
    if fixes is None or not len(fixes) or not len(px):
        return px
    out = px.copy()
    for r in fixes.itertuples():
        k = int(out.index.searchsorted(pd.Timestamp(r.ex)))
        if not 0 < k < len(out) or not 0 < r.factor < 1:
            continue
        jump = float(out["Open"].iloc[k]) / float(out["Close"].iloc[k - 1])
        if 0.75 < jump * r.factor < 1.33:
            for c in ("Open", "High", "Low", "Close"):
                out.iloc[:k, out.columns.get_loc(c)] /= r.factor
            out.iloc[:k, out.columns.get_loc("Volume")] *= r.factor
    return out


_sch_cache: dict = {}


def _schemes() -> pd.DataFrame:
    """sid, ex for every 'Scheme Of Arrangement' since 2018 (schemes.csv, plus newer months of Market Lab's
    corporate-action files). NSE often lists a demerger only under that name, which Market Lab's adjustment misses."""
    p = NSE_DIR / "schemes.csv"
    key = (p.stat().st_mtime if p.is_file() else 0, max((f.stat().st_mtime for f in ML_CA.glob("*.json")), default=0)
           if ML_CA.is_dir() else 0)
    if _sch_cache.get("key") == key:
        return _sch_cache["df"]
    base = pd.read_csv(p, parse_dates=["ex"]) if p.is_file() else pd.DataFrame(columns=["sid", "ex"])
    upto = base["ex"].max() if len(base) else pd.Timestamp("2018-01-01")
    rows = []
    if ML_CA.is_dir():
        for f in sorted(ML_CA.glob("*.json")):
            try:
                if pd.Period(f.stem, "M").end_time < upto:
                    continue
                items = json.loads(f.read_text())
            except Exception:
                continue
            for r in items:
                s = " ".join(str(r.get("subject", "")).split()).lower()
                if str(r.get("series", "")).strip() not in ("EQ", "BE", "BZ") or "scheme of arrangement" not in s or \
                        any(k in s for k in ("demerg", "debenture", "bonus", "preference")):
                    continue
                ex = pd.to_datetime(r.get("exDate"), format="%d-%b-%Y", errors="coerce")
                if not pd.isna(ex) and ex > upto:
                    rows.append({"sid": str(r.get("symbol", "")).strip(), "ex": ex})
    df = pd.concat([base, pd.DataFrame(rows)], ignore_index=True).drop_duplicates() if rows else base
    _sch_cache.update(key=key, df=df)
    return df


def add_demergers(px: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """A demerger NSE listed only as a scheme of arrangement: when the ex-date open is 5% to 70% below the previous
    close (the price discovered for what remains), scale every earlier price by that ratio, as Market Lab does for the
    demergers it recognises. A scheme with no such drop (a merger, say) changes nothing."""
    if events is None or not len(events) or not len(px):
        return px
    out = px.copy()
    for ex in sorted(pd.to_datetime(events["ex"]), reverse=True):
        k = int(out.index.searchsorted(pd.Timestamp(ex)))
        if not 0 < k < len(out):
            continue
        f = float(out["Open"].iloc[k]) / float(out["Close"].iloc[k - 1])
        if 0.3 < f < 0.95:
            for c in ("Open", "High", "Low", "Close"):
                out.iloc[:k, out.columns.get_loc(c)] *= f
            out.iloc[:k, out.columns.get_loc("Volume")] /= f
    return out


def nse_share(sym: str) -> pd.DataFrame:
    path = ML_BARS / f"{sym}.pkl"
    if not path.is_file():
        raise Unavailable(f"{sym} is not in the NSE store")
    try:
        ml = _frame(_read_ml_pickle(path))
    except Exception as exc:
        log.warning("NSE store unreadable for %s: %s", sym, exc)
        raise Unavailable(str(exc)) from exc
    try:
        early = _early(sym)
    except Exception as exc:
        log.warning("early NSE store unreadable for %s: %s", sym, exc)
        early = None
    px = _join(early, ml)
    try:
        fx = _ml_fixes()
        px = undo_misread(px, fx[fx["sid"] == sym])
    except Exception as exc:
        log.warning("misread-action check skipped for %s: %s", sym, exc)
    try:
        s = _schemes()
        px = add_demergers(px, s[s["sid"] == sym])
    except Exception as exc:
        log.warning("scheme-of-arrangement check skipped for %s: %s", sym, exc)
    try:
        d = _dividends()
        px = add_dividends(px, d[d["sid"] == sym])
    except Exception as exc:
        log.warning("dividends not applied to %s: %s", sym, exc)
    if len(px) < 30:
        raise Unavailable(f"{sym}: too little NSE history")
    return px


def last_session(df: pd.DataFrame) -> str:
    return df.index[-1].strftime("%Y-%m-%d") if len(df) else ""


# --------------------------------------------------------------------------------------------------- indices
_kite_lock = threading.Lock()
_kite_retry_after: dict[str, float] = {}
KITE_RETRY_S = 1800             # after a failed top-up, use the stored candles for 30 minutes before asking Kite again


def _kite():
    from .intraday.store import _kite as k
    return k()


def _kite_days(kite, token: int, start: date, end: date) -> pd.DataFrame:
    rows, d = [], start
    while d <= end:
        e = min(end, d + timedelta(days=KITE_CHUNK_DAYS))
        for attempt in range(2):
            try:
                rows += kite.historical_data(token, datetime.combine(d, time(0, 0)), datetime.combine(e, time(23, 59)), "day")
                break
            except Exception:
                if attempt == 1:
                    raise
                _time.sleep(2)
        _time.sleep(0.4)
        d = e + timedelta(days=1)
    if not rows:
        return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])
    f = pd.DataFrame(rows)
    ts = pd.to_datetime(f["date"])
    if getattr(ts.dt, "tz", None) is not None:
        ts = ts.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    out = pd.DataFrame({"Open": f["open"].astype(float).to_numpy(), "High": f["high"].astype(float).to_numpy(),
                        "Low": f["low"].astype(float).to_numpy(), "Close": f["close"].astype(float).to_numpy(),
                        "Volume": 0.0}, index=pd.DatetimeIndex(ts.dt.normalize().to_numpy()))
    return out[~out.index.duplicated(keep="last")].sort_index()


def kite_daily(ticker: str, kite=None, max_age_s: float = 6 * 3600) -> pd.DataFrame:
    """Index day candles from Kite, kept in DAILY_DIR/<name>.csv.gz. Topped up when the file is older than
    max_age_s; if Kite cannot be reached the stored file is used, and with no file the caller falls back to Yahoo."""
    name, token = KITE_INDEX[ticker]
    p = DAILY_DIR / f"{name}.csv.gz"
    have = None
    if p.is_file():
        have = pd.read_csv(p, index_col=0, parse_dates=True, compression="gzip")
        if _time.time() - p.stat().st_mtime < max_age_s:
            return have
    if os.environ.get("ST_KITE_DAILY", "1") != "1" or (have is not None and _time.time() < _kite_retry_after.get(name, 0)):
        if have is not None:
            return have
        raise Unavailable(f"no stored day candles for {name}")
    try:
        with _kite_lock:
            now = datetime.now(IST)
            start = (have.index[-1].date() - timedelta(days=7)) if have is not None and len(have) else KITE_FIRST
            new = _kite_days(kite or _kite(), token, start, now.date())
            if now.time() < time(15, 35):                     # completed sessions only
                new = new[new.index < pd.Timestamp(now.date())]
            full = pd.concat([have, new]) if have is not None else new
            full = full[~full.index.duplicated(keep="last")].sort_index()
            if len(full) < 30:
                raise Unavailable(f"Kite returned too little history for {name}")
            DAILY_DIR.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".tmp")
            full.to_csv(tmp, compression="gzip", float_format="%.2f")
            os.replace(tmp, p)
            return full
    except Unavailable:
        if have is not None:
            return have
        raise
    except Exception as exc:
        log.warning("Kite day candles for %s unavailable: %s", name, exc)
        _kite_retry_after[name] = _time.time() + KITE_RETRY_S
        if have is not None:
            return have
        raise Unavailable(str(exc)) from exc


def hourly_index(name: str) -> pd.DataFrame:
    """60-minute bars 09:15, 10:15 ... 15:15 (the last one 15:15-15:29) from the Kite minute store."""
    from .intraday import store
    try:
        m = store.load(name)
    except Exception as exc:
        raise Unavailable(str(exc)) from exc
    if not len(m):
        raise Unavailable(f"no minute bars for {name}")
    day = m.index.normalize()
    slot = ((m.index - day - pd.Timedelta(hours=9, minutes=15)) // pd.Timedelta(hours=1)).astype(int)
    key = day + pd.Timedelta(hours=9, minutes=15) + pd.to_timedelta(slot, unit="h")
    g = m.groupby(key)
    out = pd.DataFrame({"Open": g["Open"].first(), "High": g["High"].max(), "Low": g["Low"].min(),
                        "Close": g["Close"].last()})
    out["Volume"] = 0.0
    out.index = pd.DatetimeIndex(out.index)
    return out
