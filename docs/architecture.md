# Architecture

How collected data moves from an external API to the DeanFi website, and the guards that keep bad data out of `deanfi-data`.

## Data flow

```
deanfi-collectors (this repo)
  └─ GitHub Actions workflow (.github/workflows/*.yml)
       └─ Python collector → writes JSON in its own directory
            └─ copied into a checkout of deanfi-data (data-cache/), committed, pushed
                  └─ deanfi-data: sync-to-r2.yml (runs on every push that changes JSON)
                        └─ Cloudflare R2 bucket (https://r2.deanfi.com)
                              └─ deanfi-website dashboards fetch JSON from R2
```

- `deanfi-data` (GitHub) is the source of truth for dashboard data. R2 is a downstream mirror maintained by the deanfi-data workflow sync-to-r2.yml; nothing in this repo writes to R2.
- The R2 sync is a second failure point. If the website shows stale data but collectors succeeded, check the sync-to-r2.yml run history in `deanfi-data`.
- The website reads `https://r2.deanfi.com/data_freshness.json`, which the workflows here update (see Freshness below).
- Worst-case latency from collection to a user seeing data is roughly 20 minutes: the 15-minute intraday cadence, about a minute of R2 sync, and the website's 5-minute client cache.
- `daily-news.yml` dispatches the deanfi-data workflow combine-daily-snapshots.yml, which builds the Market Pulse input (see `docs/context.md`): after dispatched runs with `dispatch_combine` set, and after scheduled runs unless that session's input is already built. Evening timing and crons are in `docs/workflows.md` (Evening chain).

## Workflow anatomy

Every collector workflow follows the same shape:

1. Check out this repo and `deanfi-data` (into `data-cache/`, using the `DATA_REPO_TOKEN` secret).
2. Set up Python 3.11 and install `requirements.txt`.
3. Run collectors from their directories. Each writes JSON next to its script (outputs are gitignored here).
4. Copy outputs into `data-cache/<section>/` and update that section's `last_updated` in `data_freshness.json`.
5. Validate, then `git add <section paths> data_freshness.json` → `git commit` → `git pull --rebase origin main` → `git push`.

Exceptions:

- `market-data-intraday.yml` publishes through `scripts/publish_market_data.py` instead of `pull --rebase`. It fetches `origin/main`, re-applies the staged market files on a fresh worktree, re-runs the snapshot validator, and pushes. If another market batch landed during collection it keeps the remote batch and defers its own to the next run. Only non-fast-forward pushes are retried.
- `options-whales.yml` collects in one job (its own concurrency group, uploads an artifact) and publishes in a short second job that holds the `deanfi-data-repo` lock. Test runs (`test_mode`) skip the publish job; their results stay in the run artifact.
- `stock-whales.yml` has the same two jobs, plus a workflow-level `stock-whales` concurrency group so a run starts only after the previous one has published: each run reads back the session store (`stock-whales/sessions/`) the last one wrote. The collect job records the store's git tree id; the collector lists the store's session files in `stock_whale_sessions_manifest.json`; the publish job runs `scripts/publish_stock_whales.py`, which validates the outputs (every summary key and tier, every manifest file present and parsing, no empty store over a non-empty one), skips the publish (warning, job succeeds) if origin/main's store no longer has that tree id or its published summary is newer than this collection, and writes the outputs, store and freshness on a fresh worktree of origin/main, re-fetching and re-checking before each retry of a rejected push. Test runs (`test_mode`) skip the publish job; their results stay in the run artifact.
- `education-facts.yml`, `gsc-topics.yml`, `etf-fund-flows.yml`, `analyst-trends.yml` and `support-resistence.yml` are fail-closed (no `continue-on-error` on the fetch): a failed source fails the job, every publish step is skipped, and the last good file stays in place. In `analyst-trends.yml` only the sector aggregation is best-effort: if `analysttrends/aggregate_by_sector.py` fails, `recommendation_trends.json` still publishes and the published sector file stays.
- `etf-fund-flows.yml` passes the published `etf-fund-flows/etf_flows_latest.json` to the collector, which writes nothing when ETFIQ's edition is not newer (`etffundflows/README.md`). A new edition must bring all three files (latest, `daily/<as_of>.json`, history); a missing file or failed copy fails the job before freshness and the push. The workflow refreshes `last_updated` only when the copy actually changed `etf-fund-flows/` in deanfi-data, so repeat runs on the same edition leave freshness alone.
- `analyst-trends.yml` and `support-resistence.yml` run at a fixed New York time year-round: both UTC crons fire, and a `dst-gate` job (`scripts/ny_hour_gate.py`) passes only the run scheduled for the intended local hour, judged by the cron that fired so late starts still count. The other run skips the publish job and succeeds without touching deanfi-data or the lock. Manual runs always proceed. The deanfi-actions-backstop Worker dispatches both on NYSE trading days (05:00 and 22:00 ET), so their crons are backups that a `schedule-gate` job also skips once that session's run succeeded (`docs/workflows.md`, Evening chain).
- `ci.yml` only runs the test suites (push and pull request, read-only token); it never checks out or writes deanfi-data.

