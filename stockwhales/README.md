# Stock Whale Collector

Detects large stock trades ("whale trades") for S&P 500 constituents using the Alpaca Markets Stock Trades API. Focuses on identifying institutional activity, particularly dark pool (off-exchange) trades.

## Overview

This collector scans S&P 500 stocks for large trades that indicate institutional positioning. It uses dynamic thresholds to capture significant activity while filtering out noise, and infers trade direction using the Lee-Ready algorithm.

### Key Features

- **Dark Pool Detection**: Identifies trades executed on Exchange D (FINRA ADF / off-exchange)
- **Direction Inference**: Uses Lee-Ready algorithm to determine if trades are buys or sells
- **Dynamic Thresholds**: Automatically adjusts thresholds to capture 5-10 whale trades per ticker
- **High-Confidence Filtering**: Separates trades with ≥80% direction confidence
- **Sector Analysis**: Aggregates sentiment by GICS sector
- **Split Output**: Summary JSON (aggregates) + Trades JSON (per-ticker details)

## Environment Variables

```bash
# Alpaca API credentials (either format works)
export ALPACA_API_KEY="your-api-key"
export ALPACA_API_SECRET="your-api-secret"
# OR
export APCA-API-KEY-ID="your-api-key"
export APCA-API-SECRET-KEY="your-api-secret"
```

## Usage

```bash
# Full S&P 500 scan
python fetch_stock_whales.py

# Test mode (5 tickers)
python fetch_stock_whales.py --test

# Custom tickers
python fetch_stock_whales.py --tickers AAPL,MSFT,NVDA,TSLA

# Custom output directory
python fetch_stock_whales.py --output-dir /path/to/output

# Quiet mode (no progress output)
python fetch_stock_whales.py --quiet
```

## Configuration

See `config.yml` for all configurable parameters:

### Thresholds

A trade qualifies as a "whale" when it is an ordinary trade and its **value** is at least the tier threshold. The tier `shares` fields in `config.yml` are not used for selection: a share count alone let sub-$1M trades of cheap stocks qualify.

Excluded prints (`session_store.EXCLUDED_CONDITIONS`): opening, reopening and closing auction prints and official open/close reports (`O Q 5 6 M 9`; the official reports repeat the auction print and an auction has no aggressor), average-price (`W B`), derivatively priced (`4`), contingent and qualified contingent (`7 V`), prior reference price (`P`), cash/next-day/seller settlement (`C N R`), price variation (`H`) and cross (`X`) trades. Trades Alpaca flags `u: canceled` or `u: incorrect` are dropped, and removed from the store if a copy was stored; a `u: corrected` trade replaces a stored copy with the same exchange and id. Alpaca sets the flag on the original row, and rows behind the cursor are not re-read, so a cancellation flagged after the trade was read is not seen. Duplicate reports of one trade are dropped by exchange and trade id.

| Tier | Value |
|------|-------|
| 1 (min) | $1,000,000 |
| 2 | $2,500,000 |
| 3 | $5,000,000 |
| 4 | $10,000,000 |
| 5 | $25,000,000 |
| ... | Higher tiers |

### Tier Labels

| Tier | Value Range | Label |
|------|-------------|-------|
| Notable | $1M - $2.5M | 📊 Notable |
| Large | $2.5M - $5M | 🐋 Large |
| Whale | $5M - $10M | 🐋🐋 Whale |
| Mega Whale | $10M+ | 🐋🐋🐋 Mega Whale |

### Sessions and the session store

The view covers the last **5 NYSE sessions**, each the 4:00am-8:00pm ET extended-hours day.

Alpaca's Basic plan allows 200 requests/minute and SIP data only once it is 15 minutes old, and the trades endpoint has no size filter, so one run cannot read a whole session for 500 tickers. The workflow runs hourly in market hours plus once after 8pm ET. Each run:

