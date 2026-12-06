# Strategy Tester (`strategy_tester/`)

Natural-language backtester served at `/labs/backtest` (and `/labs/strategy-tester/`). Added to PA by another user
and committed here as uploaded on 2026-11-21, so later changes can be rolled back.

## How it is wired on PA

It does not modify any Labs file. The labs web app's WSGI file
(`/var/www/labs-mvkumar01_pythonanywhere_com_wsgi.py`, not in git: it holds secrets) installs it after the app import:

```python
try:
    from strategy_tester.flask_app import install as _st_install
    _st_install(application)
except Exception:
    import logging as _st_logging
    _st_logging.exception("Strategy Tester failed to load; original /labs/backtest kept")
```

`install()` registers the `/labs/strategy-tester/` blueprint (page, `api/status`, `api/strategies`, `api/query`,
`api/backtest`) and points the `labs.backtest_page` endpoint at the tester page. If the import fails the original
`labs/engine/backtest.py` page stays.

## Settings (environment)

- `ANTHROPIC_API_KEY` / `USE_CLAUDE=0` - optional Claude prompt parsing + commentary (off on PA: no key).
- `ST_DATA_PROVIDER=direct|yfinance`, `ST_CACHE_DIR` (default `strategy_tester/data_cache/`, gitignored).
- `ST_PARALLEL=1`, `ST_MAX_JOBS` - threads are off on PA web workers.
- `ST_NSE_BARS` (Market Lab's `data/bars/1d`), `ST_NSE_CA`, `ST_NSE_DIR` (labs `data/strategy_tester/nse`),
  `ST_DAILY_DIR` (Kite index day candles), `ST_KITE_DAILY=0` to never call Kite for them.

## Deploy caution

PA's labs checkout is deployed by uploading committed files. A `git stash --include-untracked` on PA would remove
any untracked copy of this package - deploy it as committed files like everything else.

## Verdict rules (2026-12-06)

- Daily/hourly strategies are judged against holding the same instrument. "Passed walk-forward" needs the unseen periods
  to make money with a Sharpe above 0.3 and not trail holding on both return and Sharpe over the same periods.
- A shallower drawdown counts as a strength only when return per point of drawdown (Calmar) is at least about holding's
  (within 10%); otherwise it is reported as coming from time out of the market.
- If holding beat the strategy on return, Sharpe and Calmar, the label is capped at Weak. "Promising" also needs a
  Sharpe no worse than holding's.
- Intraday and option rules are judged against cash: the "open to close daily" line pays costs every session and is
  shown only for reference.
- Timing that beats random entries is a strength only when the trades made money after costs.
- Positive months are counted over months with a position; months in cash are neither wins nor losses.
- Yahoo bars with no volume and a single price on a normally traded share are dropped (stale fills, e.g. RELIANCE.NS
  2025-03-18). Checked against NSE bhavcopy 2018-2026: otherwise the same prices, plus dividends in Yahoo's.
- The "Should I invest?" price score was checked on NSE's point-in-time top 500 (month-ends 2021-2025): Unfavorable
  trailed the equal-weight market by ~9% over 12 months, Favorable beat it by ~2% (no costs); the page says so.

## Data sources (2026-12-06)

`data.get_history` asks `india.py` first and falls back to Yahoo when it cannot serve a ticker. Each result carries
`data_source` ("Prices: ..., last bar ...") and the page shows it.

| What | Source |
|---|---|
| Indian shares `.NS`, daily/weekly/monthly | NSE bhavcopy. Recent years: Market Lab's `~/market-lab/data/bars/1d/<SYM>.pkl` (from 2020 on PA; adjusted for splits, bonuses, consolidations, rights, demergers; appended after each close by the Market Lab site). 2008 - Jan 2020: `data/strategy_tester/nse/early_bars.zip`, same NSE files and adjustment code, joined at the last common session. |
| Dividends | NSE corporate actions (`dividends.csv`, ratio = dividend / raw close before the ex-date; newer months from Market Lab's `data/bhav/ca`). Back-adjusted like Yahoo's adjusted close, so a holding earns them. |
| Fixes on Market Lab's 2018+ file | `schemes.csv`: demergers NSE lists only as "Scheme Of Arrangement" (applied when the ex-date open is 5-70% below the previous close). `ml_fixes.csv`: bonuses of preference shares (NCRPS) Market Lab read as share bonuses (TVS Motor Aug 2025 = fake 5x jump), undone only while the jump is still in the file. |
| Indices `^NSEI ^NSEBANK ^BSESN ^CNXIT ^CNXFIN` daily | Kite day candles, cached in `data/strategy_tester/daily/` from 2005 (topped up every 6 h; after a failed top-up the stored file is used for 30 min). Checked on PA: identical to NSE's index files on all 1,712 common days (2020-26). Hourly NIFTY/BANKNIFTY/SENSEX: the Kite minute store grouped 09:15, 10:15 ... 15:15. |
| Everything else (US shares, commodities, forex, crypto, BSE listings, ETFs, hourly shares) | Yahoo Finance. |
| "Should I invest?" valuation/quality figures | Yahoo Finance. |

Market Lab pickles are written with numpy 2; the labs interpreter (numpy 1.21) reads them by mapping `numpy._core`
to `numpy.core` while unpickling (`india._read_ml_pickle`).

Checks (2026-12-06): 28 large shares vs Yahoo 2008-2026 - same price CAGR (SBIN, RELIANCE, ITC differ only by rights /
demerger treatment, which Yahoo does not adjust), total return within 0.2 pp a year. 80 random shares with pre-2018
splits/bonuses: the remaining differences are rights issues and demergers Yahoo leaves unadjusted. Scan of all 2,702
served shares for days with open and close both beyond -50%/+100%: 46, all small shares relisting after suspensions or
capital reductions (NSE lists no share action for them).

Rebuild the early files with `strategy_tester/tools/build_nse_store.py` (needs Market Lab's raw NSE data locally).
