"""last_completed_sessions: a session counts once its close has passed."""

import io
from datetime import date, datetime, timezone

import pytest

from shared.market_sessions import is_last_session_of_week, last_completed_sessions, main, resolve_news_run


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



# Mon-Fri ET sessions used below: EDT week 2026-07-13..17, EST Thanksgiving week
# 2026-11-23..27 (Thu 26 closed, Fri 27 closes 13:00 ET = 18:00 UTC).
@pytest.mark.parametrize("now,event,requested,expected", [
    # Worker run (market_date input) still running after midnight ET.
    ("2026-07-15T04:10:00", "workflow_dispatch", date(2026, 7, 14), date(2026, 7, 14)),  # Wed 00:10 EDT
    ("2026-07-17T04:10:00", "workflow_dispatch", date(2026, 7, 16), date(2026, 7, 16)),  # Fri 00:10 EDT
    ("2026-07-18T04:10:00", "workflow_dispatch", date(2026, 7, 17), date(2026, 7, 17)),  # Sat 00:10 EDT
    # Manual runs without the input: today only while the market is open.
    ("2026-11-20T05:10:00", "workflow_dispatch", None, date(2026, 11, 19)),  # Fri 00:10 EST
    ("2026-07-14T12:00:00", "workflow_dispatch", None, date(2026, 7, 13)),   # Tue 08:00 EDT, pre-open
    ("2026-07-14T16:00:00", "workflow_dispatch", None, date(2026, 7, 14)),   # Tue 12:00 EDT, mid-session
    ("2026-07-14T22:00:00", "workflow_dispatch", None, date(2026, 7, 14)),   # Tue 18:00 EDT, after the close
    ("2026-11-27T14:00:00", "workflow_dispatch", None, date(2026, 11, 25)),  # early-close day 09:00 EST
    ("2026-11-27T17:00:00", "workflow_dispatch", None, date(2026, 11, 27)),  # early-close day 12:00 EST
    ("2026-11-27T18:30:00", "workflow_dispatch", None, date(2026, 11, 27)),  # after the 13:00 EST close
    ("2026-11-28T17:00:00", "workflow_dispatch", None, date(2026, 11, 27)),  # Saturday 12:00 EST
    ("2026-11-26T17:00:00", "workflow_dispatch", None, date(2026, 11, 25)),  # Thanksgiving, closed
    # Scheduled fallback (04:35 UTC): the last completed session.
    ("2026-11-25T04:35:00", "schedule", None, date(2026, 11, 24)),  # Tue 23:35 EST
    ("2026-07-15T04:35:00", "schedule", None, date(2026, 7, 14)),   # Wed 00:35 EDT
    ("2026-07-15T07:35:00", "schedule", None, date(2026, 7, 14)),   # started 3 hours late
    ("2026-11-28T04:35:00", "schedule", None, date(2026, 11, 27)),  # after Friday's early close
])
def test_resolve_news_run(now, event, requested, expected):
    run = resolve_news_run(event, requested, _utc(now))
    assert run.market_date == expected
    assert run.skip is False


def test_scheduled_run_on_a_holiday_night_skips():
    run = resolve_news_run("schedule", None, _utc("2026-11-27T04:35:00"))  # Thanksgiving, 23:35 EST
    assert run.skip is True
    assert run.market_date == date(2026, 11, 25)
    assert "2026-11-25" in run.reason


@pytest.mark.parametrize("now,requested", [
    ("2026-07-15T04:10:00", date(2026, 7, 15)),  # Wednesday has not closed
    ("2026-07-15T04:10:00", date(2026, 7, 13)),  # Tuesday replaced Monday
    ("2026-07-14T16:00:00", date(2026, 7, 14)),  # mid-session
])
def test_requested_date_must_be_the_last_completed_session(now, requested):
    with pytest.raises(ValueError):
        resolve_news_run("workflow_dispatch", requested, _utc(now))


@pytest.mark.parametrize("day,expected", [
    (date(2026, 7, 17), True),    # Friday
    (date(2026, 7, 16), False),
    (date(2026, 4, 2), True),     # Thursday before Good Friday
    (date(2026, 11, 27), True),   # Friday early close
    (date(2026, 11, 25), False),  # Thanksgiving week: Friday still trades
    (date(2026, 11, 28), False),  # Saturday is no session
])
def test_is_last_session_of_week(day, expected):
    assert is_last_session_of_week(day) is expected


def _main(tmp_path, now, *args):
    output = tmp_path / "github_output"
    out = io.StringIO()
    code = main(["--output", str(output), *args], now_utc=_utc(now), out=out)
    return code, (output.read_text() if output.exists() else ""), out.getvalue()


def test_main_writes_date_and_skip(tmp_path):
    code, written, _ = _main(tmp_path, "2026-07-15T04:10:00", "--event", "workflow_dispatch", "--requested", "2026-07-14")
    assert code == 0
    assert written == "value=2026-07-14\nskip=false\n"


def test_main_empty_request_resolves(tmp_path):
    code, written, _ = _main(tmp_path, "2026-11-20T05:10:00", "--event", "workflow_dispatch", "--requested", "")
    assert code == 0
    assert written.startswith("value=2026-11-19\n")


def test_main_skip_prints_a_notice(tmp_path):
    code, written, out = _main(tmp_path, "2026-11-27T04:35:00", "--event", "schedule")
    assert code == 0
    assert "skip=true" in written
    assert "::notice" in out


@pytest.mark.parametrize("requested", ["2026-07-15", "not-a-date"])
def test_main_rejects_bad_requests_without_writing(tmp_path, requested):
    code, written, out = _main(tmp_path, "2026-07-15T04:10:00", "--event", "workflow_dispatch", "--requested", requested)
    assert code == 1
    assert written == ""
    assert "::error" in out