1. Reads every ticker forward from its cursor to 16 minutes ago, newest session first, paging through every trade, until `scan_budget_minutes`. Nothing is sent after the budget, including after a rate-limit wait; a ticker cut by it (including one not reached) resumes from the last trade read. A failed page also leaves the cursor at the last trade read. A ticker's session is complete only when its last page up to the window end was read (Alpaca's `end` is inclusive), so a failure right after a trade at the window end is read again. A symbol Alpaca rejects on its first page with `invalid symbol` counts as read. Up to 3 such symbols (fewer when that is over 5% of the tickers, but always 1) are tolerated; more fail the run without marking any of them read. A 429 is retried at most 4 times (5, 10, 20, 40s), never past the budget. If no read succeeds, the run exits non-zero and nothing is published; partial progress publishes.
2. Keeps each session's 25 largest qualifying trades per ticker (`keep_per_ticker`; at most 20 are shown, so a canceled trade leaves the next one in place) in `sessions/YYYY-MM-DD.json` (published to deanfi-data `stock-whales/sessions/`; `keep_sessions` files are kept).
3. Selects whale trades from every **complete** session plus the newest session while it is still being read. A partly read older session stays out, so a slow backfill never understates a day.
4. Labels selected trades that no quote can classify (see Trades left UNKNOWN), then classifies the rest that have no direction yet from quotes, largest first, until `run_budget_minutes`. Quote directions are stored, so each trade is looked up once.

`metadata.lookback_start`/`lookback_end` are the first and last session dates in the view and `trading_days` is their count, so after a gap the label shows fewer sessions rather than claiming five. `metadata.sessions` lists each session's status, and `direction_pending` counts selected trades still unclassified (direction `UNKNOWN` with no `direction_basis`; they count as NEUTRAL until resolved).

## Output Files

### `stock_whale_summary.json`

High-level aggregates and sentiment analysis:

```json
{
  "_README": { /* Documentation */ },
  "metadata": {
    "collection_timestamp": "2025-12-17T12:00:00",
    "trading_days": 5,
    "tickers_scanned": 503,
    "total_whale_trades": 450
  },
  "overall_sentiment": {
    "direction": "BULLISH",
    "high_confidence_direction": "BULLISH",
    "buy_value": 5000000000,
    "sell_value": 3000000000,
    "net_value": 2000000000
  },
  "dark_pool_sentiment": {
    "direction": "BULLISH",
    "trade_count": 200,
    "total_value": 4000000000,
    "pct_of_whale_volume": 50.0
  },
  "top_bullish_trades": { /* Top 10 tickers by BUY activity */ },
  "top_bearish_trades": { /* Top 10 tickers by SELL activity */ },
  "sector_sentiment": { /* By GICS sector */ },
  "exchange_breakdown": { /* By exchange code */ }
}
```

### `stock_whale_trades.json`

Per-ticker whale trades with details:

```json
{
  "_README": { /* Documentation */ },
  "metadata": { /* Same as summary */ },
  "by_ticker": {
    "AAPL": {
      "sentiment": "BULLISH",
      "high_confidence_sentiment": "BULLISH",
      "buy_value": 50000000,
      "sell_value": 20000000,
      "dark_pool_count": 5,
      "dark_pool_value": 40000000,
      "trades": [
        {
          "timestamp": "2025-12-17T14:30:00Z",
          "price": 175.50,
          "shares": 50000,
          "value": 8775000,
          "exchange": "D",
          "is_dark_pool": true,
          "direction": "BUY",
          "direction_confidence": 95,
          "direction_basis": "quote",
          "tier": "Whale"
        }
      ]
    }
  }
}
```

## Dark Pool Analysis

### What is a Dark Pool?

Dark pools are private exchanges where institutional investors execute large block trades without revealing their orders to the public market. This minimizes market impact and allows large positions to be built or unwound discreetly.

### Exchange Code D

In Alpaca's data feed, Exchange code `D` indicates **FINRA ADF** (Alternative Display Facility), which is where dark pool / off-exchange trades are reported. These trades are typically:

- **Institutional**: Large players like hedge funds, pension funds, mutual funds
- **Block trades**: Larger than typical retail orders
- **Meaningful**: Indicate significant positioning by sophisticated investors

### Interpreting Dark Pool Sentiment

