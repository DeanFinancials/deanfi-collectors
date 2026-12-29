# Workflows

GitHub Actions in `.github/workflows/` run every collector and publish to `deanfi-data`. How a workflow is built (checkout, copy, freshness, commit, concurrency) is in `docs/architecture.md`; this page is the inventory and setup reference.

## Inventory

Cron is UTC. ET equivalents drift by an hour with daylight saving time unless noted. The Due (ET) column is when a cron is due, not when it runs: GitHub starts this repo's scheduled runs 5–12 hours late, typically about 5 hours for crons due 21:00–22:30 UTC and 8–10 hours for those due 02:00–10:00 UTC, and about 96% of the intraday 15-minute fires produce no run at all. The self-dispatching chain (`scheduler/README.md`) covers intraday collection and the Worker covers the evening chain (below), so those workflows' crons are backups. Rows marked DST-gated list both UTC crons and run once at the stated New York time year-round (see `docs/architecture.md`).

| Workflow | Cron (UTC) | Due (ET); runs start hours later | Timeout (min) | Publishes |
|---|---|---|---|---|
| `market-data-intraday.yml` | `7,22,37,52 8-21 * * 1-5` plus self-dispatched handoffs and the deanfi-workers `deanfi-actions-backstop` restart check (every 15 min, weekdays 12:00–21:45 UTC) | every 15 min, weekdays 08:00–17:00 ET (DST-safe) | 12 (+15 timer job, +10 rescue job) | advance-decline, major-indexes, meanreversion, implied-volatility |
| `market-data-close.yml` | `20 21 * * 1-5`, `45 3 * * 2-6` | 4:20pm EST / 5:20pm EDT, and 10:45pm EST / 11:45pm EDT on the session day | 15 gate + 15 | same four sections, after the close |
| `economy-indicators.yml` | `0 14 * * 1-5`, `0 17 * * 1-5` | 9am & 12pm EST / 10am & 1pm EDT; Worker at 10:00 and 13:00 ET on trading days (see Evening chain) | 10 | economy-breadth, consumer-credit, housing-affordability |
| `etf-fund-flows.yml` | `0 1 * * 2-6`, `30 3 * * *` | 9pm and 11:30pm EDT / 8pm and 10:30pm EST; the 03:30 UTC run also catches weekend and late ETFIQ editions | 15 gate + 15 | etf-fund-flows |
| `daily-news.yml` | `35 4 * * 2-6` | 11:35pm EST Mon–Fri / 12:35am EDT Tue–Sat (see Evening chain) | 5 resolve, 15 gate + 15 | daily-news, then dispatches deanfi-data combine-daily-snapshots.yml (dispatched runs only with `dispatch_combine`) |
| `analyst-trends.yml` | `0 2 * * 2-6`, `0 3 * * 2-6` | weeknights 10pm ET (DST-gated); Worker at 22:00 ET on trading days, crons are gated backups (see Evening chain) | 5 DST gate, 15 schedule gate + 15 | analyst-trends |
| `earnings-calendar.yml` | `45 3 * * 2-6` | 10:45pm EST / 11:45pm EDT weeknights | 15 gate + 20 | earnings-calendar |
| `earnings-surprises.yml` | `5 4 * * 2-6` | 11:05pm EST / 12:05am EDT weeknights | 15 gate + 20 | earnings-surprises |
| `sp-growth.yml` | `40 21 * * 1-5` | weekdays after the close (4:40pm EST / 5:40pm EDT) | 15 gate + 30 | sp100growth, sp500growth |
| `options-whales.yml` | `15 21 * * 1-5` | weekdays after the close (4:15pm EST / 5:15pm EDT); the collect job queues behind any stock-whales scan | 15 gate + 90 collect + 5 publish | options-whales |
| `stock-whales.yml` | `20 13-22 * * 1-5`, `30 1 * * 2-6` | hourly, 8:20am–5:20pm EST / 9:20am–6:20pm EDT, plus 8:30pm EST / 9:30pm EDT | 40 collect + 5 publish | stock-whales (summary, trades, `sessions/` store) |
| `support-resistence.yml` | `0 9 * * 1-5`, `0 10 * * 1-5` | weekdays 5am ET (DST-gated); Worker at 05:00 ET on trading days, crons are gated backups (see Evening chain) | 5 DST gate, 15 schedule gate + 15 | supportresistence |
| `education-facts.yml` | `0 4 * * 4` | weekly, Wed night | 15 | education/facts.json |
| `gsc-topics.yml` | `15 4 * * 1,4` | Sun and Wed nights | 10 | education/topics.json |
| `ci.yml` | none (every push and pull request) | n/a | 15 | nothing: runs `python3 -m pytest -q`, `python3 -m pytest -q dailynews/tests` and `node --test scheduler/next-run.test.mjs` |

