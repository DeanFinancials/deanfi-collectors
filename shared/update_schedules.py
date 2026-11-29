"""Update schedules that collectors write into their output `_README` blocks.

Each string describes when the workflow actually publishes, in New York time.
The crons are in `.github/workflows/`, the evening dispatch times in the
deanfi-workers `deanfi-actions-backstop` Worker (`docs/workflows.md`).
`tests/test_update_schedules.py` checks the cron and intraday-window parts of
these strings against the workflows; it cannot check the Worker times.
"""

# market-data-intraday.yml (15-minute chain, scripts/check_market_collection.py
# window) plus market-data-close.yml (Worker 17:05 ET, and its 21:20 and 03:45 UTC backup
# crons, which skip when a run already covered the session: scripts/schedule_gate.py; the
# 03:45 one lands after the ~20:00-21:30 ET hours when Yahoo's daily bar has no close).
# Used by the major-indexes, meanreversion and implied-volatility writers.
MARKET_DATA = (
    "Every 15 minutes on weekdays, 8:00am-5:00pm ET, plus post-close runs: "
    "~5:05pm ET on NYSE trading days, and backup crons Mon-Fri at 4:20pm EST / 5:20pm EDT "
    "and Mon-Fri at 10:45pm EST / 11:45pm EDT that skip when that session's run already succeeded"
)

# earnings-calendar.yml: Worker 20:00 ET on trading days, plus its 03:45 UTC backup cron
# (skipped when the 20:00 ET run already succeeded).
EARNINGS_CALENDAR = (
    "Trading-day evenings (~8:00pm ET), "
    "plus a backup cron run Mon-Fri at 10:45pm EST / 11:45pm EDT "
    "that skips when the evening run already succeeded"
)

# options-whales.yml: 21:15 UTC backup cron (skipped when a run created after
# 17:00 ET already covered the session). The Worker's 17:10 ET slot skips if a run is
# active or started in the past hour, its 17:15 ET retry if one is active or started
# in the past 30 min, so a recent cron run can suppress one or both slots.
OPTIONS_WHALES = (
    "Mon-Fri at 4:15pm EST / 5:15pm EDT (backup cron, skipped when that session's run "
    "already succeeded), plus a Worker run on NYSE trading days "
    "at ~5:10pm ET (retry ~5:15pm ET; skipped when a recent run exists)"
)

# stock-whales.yml: hourly cron 13:20-22:20 UTC, Worker 20:20 ET on trading days,
# evening cron 01:30 UTC.
STOCK_WHALES = (
    "Hourly at :20, Mon-Fri at 8:20am-5:20pm EST / 9:20am-6:20pm EDT, plus evening runs "
    "that read the rest of the extended-hours session: ~8:20pm ET on NYSE trading days, "
    "and a cron run Mon-Fri at 8:30pm EST / 9:30pm EDT"
)
