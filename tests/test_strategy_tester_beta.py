from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from flask import Flask

from strategy_tester import engine as daily, flask_app, service
from strategy_tester.intraday import engine, options, rules


def test_preview_keeps_the_exact_approved_rule(monkeypatch):
    app = Flask(__name__)
    app.secret_key = "test-only"
    flask_app.install(app)
    monkeypatch.setattr(flask_app, "_rate_limited", lambda: False)
    monkeypatch.setattr(service, "intraday_query", lambda prompt, started, spec: spec)
    client = app.test_client()
    url = "/labs/strategy-tester/api/query"
    base = "Buy NIFTY ATM call at 9:20 and exit at 15:15"
    plain = client.post(url, json={"prompt": base, "preview": True}).get_json()
    punctuated = client.post(url, json={"prompt": base + ".", "preview": True}).get_json()
    assert plain["spec"] == punctuated["spec"]
    assert punctuated["spec"]["rule"]["exit_time"] == "15:15"
    confirmed = client.post(url, json={"confirmation": punctuated["confirmation"], "prompt": "Ignored"})
    assert confirmed.get_json() == punctuated["spec"]
    assert client.post(url, json={"confirmation": "invalid"}).status_code == 409
    for prompt in (base + " only when yesterday was a profitable day.",
                   "Sell NIFTY ATM straddle at 9:20 and exit at 15:15.",
                   "Sell NIFTY ATM put at 9:20 and exit at 15:15."):
        assert client.post(url, json={"prompt": prompt, "preview": True}).status_code == 422


def test_missing_spot_open_stays_missing():
    times = pd.to_datetime(["2026-11-16 09:15", "2026-11-17 09:35", "2026-11-17 15:25"])
    bars = pd.DataFrame({col: [24_000.0, 25_000.0, 25_050.0] for col in ("Open", "High", "Low", "Close")},
                        index=times)
    market = engine.Market("NIFTY", bars)
    assert np.isnan(market.o[1, engine.k_of("09:20")])
    assert np.isnan(market.day_open[1])
    assert market.requested_days(None, None).tolist() == [1]
    assert market.slice_days(None, None).tolist() == []


def _option_replay(monkeypatch, close_at, capital=200_000, short=False):
    day = pd.Timestamp("2026-11-17")
    spot = np.full((1, engine.MINUTES), 25_000.0)
    market = SimpleNamespace(days=pd.DatetimeIndex([day]), o=spot, h=spot, l=spot, c=spot,
                             observed=np.full(spot.shape, True))
    bid = np.full(engine.MINUTES, np.nan)
    ask = bid.copy()
    bid[[5, 18, 31]], ask[[5, 18, 31]] = [99, 97, 99], [100, 98, 100]
    if close_at is not None:
        bid[close_at], ask[close_at] = 95, 96
    first_bid = bid.copy()
    first_ask = ask.copy()
    first_bid[[18, 31]] = first_ask[[18, 31]] = np.nan
    paths = {"bid": [first_bid, bid], "ask": [first_ask, ask]}
    book = SimpleNamespace(pos={day.date(): 0}, days=[day.date()], expiries=[(day.date(),)], step=50,
                           strike0=[25_000], path=lambda side, i, ei, ti, si: paths[side][si])
    rule = rules.Rule(symbol="NIFTY", option={"mode": "sell" if short else "buy"}, max_trades=2,
                      capital=capital, short_margin_per_lot=180_000 if short else None)
    event = np.zeros_like(spot)
    event[0, [5, 18]] = 1
    monkeypatch.setattr(options, "choose", lambda book, i, opt, ti, k, spot, sell: (0, 0 if k == 5 else 1))
    monkeypatch.setattr(engine, "index_exit",
                        lambda mk, rule, d, k, *args, **kwargs: (16 if k == 5 else 31, 25_000, "Stop loss", True))
    return options.simulate(market, rule, book, np.array([0]), event)


def test_option_replay_waits_for_fill_before_reentry(monkeypatch):
    trades, pnl, stats = _option_replay(monkeypatch, close_at=20)
    assert [(trade["k_in"], trade["k_out"]) for trade in trades] == [(5, 20)]
    assert stats["late_exit_quotes"] == 1
    assert pnl.sum() == pytest.approx(trades[0]["net_rs"])


