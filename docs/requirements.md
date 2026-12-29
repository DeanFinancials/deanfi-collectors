# Engineering Requirements

Toolchain and engineering rules beyond the invariants in `AGENTS.md`.

## Toolchain

- Python 3.11 (what every workflow installs). Dependencies live in `requirements.txt`, as `>=` floors; install with `pip install -r requirements.txt`.
- `pytest` for Python tests (`pytest.ini` sets `testpaths = tests` and puts the repo root on the path). `dailynews/tests/` is outside the default path; run it explicitly.
- Node 24 only for the intraday scheduler (`scheduler/next-run.mjs`), tested with `node --test`.
- No linter or formatter is configured. Follow PEP 8 and the surrounding code.

## Data sources and limits

| Source | Key | Notes |
|---|---|---|
| Yahoo Finance via yfinance | none | Unofficial; rate-limits runners with HTTP 429. Batch downloads, use `CachedDataFetcher` and the guards in `docs/architecture.md`. |
| Finnhub | `FINNHUB_API_KEY` | Free tier is 60 calls/minute. |
| FRED | `FRED_API_KEY` | Free tier is 120 calls/minute. |
| Alpaca Market Data | `ALPACA_API_KEY`, `ALPACA_API_SECRET` | Use `https://data.alpaca.markets` for market data. The one trading-API call is `optionswhales/`'s contract list (`/v2/options/contracts`, host `collection.contracts_base_url`, paper-api by default). Collectors cap requests below the 200/minute free limit. |
| SEC EDGAR | none | Requires a descriptive User-Agent (`spgrowth/config.yml`). |
| ETFIQ (etfiq.com) | none | No published rate limit; responses cache for 600s. Keep to about 1 request/second and a few dozen requests per new edition (`etffundflows/config.yml`). Republish only ETFIQ-computed fields, with attribution (`etffundflows/README.md`). |
| State Street (ssga.com) | none | Fund NAV history workbooks, used with State Street's permission and only when ETFIQ is late on its funds. About 176 requests, at most 2 per second (`etffundflows/config.yml`). Never publish the NAV, shares or net assets. |

## Collector rules

- Put shared logic in `shared/` (S&P 500 universe, sectors, caching, FRED). Do not copy a universe or sector map into a collector.
- yfinance price history goes through `shared/cache_manager.py`. Snapshot scripts call `assert_enough_succeeded` from `shared/fetch_guard.py` before writing.
- Exit non-zero rather than write an empty or partial payload that would replace good data. Fail-closed contract outputs (`educationfacts/`, `gsctopics/`) write nothing on any source failure.
- Read settings from the collector's `config.yml` and secrets from environment variables only; never hardcode keys or write them to output.
- Keep keys out of logs. Send a key in a header when the provider takes one (Finnhub: `X-Finnhub-Token`). When it only takes a query parameter (FRED, Alpha Vantage), never print a request URL, params or a raw exception message: a requests exception's message includes the URL. Pass such text through `redact_secrets` from `shared/redact.py`, or print only the exception type and HTTP status.
- Write output with UTC ISO 8601 timestamps. Dataset outputs follow the existing shape: a `_README` block (title, description, metric explanations), `metadata` (generation time, source, counts) and the data body. Do not rename or reshape a published field without updating the website consumer in the same change.
- Add a test under `tests/` for new parsing, guard or publication logic. Network calls in tests must be mocked.

## Adding a collector

1. Create `<name>/` with `config.yml` and `fetch_<name>.py`, reusing `shared/` modules.
2. Add a workflow per `docs/workflows.md` (structure, concurrency, timeout, pinned actions, secrets).
3. Add the row to `docs/collectors.md` and, if the dataset needs explaining, a short `<name>/README.md`.
4. Run it locally, then with `workflow_dispatch`, and check the commit in `deanfi-data` and the R2 sync.
