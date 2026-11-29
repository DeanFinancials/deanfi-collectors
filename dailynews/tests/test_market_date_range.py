"""News queries and weekly mode follow the session date, not the wall clock."""

import sys
from pathlib import Path

import pytest

DAILYNEWS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DAILYNEWS_DIR))

import collect_catalysts  # noqa: E402
import fetch_sector_news  # noqa: E402
from finnhub_client import get_date_range  # noqa: E402


def test_date_range_ends_on_market_date_env(monkeypatch):
    monkeypatch.setenv("MARKET_DATE", "2026-07-14")  # a run still going at 00:10 EDT Wednesday
    assert get_date_range(3) == ("2026-07-11", "2026-07-14")


def test_explicit_market_date_wins(monkeypatch):
    monkeypatch.setenv("MARKET_DATE", "2026-07-14")
    assert get_date_range(2, market_date="2026-11-27") == ("2026-11-25", "2026-11-27")


def test_without_market_date_uses_today(monkeypatch):
    monkeypatch.delenv("MARKET_DATE", raising=False)
    start, end = get_date_range(3)
    assert start < end


def test_sector_metadata_uses_the_range_it_is_given(monkeypatch):
    monkeypatch.delenv("MARKET_DATE", raising=False)
    output = fetch_sector_news.format_output({}, {"news": {"lookback_days": 3}}, ("2026-07-11", "2026-07-14"))
    assert output["metadata"]["date_range"]["from"] == "2026-07-11"
    assert output["metadata"]["date_range"]["to"] == "2026-07-14"


@pytest.mark.parametrize("market_date,expected", [
    ("2026-07-17", True),   # Friday
    ("2026-07-16", False),  # Thursday
    ("2026-04-02", True),   # Thursday before Good Friday
    ("not-a-date", False),
    (None, False),
])
def test_weekly_mode_is_the_last_session_of_the_week(monkeypatch, market_date, expected):
    monkeypatch.delenv("MARKET_PULSE_WEEKLY_OVERRIDE", raising=False)
    assert collect_catalysts._detect_weekly_mode(market_date) is expected


def test_weekly_override_still_forces_weekly_mode(monkeypatch):
    monkeypatch.setenv("MARKET_PULSE_WEEKLY_OVERRIDE", "true")
    assert collect_catalysts._detect_weekly_mode("2026-07-15") is True
