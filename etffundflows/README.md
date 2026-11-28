# ETF Fund Flows Collector

This collector derives **daily ETF fund flows** for the tickers in `organized_etf_list.csv` (repo root). `etf-fund-flows.yml` runs it each weekday after the close.

## What it does
For each ETF ticker, once per trading day (after market close):
- Fetches **AUM** and **NAV** primarily from Yahoo Finance via `yfinance` (`Ticker.info`: `totalAssets`, `navPrice`)
- Optionally falls back to:
	- **Alpha Vantage** `ETF_PROFILE` (`net_assets`, AUM-only)
- Fetches **daily closes** from Yahoo Finance via `yfinance` (batched)
- Computes estimated flows using the industry-standard derived approach:

$$
\text{Flow}_t = AUM_t - (AUM_{t-1} \times R_t)
$$

Where:
- Primary return factor (recommended): $R_t = NAV_t / NAV_{t-1}$
- Secondary return factor: $R_t = Close_t / Close_{t-1}$

Outputs are written as **monthly JSON** files and copied to the `deanfi-data` repo by the workflow.

### Stale inputs
yfinance `totalAssets` can repeat one value for weeks, and `navPrice` can lag or repeat. With an unchanged AUM the formula reduces to $-AUM \times (R_t - 1)$, a market move reported as a flow, so the collector nulls flows it cannot measure and says why in the point's `warnings`:

| Warning | Condition | Nulls |
|---|---|---|
| `stale_aum` | AUM equals the prior point's, or `aum_nav_updated_at` is not newer than the prior point's | `flow_nav`, `flow_close` |
| `prior_aum_stale` | The prior point was `stale_aum` (this AUM jump spans several sessions) | `flow_nav`, `flow_close` |
| `stale_nav` | NAV equals the prior point's | `flow_nav` |
| `prior_nav_stale` | The prior point was `stale_nav` | `flow_nav` |

The point still records AUM, so it stays usable for the zero-success guard and as the next session's prior. Aggregates sum only valid flows (`tickers_with_flow_nav`, `tickers_with_flow_close`), report a null sum when none are valid, and count nulled tickers in `tickers_with_stale_aum`.

### Zero-success guard
The workflow seeds `output/` with the published month files and the script upserts the session into them in place. Before writing, the script calls `assert_enough_succeeded` (`shared/fetch_guard.py`, rule in `docs/architecture.md`): if no ticker got an AUM value for the session, it exits 1 and writes nothing, so the last good files stay. A ticker counts as succeeded when its point has AUM, the input every flow needs. Null flows do not count against it: a first run with nothing seeded, or a ticker with no prior point, records `missing_prior_day` and still succeeds.

## Configuration
See `config.yml`.

## Running locally
From repo root:

```bash
cd etffundflows
python fetch_etf_fund_flows.py --config ./config.yml --tickers SPY,VOO,XLV
```

Notes:
- By default, the collector can run with **no paid API keys** (yfinance-only), but AUM/NAV fields may be missing for some ETFs.
- Optional env vars (only used if enabled by `aum_nav.source_order` in `config.yml`):
	- `ALPHA_VANTAGE_API_KEY`
- Use `--tickers` or `--limit` for testing to keep optional fallback calls low.
