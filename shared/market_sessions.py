"""Completed NYSE sessions, from the pandas_market_calendars NYSE calendar.

A session counts as completed once its market close is at or before ``now``,
so a Saturday run ends on Friday, a weekday run before the open ends on the
prior session, and an early-close day (for example the day after
Thanksgiving, 13:00 ET) counts from its early close.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional

import pandas_market_calendars as mcal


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
