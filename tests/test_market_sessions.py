"""last_completed_sessions: a session counts once its close has passed."""

from datetime import date, datetime, timezone

import pytest

from shared.market_sessions import last_completed_sessions


def _utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def test_saturday_run_ends_on_friday():
    sessions = last_completed_sessions(5, _utc("2026-11-28T12:00:00"))  # Saturday

    assert [s.date for s in sessions] == [
        date(2026, 11, 20), date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 27),
    ]  # Thanksgiving (Nov 26) is skipped
    assert sessions[0].open_utc == _utc("2026-11-20T14:30:00")
    assert sessions[-1].close_utc == _utc("2026-11-27T18:00:00")  # 13:00 ET early close


def test_weekday_morning_before_open_excludes_today():
    sessions = last_completed_sessions(5, _utc("2026-11-24T13:00:00"))  # Tue 08:00 ET

    assert sessions[-1].date == date(2026, 11, 23)
    assert sessions[0].date == date(2026, 11, 17)


def test_mid_session_excludes_today():
    sessions = last_completed_sessions(1, _utc("2026-11-24T17:00:00"))  # Tue 12:00 ET

    assert sessions[-1].date == date(2026, 11, 23)


def test_early_close_day_counts_once_closed():
    before = last_completed_sessions(1, _utc("2026-11-27T17:59:00"))  # 12:59 ET
    after = last_completed_sessions(1, _utc("2026-11-27T18:00:00"))  # 13:00 ET early close

    assert before[-1].date == date(2026, 11, 25)
    assert after[-1].date == date(2026, 11, 27)
    assert after[-1].close_utc == _utc("2026-11-27T18:00:00")


def test_naive_now_is_utc_and_n_must_be_positive():
    assert last_completed_sessions(1, datetime(2026, 11, 28, 12))[-1].date == date(2026, 11, 27)
    with pytest.raises(ValueError):
        last_completed_sessions(0, _utc("2026-11-28T12:00:00"))
