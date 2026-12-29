# ETF Fund Flows Collector

`fetch_etf_fund_flows.py` republishes US ETF fund flows computed by [ETFIQ](https://etfiq.com/flows/). `etf-fund-flows.yml` runs it nightly (schedule in `docs/workflows.md`) and publishes to `etf-fund-flows/` in deanfi-data.

## Source and licence

ETFIQ computes each fund's daily flow from the issuer's own shares outstanding and NAV, and publishes roll-ups, streaks and unusual-flow ranks as JSON under `https://etfiq.com/data/flows/`. The [licence](https://etfiq.com/license/) allows any number ETFIQ computes to be republished, commercially too, with attribution and a link: flows, round trips, flow as % of opening assets, roll-ups, streaks, unusual ranks, labels and its one-line `lead`.

Issuer-published data is **not** covered: NAV, shares outstanding and stated net assets, including ETFIQ's per-fund `startNetAssetsUsd`/`startAssets` and group net-asset sums. The collector copies none of these, derives none (it never back-solves assets from flow ÷ %), and refuses to write a payload with a key naming them (`assert_no_forbidden_keys`). Every output file carries `source` (publisher, url, license_url, cite_as, as_of) and `cite` (ETFIQ's cite blocks plus which fields are ETFIQ's and which are derived here).

## What a run does

1. Fetch `daily/latest.json`. If its `asOf` is not newer than the published `etf_flows_latest.json` (`--published`), stop: nothing is written, so the workflow commits nothing and freshness is not bumped. A no-change run makes this one request.
2. Fetch `aggregates.json`, `index.json` (coverage) and `series.json`. If any has a different `asOf` from the edition (ETFIQ mid-rebuild), stop without writing so a later run picks up a consistent set; once the published edition is more than 2 NYSE sessions behind (or none is published), the mismatch fails the run instead (`::error::`, exit 1), so a lasting mismatch cannot go stale silently.
3. Check the files are complete (below), then fetch `funds/{ticker}.json` for each daily-covered barometer and crypto fund (about 39 requests, only on a run with a new edition). These are the only source of a named fund's 1W and 1M flows, current streak and unusual ranks.
4. Write `etf_flows_history.json`, `daily/<asOf>.json` and `etf_flows_latest.json`.

Requests go out at most about one per second, with a 30-second timeout and the generic User-Agent in `config.yml`.

The run exits 1 before writing anything when:

- a core file fails to fetch or parse, or any ETFIQ file's `schemaVersion` differs from the one pinned in `EXPECTED_SCHEMA` (daily 2, aggregates 4, index 4, series 4, per-fund 4);
- a part the outputs are built from is missing or thin: `total.flowUsd`, `windows` and `net` (flow and round trips) for each of 1D/1W/1M, non-empty `groups.category`/`desk`/`segment` with a `roundTrips` beside every flow, non-empty top inflows and outflows for 1D and 1W, non-empty `index.funds` and `coverage.daily`, a non-number in `series.json`'s running total, or weekly/monthly arrays that are missing or not aligned with their dates;
- fewer than 50% of the funds `index.json` marks daily-covered appear as distinct `ok` rows with a finite numeric flow, or fewer than 80% of the wanted per-fund files are usable: a file counts only when its ticker and `asOf` match the request and its `windows`, `daily`, `streak` and `unusual` are well formed (nulls allowed) (`shared/fetch_guard.py` also stops a run with none);
- ETFIQ's `latest.asOf` is more than 3 NYSE sessions behind the last completed session (`MAX_SOURCE_LAG_SESSIONS`; a grace for ETFIQ's own lag). This fires with `::error::` even when there is nothing new to write, so a frozen source cannot hide behind the no-change skip;
- an output lacks an etfiq.com `source.url`, a `source.license_url` or a `source.as_of` equal to the edition, or holds NaN or infinity (the JSON writer refuses non-finite numbers; both files are serialized before either is written).

When ETFIQ's files are out of step with each other, the run writes nothing and exits 0 with a `::warning::` while the published edition is at most 2 NYSE sessions behind the new one (`MAX_STALE_SESSIONS`), and exits 1 after that. This covers `aggregates.json`, `index.json` or `series.json` carrying a different `asOf` than `daily/latest.json`, and per-fund files that fall under 80% only because some still carry an older `asOf` (an issuer's shares data arriving late).