- **High dark pool buy volume**: Institutional accumulation (bullish)
- **High dark pool sell volume**: Institutional distribution (bearish)
- **Dark pool % of whale volume**: How much institutional activity vs. retail/lit exchange

## Direction Inference (Lee-Ready Algorithm)

Trade direction is inferred by comparing the trade price to the last SIP quote at most `direction.quote_lookback_seconds` (10s) before the trade:

| Position | Confidence | Interpretation |
|----------|------------|----------------|
| At/above ASK | 95% | Aggressive BUY (buyer lifted offer) |
| At/below BID | 95% | Aggressive SELL (seller hit bid) |
| Near ASK (70-99%) | 50-95% | Likely BUY |
| Near BID (1-30%) | 50-95% | Likely SELL |
| Midpoint (30-70%) | 50% | Direction unclear |

### Trades left UNKNOWN

Some trades have no valid quote to compare against. They get direction `UNKNOWN` (confidence 0, counted as neutral) and a `direction_basis` saying why; `metadata.direction_unknown` counts them by basis. Labelled trades have basis `quote`.

| `direction_basis` | Trade | Why no quote applies |
|---|---|---|
| `closing_price` | Extended-hours print (`T` or `U`) after the session's regular close (NYSE calendar, so 1pm ET on early-close days) at exactly the closing auction price | Trades done at the close and reported after it, mostly dark (`D`). The auction set the price, so the post-close quote says nothing about the aggressor. The closing price is the largest closing print (`6`) read for that ticker and session (`closes` in the session file keeps them all, so a canceled or corrected auction print falls back to the next). |
| `late_report` | Reported out of sequence or late (`Z`, `U`, `L`) | Alpaca gives only the report time. The trade executed earlier, so the quote at the report time is not the one it traded against. |
| `no_quote` | No quote in the 10s before the trade, or the quote request failed in `max_quote_errors` (3) runs | Thin extended-hours quoting. A wider lookback would label trades against stale quotes. |

`closing_price` and `late_report` trades cost no quote request. Both labels are re-checked every run, so a stored label follows the session's closing price if it first appears or changes in a later run. An after-close `T`/`U` print read before its session's closing print stays pending (no quote spent) until the closing print is read or the ticker's session is read to its end.

### High Confidence Threshold

Trades with ≥80% confidence are considered "high confidence" and are aggregated separately in the sentiment calculations.

## Architecture

```
S&P 500 Tickers (via shared/spx_universe.py)
       │
       ▼
fetch_stock_whales.py
       │
       ├─► Alpaca /v2/stocks/{symbol}/trades (every page since the cursor, SIP feed)
       │        └─► sessions/YYYY-MM-DD.json (cursor + 25 largest qualifying trades per ticker)
       │
       ▼
Dynamic Threshold Selection across the sessions in view
(step up until ≤10 trades per ticker)
       │
       ▼
Direction Inference: /v2/stocks/{symbol}/quotes, last quote ≤10s before each selected trade
(late reports and post-close prints at the closing auction price stay UNKNOWN, no request)
       │
       ▼
   [Split Output]
       │
       ├─► stock_whale_summary.json (aggregates, sentiment, sectors)
       │
       └─► stock_whale_trades.json (individual trades by ticker)
```

## Related Collectors

- **optionswhales**: Large options trades (OTM) with sweep detection
- **majorindexes**: Market indices and breadth metrics
- **analysttrends**: Analyst recommendations and revisions

## Troubleshooting

### No trades found

- Check API credentials are valid
- Verify market was open during lookback period
- Try with `--test` flag for limited ticker set

### Rate limiting

- Collector respects 180 requests/minute across `workers` threads (`rate_limiting` in config)
- Retries a 429 at most 4 times with backoff, never past the run budget
- If sessions stay incomplete (`metadata.sessions`, `tickers_cut_by_budget` in the run summary), the hourly runs are not keeping up: raise `scan_budget_minutes` within the workflow timeout

### Missing tickers

- Some tickers may not have trade data available
- BRK.A is skipped (extremely high price, no liquid options)
- Tickers with share class notation (BRK-B → BRK.B) are converted automatically
