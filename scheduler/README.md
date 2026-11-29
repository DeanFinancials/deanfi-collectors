# Intraday collection handoffs

GitHub's scheduled events can arrive hours late or be dropped. After each
intraday collector run, a separate job dispatches the next run directly through
the GitHub API. This keeps an active session moving without waiting for another
cron event. No external scheduler or additional secret is required.

## Operation

- The timer continues across nights, weekends, and date boundaries. Cron and
  the deanfi-actions-backstop Worker's restart check (see `docs/workflows.md`)
  are recovery paths if a chain fails or is cancelled; normal daily startup does
  not wait for a scheduled event.
- Handoffs set `collect_data=false` outside weekdays 08:00 to 17:00
  America/New_York. Those runs skip the entire collection job, including its
  runner, dependencies, API requests, and data-repository lock. Only the slim
  timer runs until the next collection window, including daylight saving time.
- The next run targets 15 minutes after the current run was created. A timer
  waits at most 13 minutes to fit the ubuntu-slim runner's 15-minute job limit.
  Quick skipped collections may therefore hand off slightly sooner.
- A newer cron, push, manual, or handoff run takes ownership. The timer checks
  again immediately before dispatch to suppress overlapping chains. A run is
  newer when its run ID is higher: run IDs follow creation order in practice
  (observed, not documented by GitHub), while API timestamps can be wrong.
- Collection and timers have separate concurrency groups. Waiting never holds
  the shared deanfi-data repository write lock. A recent-publication guard skips
  collection when all four intraday sections were updated within ten minutes.
- The timer runs after collection failures too, so a transient source error
  does not stop the next attempt. The timer also runs when collection is skipped.
  Cancellation or the disable variable stops the handoff; newer runs take over
  from older attempts.
- If the timer job fails (for example a runner DNS failure during checkout, an
  API outage past its retries, or the job timeout), a `rescue-handoff` job runs
  on a fresh ubuntu-latest runner. It retries for about five minutes with
  growing backoff. Each attempt first applies the same newer-run check as the
  timer and exits if any newer run exists, including one created by a dispatch
  that failed ambiguously. Otherwise it dispatches a handoff immediately with
  `collect_data` set from the same hours rule. That run may start before the
  usual 15 minutes; the recent-publication guard skips its collection if data
  was published within ten minutes. The rescue job does not run when the timer
  succeeds, is cancelled or skipped, or the disable variable is set.
- Only the timer and rescue jobs receive `actions: write`; they dispatch the
  fixed main branch workflow using the short-lived `GITHUB_TOKEN`. No
  data-repository token is exposed to the scheduler.

Set the repository variable `MARKET_INTRADAY_CHAIN_DISABLED=true` to stop
handoffs. Cron and manual collection remain available. Remove the variable or
set it to `false`, then manually run `Market Data Collection (15-min)` on main
to restart immediately. The next cron run or backstop Worker dispatch also
restarts it.

## Limits and cost

GitHub still controls runner availability. The continuous timer removes normal
daily cron dependence, but cannot guarantee execution during a GitHub outage.
A timer failure leaves a visible
failed job, and the rescue job continues the chain. Only if both fail does the
chain wait for the backstop Worker's restart check, the next cron or a manual
run. Neither job blindly retries a
dispatch after an ambiguous network failure: each checks for a newer run first.

The timer uses the standard ubuntu-slim runner. This repository is public, so
standard GitHub-hosted runner minutes are free under GitHub's current billing
rules. The timer does not create artifacts or caches. Existing collection
artifact and cache storage remain subject to their normal allowances.

If the repository becomes private, continuous timer operation at $0.002/minute
would be approximately $90/month for 31 days, before included minutes and
per-job rounding. Collection jobs would consume their usual minutes separately;
outside collection hours those jobs are skipped.

See [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions)
and [runner pricing](https://docs.github.com/en/billing/reference/actions-runner-pricing).

## Validation

Run `node --test scheduler/next-run.test.mjs` for handoff, duplicate, API error,
disable-switch, overnight handoffs, and daylight-saving boundary tests. Run
`python -m pytest tests/test_market_collection_schedule.py -q` for collection
hours and freshness guards. In Actions, verify successive `Market data (handoff)`
runs, successful data publication, and the existing deanfi-data R2 sync workflow.
