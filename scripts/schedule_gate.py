#!/usr/bin/env python3
"""Let a backup cron run skip when a successful run already covered its session.

The deanfi-actions-backstop Worker dispatches the evening workflows on time on
NYSE trading days; their crons stay as a backup, but GitHub starts them hours
late. A scheduled run whose cron is one of ``--cron`` looks up the NYSE session
that cron backs up (the last session completed when the cron was due, if it
closed at most ``MAX_SESSION_AGE`` earlier) and skips when a run of the same
workflow created at or after ``--after`` New York time on that session's date
concluded ``success``. While an earlier run created after that boundary is
still queued or running, it waits for it (up to ``--max-wait-minutes``).

Every other case runs: non-schedule
events, crons not listed, crons due on a night that follows no new session
(weekends, holidays), and any failure to read the run list, so a Worker outage
or an API error still leaves the backup working.

Usage in a workflow (``permissions: actions: read``):
    python3 scripts/schedule_gate.py --workflow market-data-close.yml \
        --cron '20 21 * * 1-5' --after 17:00
with EVENT_SCHEDULE=${{ github.event.schedule }} and GH_TOKEN=${{ github.token }};
GitHub sets GITHUB_EVENT_NAME, GITHUB_REPOSITORY, GITHUB_RUN_ID and
GITHUB_API_URL. Writes run=true|false to GITHUB_OUTPUT.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, NamedTuple, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.ny_hour_gate import scheduled_instant  # noqa: E402
from shared.market_sessions import NEW_YORK, SCHEDULED_MAX_AGE, last_completed_sessions  # noqa: E402

# A gated cron is due at most ~8 hours after its session's close; a holiday or
# weekend gap is at least 24 hours. Same limit as scheduled daily-news runs.
MAX_SESSION_AGE = SCHEDULED_MAX_AGE
ACTIVE_STATUSES = {"queued", "in_progress", "waiting", "pending", "requested"}
POLL_SECONDS = 30


class Decision(NamedTuple):
    run: bool
    reason: str


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def session_boundary(scheduled_utc: datetime, after: str) -> Optional[datetime]:
    """UTC instant from which a run counts for the session this cron backs up.

    None when the cron was due on a night that follows no new session.
    """
    session = last_completed_sessions(1, scheduled_utc)[-1]
    if scheduled_utc - session.close_utc > MAX_SESSION_AGE:
        return None
    day = session.date
    hour, minute = (int(part) for part in after.split(":"))
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=NEW_YORK).astimezone(timezone.utc)


def evaluate(runs: Iterable[dict], boundary: datetime, own_run_id: int) -> tuple[str, str]:
    """Return ("skip" | "wait" | "run", reason) for the runs created so far."""
    waiting = None
    for run in runs:
        if run.get("id") == own_run_id or _parse_time(run["created_at"]) < boundary:
            continue
        if run.get("status") == "completed" and run.get("conclusion") == "success":
            return "skip", f"run {run['id']} ({run.get('event')}, created {run['created_at']}) succeeded"
        if run.get("status") in ACTIVE_STATUSES and int(run.get("id", 0)) < own_run_id and waiting is None:
            waiting = f"run {run['id']} ({run.get('event')}, created {run['created_at']}) is {run['status']}"
    if waiting:
        return "wait", waiting
    return "run", "no successful run of this workflow covers the session"


def decide(
    event: str,
    schedule: str,
    backup_crons: Sequence[str],
    after: str,
    own_run_id: int,
    list_runs: Callable[[datetime], list],
    now: Callable[[], datetime],
    sleep: Callable[[float], None] = time.sleep,
    max_wait: timedelta = timedelta(minutes=10),
) -> Decision:
    if event != "schedule":
        return Decision(True, f"{event or 'unknown'} event")
    if schedule not in backup_crons:
        return Decision(True, f"cron {schedule!r} is not gated")

    started = now()
    scheduled = scheduled_instant(schedule, started) or started
    try:
        boundary = session_boundary(scheduled, after)
    except ValueError as exc:
        return Decision(True, f"NYSE calendar unavailable ({exc})")
    if boundary is None:
        return Decision(True, f"cron due {scheduled.isoformat()} follows no new NYSE session")

    deadline = started + max_wait
    while True:
        try:
            verdict, reason = evaluate(list_runs(boundary), boundary, own_run_id)
        except Exception as exc:  # fail open: the backup must still run
            return Decision(True, f"could not read runs ({type(exc).__name__}: {exc})")
        since = f"since {boundary.astimezone(NEW_YORK):%Y-%m-%d %H:%M %Z}"
        if verdict == "skip":
            return Decision(False, f"{reason} {since}")
        if verdict == "run":
            return Decision(True, f"{reason} {since}")
        if now() >= deadline:
            return Decision(True, f"{reason} after waiting {int(max_wait.total_seconds() // 60)} min")
        print(f"Waiting: {reason}", flush=True)
        sleep(POLL_SECONDS)


def github_runs(api_url: str, repo: str, workflow: str, token: str) -> Callable[[datetime], list]:
    def fetch(boundary: datetime) -> list:
        query = urllib.parse.urlencode({
            "created": f">={boundary.strftime('%Y-%m-%dT%H:%M:%SZ')}",
            "per_page": "100",
            "exclude_pull_requests": "true",
        })
        request = urllib.request.Request(
            f"{api_url}/repos/{repo}/actions/workflows/{workflow}/runs?{query}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)["workflow_runs"]
    return fetch


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workflow", required=True, help="this workflow's file name")
    parser.add_argument("--cron", action="append", required=True,
                        help="a backup cron to gate (repeatable); other crons always run")
    parser.add_argument("--after", required=True,
                        help="HH:MM New York time on the session date from which a run counts")
    parser.add_argument("--max-wait-minutes", type=int, default=10,
                        help="how long to wait for an earlier active run of this workflow")
    args = parser.parse_args(argv)
    datetime.strptime(args.after, "%H:%M")

    env = os.environ
    decision = decide(
        event=env.get("GITHUB_EVENT_NAME", ""),
        schedule=env.get("EVENT_SCHEDULE", ""),
        backup_crons=args.cron,
        after=args.after,
        own_run_id=int(env.get("GITHUB_RUN_ID") or 0),
        list_runs=github_runs(env.get("GITHUB_API_URL", "https://api.github.com"),
                              env.get("GITHUB_REPOSITORY", ""), args.workflow,
                              env.get("GH_TOKEN") or env.get("GITHUB_TOKEN", "")),
        now=lambda: datetime.now(timezone.utc),
        max_wait=timedelta(minutes=args.max_wait_minutes),
    )
    if decision.run:
        print(f"Running: {decision.reason}")
    else:
        print(f"::notice title=Backup cron skipped::{decision.reason}")
    output = env.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as fh:
            fh.write(f"run={str(decision.run).lower()}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