Failure isolation differs by workflow. Economy and similar multi-script workflows mark collector steps `continue-on-error: true` and copy with `2>/dev/null || true`, so one failed source still publishes the rest. `sp-growth.yml` likewise publishes whatever a failed fetch wrote, then fails the job, so the schedule gate does not count the run as covering the session. The market-data workflows run breadth, index and mean-reversion steps with `set -euo pipefail` (any failure aborts the publish); only implied volatility is best-effort, and its freshness entry moves only when at least one IV script wrote output in that run.

## Concurrency

Every job that pushes to `deanfi-data` uses:

```yaml
concurrency:
  group: deanfi-data-repo
  queue: max
  cancel-in-progress: false
```

This serialises pushes. `queue: max` keeps pending runs queued, up to GitHub's cap of 100 pending runs per group; without it GitHub keeps only one pending run and cancels older ones. Because a hung job blocks the whole queue, every job sets `timeout-minutes` (see `docs/workflows.md`). Jobs that do not push (the intraday `schedule-next` timer, the options- and stock-whales collect jobs, `ci.yml`) use their own groups so they never hold the lock. The options- and stock-whales collect jobs share `alpaca-api`, because both use one Alpaca account's 200 requests/minute limit, so they queue instead of running at once. The `dst-gate` and `schedule-gate` jobs and daily-news's `resolve-market-date` job take no lock.

## Intraday scheduling

GitHub cron can run hours late or be dropped, so `market-data-intraday.yml` chains itself: after each run a slim `schedule-next` job waits and dispatches the next run 15 minutes after the current one started. If that job fails, a `rescue-handoff` job dispatches the next run from a fresh runner unless a newer run already exists. If the chain stops anyway, the Cloudflare Worker `deanfi-actions-backstop` (deanfi-workers repo) checks every 15 minutes on weekdays 12:00–21:45 UTC and dispatches a `source=manual` run when no run is active and none started in the last 25 minutes; the run with the highest run ID owns the handoff, so this cannot fork the chain. Cron (`7,22,37,52 8-21 * * 1-5` UTC) is a further backup, but GitHub fires it only a few times a day. `scripts/check_market_collection.py` decides whether a run collects: only weekdays 08:00–17:00 America/New_York, and not if all four market sections were published in the last 10 minutes. Details, the disable switch and costs are in `scheduler/README.md`.

`market-data-close.yml` collects the closing session: the Worker dispatches it at ~17:05 ET on trading days. Its weekday 21:20 UTC cron (4:20pm EST / 5:20pm EDT) and 03:45 UTC cron (10:45pm EST / 11:45pm EDT on the session day) are backups that the `schedule-gate` job skips when a run created after 17:00 ET on that session already succeeded (`docs/workflows.md`, Evening chain). The second exists because Yahoo's daily bar has no close from about 20:00 to 21:30 ET, where a late-started 21:20 run often lands and the breadth guard fails it.

## Price cache

yfinance price history is cached as parquet by `shared/cache_manager.py` (`CachedDataFetcher`; rationale in its comments):

- Refresh window: under 24 hours old it re-downloads the last 5 calendar days (through today), 24–168 hours the last 10, older than that a full rebuild. The window also reaches 7 calendar days before the cache's last date. The fresh download replaces every cached row from its first date on, so the close run overwrites today's partial intraday bar with the final bar.
- Adjustment check: prices are adjusted (`auto_adjust=True`). If any ticker's fresh Open/High/Low/Close differs from the cache by more than 1e-5 relative on the overlapping dates (each frame's newest date skipped), the fetcher re-downloads the full requested range and saves that. A full download is also forced when metadata `full_download_at` is older than 168 hours or missing; if that forced download fails, a run that disallows stale data returns an empty frame, otherwise it updates incrementally and retries next run.
- Failed refresh: the fetcher returns the stale cache by default (intraday accepts best-effort freshness). `market-data-close.yml` sets `PRICE_CACHE_ALLOW_STALE=false`, so there a failed refresh returns an empty frame and the collector fails instead of publishing a stale cached bar as the close (`tests/test_close_fail_closed.py`). This does not pin the session: a close run that starts after the next session opens fetches live data and publishes what an intraday run would.
- Unreadable cache: if the incremental download succeeds but the cached parquet cannot be read, the fetcher re-downloads the full range and saves that; if that fails too, it returns an empty frame and leaves the cache files untouched. Metadata is written only after its parquet saves, from the same frame (`tests/test_cache_manager.py`).
- CI persistence: `market-data-intraday.yml` and `market-data-close.yml` persist the cache directory with `actions/cache` under one key scheme (`market-data-cache-<UTC date>-<run id>`, restoring the newest same-day cache, else the newest overall), so the close run starts from the day's intraday cache and its saved cache warms the next morning. A job that passes `--cache-dir` must restore it first (`tests/test_workflow_price_cache.py`).
- Prune: each fetch records its cache name and time in `price_cache_usage.json`, and both workflows run `scripts/prune_price_cache.py --cache-dir ./cache` after the collectors, before `actions/cache` saves at job end. `prune_unused_cache` deletes each parquet/metadata pair neither saved (metadata `last_update`) nor requested for 14 days, and any file missing its partner. It touches only top-level files, logs errors instead of raising, always exits 0 and runs with `continue-on-error` (`tests/test_price_cache_prune.py`).
- The cache is never committed to `deanfi-data`; do not add `cache/` to any `git add` line.

