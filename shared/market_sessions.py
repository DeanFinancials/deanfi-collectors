"""Completed NYSE sessions, from the pandas_market_calendars NYSE calendar.

A session counts as completed once its market close is at or before ``now``,
so a Saturday run ends on Friday, a weekday run before the open ends on the
prior session, and an early-close day (for example the day after
Thanksgiving, 13:00 ET) counts from its early close.

``python3 -m shared.market_sessions --event <github event name>`` resolves the
market date for a daily-news run (see ``resolve_news_run`` and ``main``).
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional, Sequence, TextIO
from zoneinfo import ZoneInfo

import pandas_market_calendars as mcal

NEW_YORK = ZoneInfo("America/New_York")

# A scheduled daily-news run whose last completed session closed longer ago than
# this follows no new session (a holiday night). Any holiday gap is at least
# 24 hours; 16 leaves room for GitHub starting the 04:35 UTC cron hours late.
SCHEDULED_MAX_AGE = timedelta(hours=16)


@dataclass(frozen=True)
class Session:
    """One NYSE session: its trading date and its open and close in UTC."""

    date: date
    open_utc: datetime
    close_utc: datetime


def last_completed_sessions(n: int, now_utc: Optional[datetime] = None) -> List[Session]:
    """Return the last ``n`` completed NYSE sessions, oldest first.

    Args:
        n: Number of sessions (at least 1).
        now_utc: The current time; defaults to the real current time. A naive
            value is taken as UTC.
    """
    if n < 1:
        raise ValueError("n must be at least 1")
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    # Calendar days that surely hold n sessions plus holidays and today.
    start = (now_utc - timedelta(days=n * 2 + 10)).date()
    schedule = mcal.get_calendar("NYSE").schedule(start_date=start, end_date=now_utc.date())
    completed = schedule[schedule["market_close"] <= now_utc]
    if len(completed) < n:
        raise ValueError(f"only {len(completed)} completed NYSE sessions found before {now_utc.isoformat()}")

    return [
        Session(
            date=idx.date(),
            open_utc=row["market_open"].to_pydatetime(),
            close_utc=row["market_close"].to_pydatetime(),
        )
        for idx, row in completed.tail(n).iterrows()
    ]



def _as_utc(now_utc: Optional[datetime]) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc


@dataclass(frozen=True)
class NewsRun:
    """What a daily-news run labels its output with, or why it collects nothing."""

    market_date: date
    skip: bool = False
    reason: str = ""


def resolve_news_run(event: str, requested: Optional[date] = None, now_utc: Optional[datetime] = None) -> NewsRun:
    """Resolve the session a daily-news run covers.

    - ``requested`` (the Worker's ``market_date`` input) must be the last
      completed session, else ``ValueError``: a run never labels a session that
      has not closed or one that a newer session has replaced.
    - Scheduled runs use the last completed session, and skip when it closed
      more than ``SCHEDULED_MAX_AGE`` ago (holiday nights).
    - Other runs use today's New York date only while today's session is open,
      so a mid-day manual run covers the session in progress; otherwise
      (before the open, after the close, after midnight, weekends, holidays)
      the last completed session.
    """
    now = _as_utc(now_utc)
    last = last_completed_sessions(1, now)[-1]

    if requested is not None:
        if requested != last.date:
            raise ValueError(f"market_date {requested} is not the last completed NYSE session ({last.date})")
        return NewsRun(requested)

    if event == "schedule":
        if now - last.close_utc > SCHEDULED_MAX_AGE:
            return NewsRun(last.date, skip=True, reason=(
                f"the last completed NYSE session ({last.date}) closed more than "
                f"{int(SCHEDULED_MAX_AGE.total_seconds() // 3600)} hours ago; nothing new to collect"
            ))
        return NewsRun(last.date)

    today = now.astimezone(NEW_YORK).date()
    schedule = mcal.get_calendar("NYSE").schedule(start_date=today, end_date=today)
    if not schedule.empty and schedule["market_open"].iloc[0] <= now < schedule["market_close"].iloc[0]:
        return NewsRun(today)
    return NewsRun(last.date)


def is_last_session_of_week(day: date) -> bool:
    """True when ``day`` is an NYSE session and no later session falls in its ISO week."""
    sunday = day + timedelta(days=6 - day.weekday())
    sessions = mcal.get_calendar("NYSE").schedule(start_date=day, end_date=sunday)
    return len(sessions) == 1 and sessions.index[0].date() == day


def main(argv: Optional[Sequence[str]] = None, now_utc: Optional[datetime] = None, out: TextIO = sys.stdout) -> int:
    """CLI for daily-news.yml: append ``value=`` and ``skip=`` lines to ``--output``.

    Notices go to ``out``; an invalid ``--requested`` date fails with exit code 1.
    """
    parser = argparse.ArgumentParser(description="Resolve the market date for a daily-news run")
    parser.add_argument("--event", required=True, help="GITHUB_EVENT_NAME")
    parser.add_argument("--requested", default="", help="market_date dispatch input (YYYY-MM-DD); empty for none")
    parser.add_argument("--output", required=True, help="file to append key=value lines to (GITHUB_OUTPUT)")
    args = parser.parse_args(argv)

    try:
        requested = date.fromisoformat(args.requested) if args.requested.strip() else None
        run = resolve_news_run(args.event, requested, now_utc)
    except ValueError as exc:
        print(f"::error title=Invalid market date::{exc}", file=out)
        return 1

    with open(args.output, "a") as fh:
        fh.write(f"value={run.market_date.isoformat()}\nskip={'true' if run.skip else 'false'}\n")
    if run.skip:
        print(f"::notice title=Daily news skipped::{run.reason}", file=out)
    else:
        print(f"Resolved market_date: {run.market_date.isoformat()}", file=out)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    sys.exit(main())