### Evening chain

On NYSE trading days the deanfi-workers `deanfi-actions-backstop` Worker dispatches the evening workflows on time (ET): `market-data-close.yml` at 17:05, `options-whales.yml` at 17:10, `sp-growth.yml` at 17:30, `etf-fund-flows.yml` (`mode=full`), `earnings-calendar.yml` and `earnings-surprises.yml` at 20:00, `stock-whales.yml` at 20:20 and `analyst-trends.yml` at 22:00. The same Worker also dispatches `support-resistence.yml` at 05:00 ET and `economy-indicators.yml` at 10:00 and 13:00 ET on trading days, each with a retry 5 minutes later that skips when a run is active or was created in the past 30 minutes; their GitHub crons start 8 to 18 hours late and sometimes not at all. The `options-whales.yml` 17:10 slot skips when a run is active or was created in the past hour, and its 17:15 retry when one is active or was created in the past 30 minutes, so a recent cron run can suppress one or both slots. The `sp-growth.yml` 17:30 slot skips when a run is active or was created in the past hour, and its 17:35 retry when one is active or was created in the past 30 minutes, so a recent cron run (the 21:40 UTC cron is due 16:40 ET in winter) can suppress one or both slots. From 21:00 it dispatches `daily-news.yml` with `dispatch_combine=true` and `market_date=<session>` once those runs other than sp-growth finish; it waits for them until 22:30, then dispatches anyway, and retries a failed daily-news run until 23:30. It finds that run by its title, `Daily News <session> (combine)` (the workflow's `run-name`). daily-news then dispatches deanfi-data combine-daily-snapshots.yml, which starts the website's Market Pulse article. From 22:00 to 23:30 the Worker also dispatches combine itself every 15 minutes when tonight's daily-news run succeeded but the session's public archive is still missing, unless a combine run is active or one created after that news run has failed. Morning recovery: on trading-day mornings the Worker dispatches combine at 04:30/05:30 ET when the public archive for the previous session is missing (HTTP 404) and no combine run is active and none created at or after 04:00 ET that morning has failed; it also re-runs daily-news at 04:00/04:45 ET first when needed. Friday's session is therefore recovered on Monday. The crons of these workflows except stock-whales and economy-indicators are gated backups for the Worker. The economy-indicators crons stay ungated: they are due more than 16 hours after the close, past what the gate maps to a session, so a late cron run repeats the Worker's FRED read. Each gated workflow first runs a `schedule-gate` job (`scripts/schedule_gate.py`; no lock, `actions: read`); if that job fails, times out or is cancelled, the collect job still runs, and only a cancelled workflow stops it. A scheduled run of a gated cron skips its collect job, and succeeds without touching deanfi-data, when a run of the same workflow created at or after the boundary below (New York time, on the session the cron backs up: the last NYSE session closed when the cron was due) concluded `success`, whatever its event. While an earlier run created after that boundary is still queued or running, the gate waits up to 10 minutes for it, then runs if it is still unresolved. The gate never skips other events, a cron due on a night that follows no new session (weekends, holidays), or a run whose run list it cannot read, so a Worker outage or expired token leaves the backup working.

| Workflow | Gated cron | Counts runs created from (ET, session date) |
|---|---|---|
| `market-data-close.yml` | `20 21 * * 1-5`, `45 3 * * 2-6` | 17:00 |
| `options-whales.yml` | `15 21 * * 1-5` | 17:00 |
| `sp-growth.yml` | `40 21 * * 1-5` | 17:00 |
| `etf-fund-flows.yml` | `0 1 * * 2-6` | 19:55 |
| `earnings-calendar.yml` | `45 3 * * 2-6` | 19:55 |
| `earnings-surprises.yml` | `5 4 * * 2-6` | 19:55 |
| `daily-news.yml` | `35 4 * * 2-6` | 20:55 |
| `analyst-trends.yml` | `0 2 * * 2-6`, `0 3 * * 2-6` | 17:00 |
| `support-resistence.yml` | `0 9 * * 1-5`, `0 10 * * 1-5` | 17:00 |

Caveats of counting any successful run:

- A successful manual run counts too, including an `etf-fund-flows.yml` `mode=test` or `mode=test-fallbacks` run that published nothing, so one after the boundary also stops that night's backup cron.
- A successful manual run with non-default inputs (for example an `options-whales.yml` custom `lookback_days`, or a `sp-growth.yml` `universe=sp100-only` or `sp500-only` run, which counts as covering both universes) also counts as covering the session, so the backup cron skips.
- etf-fund-flows: when the Worker's 20:00 ET run finds no new ETFIQ edition it still succeeds, so the gated 01:00 UTC backup skips; the ungated 03:30 UTC cron still picks the edition up. A run that finds a new edition it cannot bring up to date fails, so the backup retries it.
- market-data-close: from about 20:00 to 21:30 ET Yahoo's daily bar for the session has no close, so the breadth guard fails any run that starts then. The late-started 21:20 UTC backup often lands there; the 03:45 UTC backup lands after it in both EST and EDT. Like the first, it skips when any run created after 17:00 ET on the session succeeded, including one that published a stale bar. It repairs deanfi-data, not that evening's Market Pulse input, which combine builds from about 21:00–23:30 ET.
- market-data-close: a Worker run that succeeded with a stale bar also stops the backup; its "Verify recovered market date" step only requires a breadth date and prints the ET date, so it does not catch one.
- support-resistence: its 05:00 ET backup on a Monday (or after a holiday) follows a session that closed more than 16 hours earlier, so the gate lets it run and it repeats the Worker's 05:00 run.
- Re-running a skipped scheduled run is gated again; use `workflow_dispatch` to force collection.

Not gated: the etf-fund-flows daily 03:30 UTC cron (weekend and late ETFIQ editions) and every `stock-whales.yml` cron. A stock-whales run that is cut by its scan budget still succeeds and publishes partial progress (`stockwhales/README.md`) without covering the session, so its late hourly and 01:30 UTC crons are the catch-up runs that finish it. A late stock-whales run that is active in the 21:00–22:30 ET window delays the Worker's daily-news dispatch until it finishes. When a cron run collects, a publish step can still skip output that is not newer (etf-fund-flows edition, options-whales snapshot, stock-whales session store); a scheduled daily-news run skips holiday nights; none that fires before 21:00 ET starts the article chain.

`daily-news.yml` resolves its market date in a `resolve-market-date` job (`shared/market_sessions.py` `resolve_news_run`) before taking the `deanfi-data-repo` lock:

- A `market_date` input must be the last completed NYSE session, or the run fails.
- Scheduled runs use the last completed session, so a start after midnight ET keeps the right date; when that session closed more than 16 hours ago (a holiday night) the run skips without collecting.
- Other runs use today only while the market is open (a mid-day manual run); otherwise the last completed session.

The scheduled fallback does not dispatch combine when deanfi-data already holds a valid `dailycombined/market_pulse_input.json` for that session (`scripts/market_pulse_built.py`). It checks the git copy because this repo never reads R2, so if combine published to R2 but its commit failed, the fallback dispatches one redundant combine.

All workflows except `ci.yml` also accept `workflow_dispatch`. Notable inputs: `sp-growth.yml` (`universe`: both, sp100-only, sp500-only), `etf-fund-flows.yml` (`mode`: test, test-fallbacks or full; only scheduled and `full` runs publish; test-fallbacks checks every source, see `etffundflows/README.md`), `options-whales.yml` (`lookback_days`: 1–60 trading days; `test_mode`; test runs do not publish), `stock-whales.yml` (`test_mode`; test runs do not publish), `daily-news.yml` (`weekly_override` forces weekly-wrap mode, 5 catalysts; `dispatch_combine` also dispatches combine, for runs after the close; `market_date` pins the session, see Evening chain). Pushes that touch the market collectors, their guards or the workflow files also trigger `market-data-intraday.yml` and `market-data-close.yml`, both on main only (see each file's `push.paths`).

## Secrets and variables

Set in **Settings → Secrets and variables → Actions**.

| Secret | Used by |
|---|---|
| `DATA_REPO_TOKEN` | Every workflow except `ci.yml`: checks out and pushes to `deanfi-data`. `daily-news.yml` also uses it to dispatch combine-daily-snapshots.yml, so it needs Actions read/write on `deanfi-data`. |
| `FINNHUB_API_KEY` | `daily-news.yml`, `analyst-trends.yml`, `earnings-calendar.yml`, `earnings-surprises.yml`, `sp-growth.yml` |
| `FRED_API_KEY` | `economy-indicators.yml`, `education-facts.yml` |
| `ALPACA_API_KEY`, `ALPACA_API_SECRET` | `options-whales.yml`, `stock-whales.yml`, `support-resistence.yml` |
| `ALPHA_VANTAGE_API_KEY` | `sp-growth.yml` (optional annual revenue/EPS fallback) |
| `FMP_API_KEY` | `sp-growth.yml` (optional annual revenue/EPS fallback; free tier is 250 calls/day) |
| `BLS_API_KEY`, `BEA_API_KEY` | `education-facts.yml` (BEA optional) |
| `GSC_CLIENT_ID`, `GSC_CLIENT_SECRET`, `GSC_REFRESH_TOKEN` | `gsc-topics.yml` (OAuth 2.0) |

Repository variable `MARKET_INTRADAY_CHAIN_DISABLED=true` stops the intraday handoff chain (see `scheduler/README.md`).

An unset optional secret reaches the collector as an empty string, and the collector skips that source. yfinance needs no key. `GITHUB_TOKEN` is read-only on this repo except for the intraday `schedule-next` and `rescue-handoff` jobs, which get `actions: write` to dispatch the next run.

## Changing or adding a workflow

- Copy an existing single-collector workflow (for example `support-resistence.yml`) and keep its structure: both checkouts into the same paths, Python 3.11, the `deanfi-data-repo` concurrency block, a `timeout-minutes`, a `data_freshness.json` update and the commit step from `docs/architecture.md`.
- Pass `workflow_dispatch` inputs to scripts through `env:` and validate them there; never write `${{ inputs.* }}` inside a `run:` script (`tests/test_workflow_inputs.py`).
- For a fixed New York time, schedule both UTC hours and gate the job with `scripts/ny_hour_gate.py` as `analyst-trends.yml` does; do not hand-toggle commented-out crons.
- Pin every third-party action to a full commit SHA with a version comment; `tests/test_workflow_action_pinning.py` enforces this and Dependabot (`.github/dependabot.yml`) groups the updates.
- `git add` only your section's paths and `data_freshness.json`, never `cache/`.
- Add the collector to `docs/collectors.md` and the workflow and its secrets to this page. When a schedule changes, also update its `_README` text in `shared/update_schedules.py`.
- Test with a manual `workflow_dispatch` run, then confirm the commit in `deanfi-data` and the sync-to-r2.yml run that follows.