## Data-quality guards

A source can fail a whole run: Finnhub, Alpaca and ETFIQ calls can all error out, and Yahoo Finance also rate-limits runners (HTTP 429) and can return nonempty responses with null closes. Collectors must fail rather than overwrite good data with empty or null payloads. The layers:

- `shared/fetch_guard.py` (`assert_enough_succeeded`): a collector exits 1 without writing when zero tickers succeed, so the workflow never stages an empty file. Callers: every collector in `majorindexes/` and `meanreversion/`, which guard each snapshot and historical file before writing it (`fetch_ma_spreads.py` checks both before writing either; `us_major_etf_prices.json` is unguarded); the yfinance snapshot scripts in `impliedvol/` (`fetch_all_iv.py` records a refused fetcher as failed and still runs the others); `etffundflows/fetch_etf_fund_flows.py` (an ETFIQ edition needs at least one `ok` fund row and one barometer fund file; its stricter completeness checks are in `etffundflows/README.md`); `spgrowth/fetch_sp_growth.py`, which counts the companies each universe file would publish and, if either `sp100growth.json` or `sp500growth.json` would have none, writes neither; `stockwhales/fetch_stock_whales.py`, which fails before anything is published when every Alpaca read in a scan failed; `supportresistence/fetch_support_resistence.py`, which fetches every ticker in one paginated Alpaca bars request and refuses the run when any page fails (HTTP error, exception, undecodable body, a body without a `bars` object, or still rate-limited after three 429 retries), since a later page's failure would leave a truncated, stale series, while Alpaca's empty result (`"bars": {}`) publishes; and the per-ticker Finnhub collectors `earningscalendar/fetch_earnings_calendar.py`, `earningssurprises/fetch_earnings_surprises.py`, `analysttrends/fetch_recommendation_trends.py` and `dailynews/fetch_sector_news.py` (through `FinnhubClient.get_company_news_batch`, which lists failed symbols in `last_batch_failures`). These per-ticker Finnhub collectors count a 200 response with an empty list as a successful call and an HTTP error, exception, malformed body, (analyst trends, sector news) a call still rate-limited after three 429 retries or (surprises) an incomplete quarter record as a failure, so they refuse only a run where every call failed; a run where every call returned an empty list publishes empty data (`tests/test_earnings_calendar_guard.py`, `tests/test_analyst_trends_guard.py`, `tests/test_sector_news_guard.py`, `tests/test_support_resistence_guard.py`). A sector-news refusal fails that `daily-news.yml` run before anything is copied, so top news, `market_catalysts.json` and the combine trigger wait for a retry rather than build catalysts from an empty or stale `sector_news.json`.
- `PRICE_CACHE_ALLOW_STALE=false` (close run only): the price cache never stands in for a failed download; see [Price cache](#price-cache).
- `shared/yf_retry.py` (`with_429_retry`): retries a yfinance call after a sleep on rate-limit errors (default one retry after 30 seconds), and optionally on empty or all-null frames.
- `shared/yf_session.py` (`make_session`): a curl_cffi session impersonating Chrome, which Yahoo blocks less often; falls back to yfinance's default transport.
- Snapshot generation rejects unusable latest or prior closes, sector success counts reflect emitted observations, and daily breadth needs usable current/prior close pairs (`tests/test_daily_breadth_validity.py`).
- `scripts/validate_snapshots.py`: run in `data-cache/` before every market-data commit. It compares each snapshot with `HEAD` and refuses to replace a non-empty body with an empty one, and rejects null sector prices, empty breadth observations and malformed or non-finite JSON.
- Before copying, both market workflows require a trading date in `daily_breadth.json`; the intraday workflow also requires at least four indices in `us_major_indices.json`.

A failed run leaves the previous files in `deanfi-data`; the next successful run replaces them.

## Freshness

Workflows write `data_freshness.json` at the root of `deanfi-data` with `sections.<section>.last_updated` (UTC ISO 8601) for each section they publish. Freshness is tracked per section, not per workflow. `daily-news.yml` updates `metadata.json` instead; `education-facts.yml` and `gsc-topics.yml` publish under `education/` without a freshness entry.
