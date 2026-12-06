"""Indian prices from exchange records (strategy_tester/india.py): parsing, adjustment arithmetic and routing."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from strategy_tester import data, india


def _px(closes, start="2024-01-01", opens=None):
    idx = pd.bdate_range(start, periods=len(closes))
    c = np.asarray(closes, dtype=float)
    o = np.asarray(opens if opens is not None else closes, dtype=float)
    return pd.DataFrame({"Open": o, "High": np.maximum(o, c), "Low": np.minimum(o, c), "Close": c,
                         "Volume": 1000.0}, index=idx)


@pytest.mark.parametrize("subject, fv, want", [
    ("Interim Dividend - Rs 5 Per Share", None, 5.0),
    ("Int Div-Rs.3/- Per Share Purpose Revised", None, 3.0),
    ("Div Fin-Rs18+Spl-18 Pr Sh", None, 36.0),
    ("Div-Int Re .50+Spl Re .50purpose Revised", None, 1.0),
    ("Dividend - Rs 0 .70 Per Share", None, 0.7),
    ("AGM/Div Fin 20% + Int 80%purpose revised", 2.0, 2.0),
    ("Final Dividend Rs.6.50 Per Share And Special Dividend Rs.60 Per Share", None, 66.5),
    ("Interim Dividend - Rs 2.50 Per Share For FY 2015-16", None, 2.5),
    ("Agm/Div-Rs.2/Fv Rs10tors5", None, 2.0),
    ("Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share", None, None),
    ("Bonus 1:1", None, None),
    ("Interim Dividend", None, None),
])
def test_dividend_amount(subject, fv, want):
    got = india.dividend_amount(subject, fv)
    assert (got is None and want is None) or got == pytest.approx(want)


def test_dividends_scale_prices_before_the_ex_date():
    px = _px([100, 100, 98, 98])
    divs = pd.DataFrame({"sid": ["X"], "ex": [px.index[2]], "amount": [2.0], "ratio": [np.nan]})
    out = india.add_dividends(px, divs)
    assert out.Close.iloc[:2].tolist() == pytest.approx([98, 98])          # 100 * (1 - 2/100)
    assert out.Close.iloc[2:].tolist() == [98, 98]
    # a stored ratio (worked out against the raw close) wins over the served price
    divs["ratio"] = 0.05
    assert india.add_dividends(px, divs).Close.iloc[0] == pytest.approx(95)
    # implausible dividends (30% or more of the price) are ignored
    divs["ratio"] = 0.5
    assert india.add_dividends(px, divs).Close.iloc[0] == 100


def test_join_scales_the_early_store_to_market_labs_level():
    early = _px([10, 11, 12, 13], start="2017-12-27")            # raw level
    ml = _px([26, 28, 30], start="2018-01-01") / 2.0              # Market Lab halved everything (a later 1:1 bonus)
    ml["Volume"] = 2000.0
    joined = india._join(early, ml)
    assert joined.index.is_monotonic_increasing and not joined.index.duplicated().any()
    common = early.index.intersection(ml.index)[-1]
    k = ml.at[common, "Close"] / early.at[common, "Close"]
    assert joined.Close.iloc[0] == pytest.approx(10 * k)
    assert joined.loc[ml.index, "Close"].tolist() == ml.Close.tolist()


def test_join_is_continuous_when_market_lab_adjusts_inside_the_overlap():
    early = _px([100, 100, 100, 60, 60], start="2017-12-28")     # unadjusted demerger drop on 3 Jan
    ml = _px([60, 60, 60, 60], start="2018-01-01")               # Market Lab already scaled days before 3 Jan
    joined = india._join(early, ml)
    assert joined.Close.tolist() == pytest.approx([60] * 6)


def test_misread_bonus_is_undone_only_while_the_fake_jump_is_there():
    bad = _px([130, 131, 662, 660], opens=[130, 131, 662, 661])  # Market Lab divided early prices by 5
    fixes = pd.DataFrame({"sid": ["TVSMOTOR"], "ex": [bad.index[2]], "factor": [0.2]})
    out = india.undo_misread(bad, fixes)
    assert out.Close.iloc[1] == pytest.approx(655)
    good = _px([655, 656, 662, 660])                             # already correct: nothing changes
    assert india.undo_misread(good, fixes).Close.tolist() == good.Close.tolist()


def test_scheme_of_arrangement_adjusts_only_a_real_demerger_drop():
    px = _px([100, 100, 60, 61], opens=[100, 100, 60, 60])
    ev = pd.DataFrame({"sid": ["X"], "ex": [px.index[2]]})
    out = india.add_demergers(px, ev)
    assert out.Close.iloc[0] == pytest.approx(60)
    merger = _px([100, 100, 99, 99])                             # no drop: a merger, say
    assert india.add_demergers(merger, ev).Close.tolist() == merger.Close.tolist()


def test_weekly_bars_are_stamped_with_their_first_session():
    d = _px(list(range(1, 11)), start="2024-01-03")              # Wed 3 Jan .. Tue 16 Jan
    w = india.resample(d, "1wk")
    assert [x.strftime("%Y-%m-%d") for x in w.index] == ["2024-01-03", "2024-01-08", "2024-01-15"]
    assert w.Open.iloc[1] == 4 and w.Close.iloc[1] == 8 and w.Volume.iloc[1] == 5000


def test_hourly_index_bars_start_at_0915(monkeypatch):
    idx = pd.date_range("2024-01-02 09:15", "2024-01-02 15:29", freq="1min")
    m = pd.DataFrame({"Open": np.arange(len(idx), dtype=float), "High": np.arange(len(idx)) + 1.0,
                      "Low": np.arange(len(idx)) - 1.0, "Close": np.arange(len(idx)) + 0.5}, index=idx)
    from strategy_tester.intraday import store
    monkeypatch.setattr(store, "load", lambda name, *a, **k: m)
    h = india.hourly_index("NIFTY")
    assert [t.strftime("%H:%M") for t in h.index] == ["09:15", "10:15", "11:15", "12:15", "13:15", "14:15", "15:15"]
    assert h.Open.iloc[0] == 0 and h.Close.iloc[0] == 59.5 and h.Close.iloc[-1] == m.Close.iloc[-1]


def test_routing():
    assert india.source("RELIANCE.NS", "1d") == "nse" and india.source("RELIANCE.NS", "1wk") == "nse"
    assert india.source("RELIANCE.NS", "1h") is None                 # hourly shares stay on Yahoo
    assert india.source("RELIANCE.BO", "1d") is None
    assert india.source("^NSEI", "1d") == "kite_day" and india.source("^NSEI", "1h") == "kite_minute"
    assert india.source("^CNXIT", "1h") is None and india.source("AAPL", "1d") is None


def test_get_history_uses_exchange_data_and_falls_back_to_yahoo(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "CACHE_DIR", tmp_path)
    data._mem_cache.clear()
    nse = _px([100, 101, 102] * 20)
    yahoo = _px([1, 2, 3] * 20)
    monkeypatch.setattr(data, "_download", lambda t, i: yahoo)
    monkeypatch.setattr(india, "history", lambda t, i: (nse, india.SRC_NSE))
    assert data.get_history("INFY.NS").Close.iloc[0] == 100
    assert data.source_of("INFY.NS") == india.SRC_NSE

    def gone(t, i):
        raise india.Unavailable("no file")
    monkeypatch.setattr(india, "history", gone)
    data._mem_cache.clear()
    assert data.get_history("TCS.NS").Close.iloc[0] == 1
    assert data.source_of("TCS.NS") == data.YAHOO
    assert data.get_history("AAPL").Close.iloc[0] == 1 and data.source_of("AAPL") == data.YAHOO
    data._mem_cache.clear()


def test_backtest_result_names_its_source(monkeypatch):
    px = _px(np.linspace(100, 200, 400), start="2020-01-01")
    monkeypatch.setattr(data, "get_history", lambda t, interval="1d": px)
    data._sources[("RELIANCE.NS", "1d")] = india.SRC_NSE
    from strategy_tester import engine
    r = engine.run_backtest("RELIANCE.NS", "sma_cross", {"fast": 10, "slow": 30}, "2020-03-01", None, "1d",
                            robustness=False, detail=False)
    assert r["data_source"].startswith("Prices: NSE end-of-day files")
    assert px.index[-1].strftime("%Y-%m-%d") in r["data_source"]


def test_kite_failure_falls_back_to_stored_candles_and_waits(monkeypatch, tmp_path):
    monkeypatch.setattr(india, "DAILY_DIR", tmp_path)
    india._kite_retry_after.clear()
    stored = _px(np.linspace(100, 120, 60), start="2024-01-01")
    stored.to_csv(tmp_path / "NIFTY.csv.gz", compression="gzip")
    calls = []

    class Broken:
        def historical_data(self, *a, **k):
            calls.append(1)
            raise RuntimeError("token expired")
    monkeypatch.setattr(india._time, "sleep", lambda s: None)
    a = india.kite_daily("^NSEI", kite=Broken(), max_age_s=0)
    b = india.kite_daily("^NSEI", kite=Broken(), max_age_s=0)         # inside the 30-minute wait: Kite not asked
    assert len(a) == len(b) == 60 and len(calls) == 2
    india._kite_retry_after.clear()