def test_option_exit_without_quote_stays_unresolved(monkeypatch):
    trades, _, stats = _option_replay(monkeypatch, close_at=None)
    assert trades == []
    assert stats["unresolved_exit"]["trigger_time"] == "2026-11-17 09:31:00"


@pytest.mark.parametrize(("capital", "short"), [(5_000, False), (100_000, True)])
def test_option_entries_respect_buying_power(monkeypatch, capital, short):
    trades, pnl, stats = _option_replay(monkeypatch, close_at=20, capital=capital, short=short)
    assert not trades and pnl.sum() == 0
    assert stats["insufficient_capital"] == 2


def test_daily_replay_stops_trading_after_capital_is_exhausted():
    times = pd.date_range("2026-01-01", periods=4)
    bars = pd.DataFrame({col: [100.0, 100.0, 250.0, 150.0] for col in ("Open", "High", "Low", "Close")},
                        index=times)
    config = daily.BacktestConfig(capital=100, allow_short=True, commission_bps=0, slippage_bps=0)
    output = daily.simulate(bars, pd.Series([-1, 1, 1, 1], index=times), 1, config)
    assert output.equity.tolist() == [100, -50, -50]
    assert [trade["side"] for trade in output.trades] == ["Short"]


def test_unvalidated_results_have_no_score():
    result = {"strategy": "intraday_rule", "mode": "intraday",
              "metrics": {"cagr": 10, "sharpe": 1.5, "trades": 40}, "benchmark": {},
              "robustness": {"sensitivity": {"stability": 80}}}
    verdict = daily.strategy_verdict(result)
    assert verdict["label"] == "Insufficient evidence"
    assert verdict["score"] is None

def test_walk_forward_and_drawdown_include_the_first_loss():
    from types import SimpleNamespace
    from strategy_tester import validation

    index = pd.date_range("2023-01-01 13:00", periods=230, freq="h")
    df = pd.DataFrame({"Open": 100.0, "Close": 100.0}, index=index)
    df.iloc[92, 1] = 95
    config = daily.BacktestConfig(capital=250)
    strategy = SimpleNamespace(params=[], fn=lambda bars, params, short: pd.Series(1, index=bars.index))

    def simulate(bars, _targets, start, cfg):
        equity = pd.Series(cfg.capital, index=bars.index[start:])
        equity.iloc[0] *= 0.9
        return SimpleNamespace(equity=equity, trades=[])

    report = validation.walk_forward(df, strategy, {}, 0, config, 8760, simulate)
    equity = report["equity"]
    assert equity.iloc[0] == 225
    assert daily.drawdown(equity, config.capital).iloc[0] == pytest.approx(-0.1)
    assert report["oos"]["max_drawdown"] == pytest.approx(-10)
    assert report["oos"]["sharpe"] == daily.perf_metrics(equity, config.capital, ppy=8760)["sharpe"]
    benchmark = config.capital * df["Close"].iloc[92:92 + len(equity)] / 100
    assert report["oos_benchmark"]["max_drawdown"] == pytest.approx(-5)
    assert report["oos_benchmark"]["sharpe"] == daily.perf_metrics(benchmark, config.capital, ppy=8760)["sharpe"]


def test_fixed_capital_walk_forward_uses_configured_capital():
    import numpy as np
    from types import SimpleNamespace
    from strategy_tester.intraday import run, rules

    calendar = pd.date_range("2018-01-01", "2022-12-31", freq="B")
    days = np.arange(len(calendar))
    market = SimpleNamespace(days=calendar, o=np.full((len(days), engine.EOD_K + 1), 100.0))
    pnl = np.zeros(len(days))
    first_test = int(np.searchsorted(calendar, pd.Timestamp("2021-01-01")))
    pnl[first_test] = -20
    counts = np.zeros(len(days), int)
    counts[first_test:first_test + 2] = [2, 1]
    report = run.walk_forward(market, rules.Rule(capital=500), days, None,
                              {(10, 50): pnl, (20, 50): pnl}, 5, {(10, 50): counts, (20, 50): counts})
    assert report["folds"][0]["test_trades"] == 3
    assert report["folds"][0]["test_trade_days"] == 2
    assert report["equity"].iloc[0] == 400
    assert report["oos"]["total_return"] == pytest.approx(-20)
    assert report["oos"]["max_drawdown"] == pytest.approx(-20)
    assert report["drawdown"].iloc[0] == pytest.approx(-20)


