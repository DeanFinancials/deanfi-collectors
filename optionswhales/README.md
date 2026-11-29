# Options Whale Collector

Detects large OTM (Out of the Money) options trades ("whale trades") for S&P 500 constituents using the Alpaca Markets Options API.

## Overview

This collector scans the entire S&P 500 for significant options activity, identifying institutional-sized trades that may indicate smart money positioning. The data is useful for:

- **Sentiment analysis**: Understand whether big money is bullish or bearish on specific stocks/sectors
- **Trade ideas**: Follow large institutional bets
- **Market intelligence**: Identify unusual options activity before price moves

`options-whales.yml` runs this once each trading day after the close: the deanfi-actions-backstop Worker dispatches it at 17:10 ET, and its 21:15 UTC weekday cron is the fallback (see `docs/workflows.md`, Evening chain).

## Features

- **5-session lookback**: The last 5 completed NYSE sessions (`shared/market_sessions.py`); a session counts once it has closed, early closes included. Trades are fetched from the first session's open to the last session's close, and `lookback_start`/`lookback_end` are those session dates
- **Full contract coverage**: Contracts come from Alpaca's contracts endpoint (`/v2/options/contracts`, active and inactive, so contracts that expired or were deactivated inside the lookback count). Type, strike, expiration and multiplier come from that endpoint, so premium uses each contract's own multiplier. Some listed contracts have symbols Alpaca's trades endpoint does not support (non-standard roots with a leading digit, such as `1NVDA`; HTTP 400, roots must be 1-5 letters). They are skipped, and `metadata.unqueryable_contracts` counts them per ticker, so their trades are a known gap; premium = price × multiplier × contracts; chain snapshots and trades are paged until `next_page_token` is null
- **Dynamic thresholds**: Automatically adjusts premium thresholds per ticker to capture 5-10 top trades
- **Sweep detection**: Identifies rapid multi-leg orders that indicate aggressive positioning
- **Sector aggregation**: Breaks down sentiment by GICS sector
- **Rate limiting**: Respects Alpaca API limits (200 req/min)

## Output Files

### `options_whale_summary.json`
Aggregate summary data including:
- Overall market sentiment (bullish/bearish/neutral)
- `daily_premium`: one row per lookback session, oldest first, shaped `{"date": "YYYY-MM-DD", "call_premium": float, "put_premium": float, "trade_count": int}`. It splits the same whale trades as `overall_sentiment` by the trade's New York date, so the rows sum to `call_premium_total` and `put_premium_total` (up to float rounding), except that a trade without a timezone-aware timestamp is left out. A session with no whale trades shows zeros.
- Sector-by-sector breakdown with detailed metrics
- DTE (days to expiration) distribution
- Sweeps summary
- Tier breakdown (notable → headline whale)
- Big whale sentiment: trades with premium >= $250K

### `options_whale_trades.json`
Per-ticker whale trades with:
- Full trade details (contract, strike, expiration, premium, etc.)
- Sweep identification flags
- Ticker-level sentiment summaries

## Configuration

All settings are in `config.yml`:

| Setting | Default | Description |
|---------|---------|-------------|
| `lookback_trading_days` | 5 | Number of completed NYSE sessions to look back |
| `contracts_base_url` | paper-api | Trading API host for the contract list |
| `max_workers` | 6 | Tickers scanned in parallel |
| `minimum_threshold` | $100,000 | Minimum premium to qualify as whale trade |
| `target_max` | 10 | Target max trades per ticker before stepping up threshold |
| `hard_max` | 20 | Absolute max trades to keep per ticker |
| `max_requests_per_minute` | 180 | API rate limit (buffer below 200) |

### Dynamic Threshold Tiers

The collector steps through these thresholds until a ticker has ≤10 qualifying trades:

```
$100K → $250K → $500K → $1M → $2M → $5M → $10M → $25M → $50M → $100M → $250M → $500M → $1B
```

Every ticker uses these thresholds unadjusted: the ticker-size multipliers in `config.yml` are off because `ticker_size.classifications` is commented out.

## Environment Variables

The following environment variables must be set:

| Variable | Description |
|----------|-------------|
| `ALPACA_API_KEY` | Alpaca API Key ID |
| `ALPACA_API_SECRET` | Alpaca API Secret Key |

## Usage

### Full S&P 500 Scan
```bash
python fetch_options_whales.py
```