A configured segment or barometer ticker the source no longer has is listed in `meta.warnings` (and logged as a workflow warning); a fund whose file failed has null windows and a null history entry.

## Dates and coverage

- **Flow date and order date.** ETFIQ dates a flow by the share-count date D (`meta.as_of`); that count holds the orders of the NYSE session before D (`meta.order_date`, from `pandas_market_calendars`). For example, flows dated Fri 2026-11-27 are orders of Wed 2026-11-25 (Thanksgiving is closed). ETFIQ's publish hour is undocumented and editions can lag or be skipped.
- **Covered funds only.** Daily data covers about 57% of US ETF assets. Vanguard, Fidelity, Schwab, Global X, WisdomTree, Dimensional, Franklin, Capital Group, ARK, Grayscale and 21Shares report monthly or not at all, so VOO, VTI, BND and FBTC never appear. `coverage.statement` is generated from ETFIQ's coverage file each run. Spot crypto covers IBIT, ETHA and BITB (plus smaller funds in the crypto desk) but not FBTC, GBTC or ARKB, so the bitcoin-complex total others publish cannot be rebuilt.
- **Windows.** `1D` is the `as_of` session, `1W` the last five trading days (ETFIQ's 1W) and `1M` the trading days since the same date a month earlier (ETFIQ's 1M), both ending on `as_of` ([methodology](https://etfiq.com/methodology/flows)). Every window block states `from`, `to` and `sessions`. ETFIQ's 3M/YTD/1Y windows cover only about 42% of assets and are not published.

## Value rules

- `null` means ETFIQ published no value. Nothing missing is turned into 0.
- Only `status: "ok"` rows carry a one-day flow. `spans-sessions` (the count covers several sessions) and `held` (held for review) rows keep their status and `why`, with null flows. A daily-covered fund with no row in the edition has `status: "not_in_edition"`.
- Region buckets sum ETFIQ segment flows. `us` holds the U.S. size/style grid plus ETFIQ's sector segments, which are mostly U.S. funds but include a few global sector funds (e.g. IXN). Segments that mix developed and emerging markets or span the globe stay in `regions.unbucketed`.
- `flow_pct` is ETFIQ's flow over assets at the window's start, only where ETFIQ publishes it.
- `round_trip_usd` is money ETFIQ flags as a creation reversed within days (index rebalances). In every total (headline, categories, desks, rotation panels, region buckets, history daily/weekly/monthly) `flow_usd` and `flow_pct` leave it out, so `flow_usd + round_trip_usd` is the flow with round trips; a single fund's `flow_usd` (movers, barometer, crypto funds) includes it. ETFIQ changed its totals to this on 2026-12-24 (daily `schemaVersion` 2, the other files 4) and restated its history, so `etf_flows_history.json` is on one basis throughout, but `daily/` editions up to 2026-12-23 (`meta.schema_version` 2) still include round trips in their totals. Top movers keep ETFIQ's order (flow net of round trips), show each fund's `round_trip_usd`, and leave out a fund only when its round trip is at least half its flow (`top_movers.round_trip_exclude_share`).

## Output: `etf_flows_latest.json` (and `daily/YYYY-MM-DD.json`, an identical copy per edition)

```jsonc
{
  "_README": {...},
  "source": {"publisher": "ETFIQ", "url", "methodology_url", "license_url", "license_text", "cite_as", "as_of"},
  "cite": {"daily_edition": {cite_as, license_text, fields_note, class}, "aggregates": {...}, "coverage": {...},
           "etfiq_fields": "...", "derived_fields": "..."},
  "meta": {"as_of": "2026-11-25",            // ETFIQ flow date D
           "order_date": "2026-11-24",       // NYSE session before D: when the orders were struck
           "generated_at", "schema_version": 3, "etfiq_schema_versions": {...},   // 3: totals leave round trips out of flow_usd
           "warnings": ["segment not in aggregates.json: ...", "barometer ticker has no row in the edition: BITB"]},

  "headline": {
    "as_of", "order_date",
    "lead": "On Nov 25, 2026, 2,771 US-listed ETFs ...",   // ETFIQ's own sentence
    "windows": {"1D" | "1W" | "1M": {
        "from", "to", "sessions",
        "flow_usd",               // covered net flow
        "round_trip_usd",
        "funds_with_flow",        // funds counted in the window
        "coverage_assets_pct",    // share of all US ETF assets in those funds
        "flow_pct"}},             // flow as % of their assets at the window start
    "day": {"inflows_usd", "outflows_usd", "funds_in", "funds_out", "funds_held"}   // 1D only
  },

  "coverage": {"as_of", "daily_funds", "daily_assets_pct", "monthly_only_funds", "monthly_only_assets_pct",
               "no_data_funds", "no_data_assets_pct", "universe_funds",
               "excluded_issuers": [{"issuer", "funds", "coverage": "monthly only" | "none" | "not listed"}],
               "statement": "Covered funds only: ETFIQ has daily flows for 2,942 ETFs, about 58% ..."},

  "categories": [{"id": "Stocks", "label", "daily_coverage_assets_pct",
                  "windows": {"1D" | "1W" | "1M": GroupWindow | null}}],   // Stocks, Bonds, Commodities, Allocation
  "desks":      [ same shape ],   // core, leverage, crypto, themes, income, buffer, alternatives
  // GroupWindow = {"from", "to", "sessions", "flow_usd", "round_trip_usd", "funds_with_flow", "funds_complete" (funds with data on every
  //                session of the window), "funds_total" (funds in the group), "coverage_assets_pct", "flow_pct"}

  "rotation": {
    "windows": ["1W", "1M"],
    "sectors" | "bond_duration" | "bond_credit": {"title", "rows": [{"segment", "label", "slug", "windows": {"1W", "1M": GroupWindow | null}}]},
    "size_style": {"title", "rows": [{... , "size": "large|mid|small", "style": "value|blend|growth"}]},
    "regions": {"title",
                "buckets": [{"id": "us" | "developed_international" | "emerging_markets", "label", "segments": [...],
                             "windows": {"1W", "1M": {"from", "to", "sessions",
                                                       "flow_usd" (sum of member segment flows with a flow),
                                                       "funds_with_flow", "segments_with_data" (members with a flow)}}}],
                "rows": [{segment row, "bucket"}],
                "unbucketed": [segment row]}   // Asia-Pacific, Asia-Pacific ex-Japan, single country, global: mixed, in no bucket
  },

  "top_movers": {"1D" | "1W": {
      "from", "to", "sessions",
      "inflows" | "outflows": [{"rank", "ticker", "name", "issuer", "desk", "flow_usd", "round_trip_usd", "flow_pct",
                                "complete" (data on every session of the window), "page"}],   // up to 10 each, ETFIQ's order
      "excluded": [{"ticker", "side", "reason": "round_trip" | "status <status>", "flow_usd"?, "round_trip_usd"?}]}},

  "signals": {
    "unusual": {"rule": {"lookback_sessions": 250, "top_share": 0.01, "how"},
                "day":  [{"ticker", "name", "date", "flow_usd", "side": "in|out", "rank", "of"}],
                "week": [{"ticker", "name", "from", "to", "flow_usd", "side", "rank", "of"}]},
    "streaks": {"rule": {"min_days": 5, "how"},
                "counts": {"all": {"in", "out", "on_run"}},
                "longest_in" | "longest_out": [{"ticker", "name", "side", "days" (sessions with a flow),
                                                "sessions" (trading days reached), "from", "to", "flow_usd", "page"}]}
  },

  "barometer": {
    "funds": [FundRow + {"group"}],
    "dropped": [{"ticker", "group", "coverage": "monthly" | "none" | "not covered"}],
    "proxies": [{"for": "VOO", "use": ["IVV", "SPY"], "note"}]   // only while the fund is not daily-covered
  },
  // FundRow = {"ticker", "name", "issuer", "status": "ok" | "spans-sessions" | "held" | "not_in_edition", "why",
  //            "day": {"flow_usd", "round_trip_usd", "flow_pct"},           // null unless status is ok
  //            "windows": {"1W" | "1M": {"from", "to", "sessions" (in the window), "sessions_with_data",
  //                                      "complete" (null when sessions_with_data is unknown),
  //                                      "flow_usd", "round_trip_usd", "flow_pct"} | null},    // from the fund file
  //            "streak": {"side", "days", "sessions", "from", "to", "flow_usd"} | null,   // current run, any length
  //            "unusual": {"day" | "week": {"rank", "of", "side"} | null} | null,
  //            "fund_file": bool, "page"}

  "crypto": {"label": "Covers IBIT, ETHA, BITB only; excludes FBTC, GBTC, ...",
             "excluded": ["FBTC", ...],
             "funds": [FundRow],
             "desk_total": {"label", "daily_coverage_assets_pct", "windows": {"1D", "1W", "1M": GroupWindow}}}
}
```

## Output: `etf_flows_history.json`

```jsonc
{
  "_README", "source", "cite",
  "meta": {"as_of", "generated_at", "schema_version": 3},
  "coverage_change": {"capture_from": "2026-10-01", "note"},
  "daily":   [{"date", "flow_usd", "round_trip_usd" | null, "funds" | null}],    // last 250 flow dates
  "weekly":  [{"week_start", "flow_usd", "round_trip_usd", "funds"}],            // ETFIQ's 53 weeks
  "monthly": [{"month", "flow_usd", "round_trip_usd", "funds"}],                 // ETFIQ's 13 months
  "barometer": {"SPY": [{"date", "flow_usd"}] | null, ...},                      // last 63 rows; null if its file failed
  "barometer_pages": {"SPY": "https://etfiq.com/funds/spy", ...}                 // the ETFIQ page each series comes from
}
```

- `daily[].flow_usd` is the step between consecutive points of ETFIQ's running total (`series.json`); `round_trip_usd` and `funds` are filled for the ~63 days ETFIQ's timeline lists. The daily total includes counts that span several sessions on the day they land, so it can exceed the latest file's 1D headline, which leaves them out (on 2026-11-25: $5.27B against $4.72B, the difference being exactly the 112 multi-session counts).
- Before `coverage_change.capture_from` only funds with issuer history files are counted (about 720–760); after it about 2,700–3,100. Charts should mark the break; `weekly[].funds` shows it.

## Barometer

A fixed set of familiar funds that ETFIQ's coverage file lists as daily-covered. The collector re-checks coverage each run and moves any fund that loses it to `dropped`. Each is chosen for being the fund readers already follow for its exposure:

| Group | Funds | Why |
|---|---|---|
| U.S. core | SPY, IVV, QQQ, IWM, DIA, RSP | The S&P 500, Nasdaq-100, Russell 2000, Dow and equal-weight S&P funds most quoted in flow stories. IVV and SPY stand in for VOO, which is monthly-only. |
| Growth and value | IWF, IWD | Russell 1000 growth and value, the standard large-cap style pair. |
| Sectors | XLK, XLF, XLE, XLV, XLI, XLY, XLP, XLU, XLB, XLRE, XLC, SOXX | All eleven Select Sector SPDRs, plus SOXX for semiconductors (SMH is not used because its ETFIQ flows span sessions). |
| International | EFA, IEFA, EEM, IEMG | Developed and emerging markets, two widely held funds each. VXUS and VEA are monthly-only. |
| Bonds | SGOV, SHY, IEF, TLT, AGG, LQD, HYG | The Treasury curve from bills to 20+ years, the aggregate index (in place of BND) and investment-grade and high-yield credit. |
| Precious metals | GLD, IAU, SLV | The gold and silver funds behind most commodity flow headlines. |
| Spot crypto | IBIT, ETHA, BITB | The spot bitcoin and ether funds ETFIQ covers daily. HODL is daily-covered but not listed. |
| Leveraged | TQQQ, SOXL | The largest leveraged funds, read as a retail-sentiment gauge. |

Not daily-covered, so not in the barometer: VOO, VTI, BND, VXUS, VEA, VUG, VTV, VIG, VGT, VNQ (Vanguard, monthly only) and FBTC, GBTC, ARKB, BTC, BRRR, FETH, ETHE (crypto). `proxies` in `config.yml` labels the stand-ins.

## Configuration

`config.yml`: ETFIQ base URL, User-Agent and pacing; output names and history lengths; the notable issuers named in the coverage statement; the barometer, proxies and crypto lists; the rotation panels (which ETFIQ segments each panel and region bucket holds).

## Running locally

```bash
cd etffundflows
python fetch_etf_fund_flows.py --output-dir /tmp/etf-flows --max-fund-files 2
```

`--max-fund-files` caps the per-fund requests for a quick check (about six requests in all); the other barometer funds then show `fund_file: false`. Without `--published` a run does not skip an edition that is already published. `--allow-lagging` (not allowed with `--published`) also writes while per-fund files still trail the edition; the workflow's manual test mode runs with it, and without `--published`, so its artifact has output. No API key is needed. Never copy local output into deanfi-data by hand.