def test_validation_requires_random_comparison_even_with_positive_folds():
    result = {"strategy": "intraday_rule", "mode": "intraday",
              "metrics": {"cagr": 10, "sharpe": 1.5, "max_drawdown": -4, "trades": 40}, "benchmark": {},
              "validation": {"walk_forward": {"oos": {"sharpe": 1.5, "cagr": 10}, "folds": [{}, {}]},
                             "confidence": {"probability": 99}}}
    verdict = daily.strategy_verdict(result)
    assert verdict["label"] == "Insufficient evidence"
    assert verdict["score"] is None
    assert any("random-entry" in reason for reason in verdict["cons"])


def test_comparison_detail_reuses_cross_market_trial_hurdle(monkeypatch):
    from strategy_tester import validation

    spec = {"start": "2010-01-01", "end": None}
    stats = {"T": 252, "sr": 0.1, "skew": 0.0, "kurt": 3.0}

    def row(symbol, sharpe):
        return {"symbol": symbol, "strategy": "buy_hold", "params": {}, "interval": "1d",
                "config": {"capital": 12000}, "period": {"end": "2020-12-31"},
                "data_fingerprint": symbol, "metrics": {"sharpe": sharpe, "years": 1},
                "benchmark": {}, "validation": {"sr_stats": stats}}

    rows = [row("AAA", 1.4), row("BBB", 0.7)]
    service._deflate(rows, spec, attempted=3)
    expected = validation.sharpe_confidence(stats, 3, [1.4, 0.7], 252)
    assert rows[0]["validation"]["confidence"] == expected

    def replay(symbol, strategy, params, start, end, interval, config):
        assert (symbol, start, end, interval, config.capital) == ("AAA", "2010-01-01", "2020-12-31", "1d", 12000)
        return row(symbol, 1.4)

    monkeypatch.setattr(daily, "run_backtest", replay)
    detail = service.detail({}, verified_context=rows[0]["detail_context"])
    assert detail["results"][0]["validation"]["confidence"] == expected
    assert detail["spec"]["end"] is None
    rows[0]["detail_context"]["data_fingerprint"] = "changed"
    with pytest.raises(service.ServiceError, match="different data snapshot"):
        service.detail({}, verified_context=rows[0]["detail_context"])


def test_advisor_discloses_missing_horizons_and_factor_coverage(monkeypatch):
    import numpy as np
    from strategy_tester import advisor

    index = pd.date_range("2025-03-01", periods=140, freq="B")
    series = np.linspace(100.0, 110.0, len(index))
    frame = pd.DataFrame({field: series for field in ("Open", "High", "Low", "Close")}, index=index)
    monkeypatch.setattr(advisor.data, "get_history", lambda *_: frame)
    monkeypatch.setattr(advisor.data, "asset_class", lambda *_: "index")
    monkeypatch.setattr(advisor.data, "source_of", lambda *_: "test source")
    monkeypatch.setattr(advisor.engine, "run_backtest", lambda *_args, **_kwargs: {
        "strategy_name": "Stub", "period": {"start": "2025-03-03", "end": "2025-09-12"}, "series": {"equity": []},
        "metrics": {"cagr": 3.5, "sharpe": 0.6, "max_drawdown": -2.0},
    })
    result = advisor.analyze("TEST")
    assert result["label"] == "Insufficient evidence"
    assert result["score"] is None
    assert result["stats"]["volatility_1y"] is None
    assert result["stats"]["sharpe_3y"] is None
    assert result["stats"]["max_drawdown_5y"] is None
    assert "Risk" in result["factor_coverage"]["missing"]
    assert result["strategy_fit"][0]["period"]["start"] == "2025-03-03"
    assert result["calibration"]["status"] == "unverified"