### Test Mode (5 tickers)
```bash
python fetch_options_whales.py --test
```

### Custom Tickers
```bash
python fetch_options_whales.py --tickers AAPL,MSFT,NVDA,TSLA
```

### Custom Output Directory
```bash
python fetch_options_whales.py --output-dir /path/to/output
```

## Trade Classification

### Tier Labels

| Tier | Premium Range | Emoji | Description |
|------|---------------|-------|-------------|
| Notable | $100K - $250K | 📊 | Worth watching |
| Unusual | $250K - $500K | 👀 | Notable activity |
| Whale | $500K - $1M | 💰 | Significant trade |
| Strong Whale | $1M - $2M | 🐋 | Large conviction bet |
| Headline Whale | $2M+ | 🔥 | Major institutional activity |

A trade's tier is the highest of the first five threshold tiers its premium reaches (`classify_trade_tier` in `utils.py`). `interpretation.tier_descriptions` in `config.yml` carries the same ranges into the published `_README`.

### Moneyness

- **OTM (Out of the Money)**: more than `atm_threshold_pct` (1%) out of the money - the primary focus
- **ATM (At the Money)**: within ±1% of the stock price - not published
- **ITM (In the Money)**: Excluded (often hedges/stock replacement)

### Sentiment

Each trade is BULLISH (call) or BEARISH (put). Aggregate sentiment (overall, big whale, sector, per-ticker and sweeps) uses one rule on `call_put_ratio` = call premium / put premium (`sentiment_direction` in `utils.py`):

- **BULLISH 🟢**: ratio > 1.25
- **BEARISH 🔴**: ratio < 0.8
- **NEUTRAL**: ratio from 0.8 to 1.25 inclusive

Premiums are compared in integer cents against the exact fractions 5/4 and 4/5, so a ratio of exactly 1.25 or 0.8 is NEUTRAL. With no put premium the ratio is null: any call premium is BULLISH, and no premium at all (an empty aggregate) is NEUTRAL. Sweep summaries count only BULLISH and BEARISH sweeps; a NEUTRAL sweep counts in `total_count` alone.

## Sweep Detection

Sweeps are detected when 3+ trades occur within 60 seconds on the same underlying. This often indicates an institution aggressively filling a large order across multiple exchanges/strikes.

Sweep trades are:
1. Listed in the `sweeps` section of the trades JSON
2. Flagged with `is_sweep: true` and `sweep_id` on individual trades

## API Rate Limiting

Alpaca's free tier allows 200 requests/minute. The collector:
- Limits to 180 req/min (with buffer)
- Adds 0.35s delay between requests
- Scans `max_workers` (6) tickers in parallel through one shared, thread-safe rate limiter: trade pages are large, so a single worker waits on latency well below the cap
- Retries transient failures (429, 5xx, timeouts, connection errors) up to 3 times with doubling waits (5s, 10s, 20s)
- Uses each endpoint's maximum page size (snapshots 1000, trades 10000, contracts 10000) and batches trades requests (100 symbols max)
- Skips a contract only when its activity signals (snapshot latest trade, contract `close_price_date`) exist and all predate the window; a contract with neither is queried
- Drops trades below the lowest threshold tier and non-OTM trades inside each worker

Stock prices come from one call per 100 tickers. Per ticker it makes 2+ contracts calls (active and inactive), 1+ snapshot pages and one or more trades pages per 100 contracts. `metadata.api_requests` records the run's total.

### Incomplete scans
A ticker is incomplete when any of its requests still fails after retries, or the API repeats a page cursor; its partial data is never used. Trades are deduplicated per contract by all their fields (Alpaca option trades carry no id). The collector exits 1 and writes nothing, so the last good snapshot stays published, when more than `max_incomplete_pct` (1%) of tickers are incomplete or the `deadline_minutes` (75) deadline passes. Otherwise the incomplete tickers are left out and listed in `metadata.incomplete_tickers`. A complete scan with no qualifying trades still publishes.

## Troubleshooting

### "Missing API keys" error
Ensure environment variables are set:
```bash
export ALPACA_API_KEY="your-key-id"
export ALPACA_API_SECRET="your-secret-key"
```

### Rate limit errors
The collector handles these automatically with retry logic. If persistent, check that only one instance is running.

### No trades found
- Check if market was open during lookback period
- Verify API keys have options data access
- Try with `--test` flag to verify connectivity
