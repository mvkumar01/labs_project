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