def test_daily_ledger_reconciles_cash_slippage_fees_and_open_mark():
    index = pd.date_range("2024-01-01", periods=4)
    values = [100.0, 100.0, 120.0, 110.0]
    bars = pd.DataFrame({column: values for column in ("Open", "High", "Low", "Close")}, index=index)
    cfg = daily.BacktestConfig(capital=1010, position_size=0.5, commission_bps=100, slippage_bps=100)
    result = daily.simulate(bars, pd.Series([1, 0, 1, 0], index=index), 1, cfg)
    first_units = 500 / 101
    exit_proceeds = first_units * (120 * 0.99) * 0.99
    cash_after_close = 505 + exit_proceeds
    next_units = (cash_after_close / 2 / 1.01) / (110 * 1.01)
    final = cash_after_close / 2 + next_units * 110
    assert result.equity.tolist() == pytest.approx([505 + first_units * 100, cash_after_close, final])
    assert sum(t["pnl"] for t in result.trades) + cfg.capital == pytest.approx(final)
    assert result.trades[-1]["open"]


def test_intraday_ledger_reconciles_round_trip_cost_and_fixed_capital(monkeypatch):
    from strategy_tester.intraday import run

    prices = np.full((1, engine.MINUTES), 25_000.0)
    market = SimpleNamespace(o=prices, observed=np.ones_like(prices, bool))
    ruleset = rules.Rule(symbol="NIFTY", side="long", capital=10_000)
    entries = np.zeros_like(prices)
    entries[0, 5] = 1
    monkeypatch.setattr(engine, "index_exit", lambda *args: (10, 25_100, "Signal", False))
    trades, pnl = engine.simulate(market, ruleset, np.array([0]), entries)
    cost = (25_000 + 25_100) * 0.00017
    expected_rs = (100 - cost) * 65
    assert trades[0]["net_pts"] == pytest.approx(100 - cost)
    daily_pnl = pd.Series(pnl * 65, index=pd.DatetimeIndex(["2026-11-17"]))
    assert run.pnl_metrics(daily_pnl, None, ruleset.capital)["final_equity"] == pytest.approx(10_000 + expected_rs)


def test_option_ledger_reconciles_bid_ask_and_statutory_charges(monkeypatch):
    trades, pnl, _ = _option_replay(monkeypatch, close_at=20)
    buy_value, sell_value = 100 * 65, 95 * 65
    turnover = buy_value + sell_value
    fees = 40 + 0.0015 * sell_value + 0.00003 * buy_value + 0.0003513 * turnover + 0.18 * (40 + 0.0003513 * turnover)
    assert trades[0]["charges"] == pytest.approx(fees)
    expected_rs = sell_value - buy_value - fees
    assert trades[0]["net_rs"] == pytest.approx(expected_rs)
    assert 200_000 + pnl.sum() == pytest.approx(200_000 + expected_rs)


def test_trade_concentration_excludes_open_marks_and_counts_distinct_entry_days():
    from strategy_tester import validation

    trades = [
        {"entry_time": "2025-01-02 09:30", "exit_time": "2025-01-02 09:45", "pnl": 30},
        {"entry_time": "2025-01-02 10:30", "exit_time": "2025-01-02 10:45", "pnl": 10},
        {"entry_time": "2025-02-02", "exit_time": "2025-02-03", "pnl": 10},
        {"entry_time": "2025-03-02", "exit_time": "2025-03-05", "pnl": 90, "open": True},
    ]
    assert validation.trade_evidence(trades) == {
        "completed_trades": 3, "trade_days": 2, "best_trade_share_pct": 60,
        "best_month_share_pct": 80, "best_month": "2025-01",
    }


def test_verdict_requires_independent_trade_days_in_every_fold():
    report = {"strategy": "intraday_rule", "mode": "intraday", "benchmark": {},
              "metrics": {"cagr": 20, "sharpe": 1.9, "max_drawdown": -10},
              "trade_evidence": {"completed_trades": 30, "trade_days": 15},
              "validation": {"walk_forward": {"oos": {"sharpe": 1.6, "cagr": 10},
                                              "folds": [{"test_trade_days": 3}, {"test_trade_days": 1}]},
                             "random": {"p_value": 0.01, "actual_avg_trade": 1.0},
                             "confidence": {"probability": 99}}}
    verdict = daily.strategy_verdict(report)
    assert verdict["label"] == "Insufficient evidence"
    assert any("Each walk-forward period" in reason for reason in verdict["cons"])
