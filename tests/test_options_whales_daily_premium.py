"""Options whales summary: daily_premium splits overall_sentiment's totals by session.

No network: trades are hand-built whale records.
"""

from datetime import date

import pytest

from tests.test_options_whales_cli import whales

SESSIONS = [date(2026, 11, 20), date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 27)]


def _trade(ticker, kind, premium, timestamp):
    return {"underlying": ticker, "contract": f"{ticker}{kind}{timestamp}", "type": kind,
            "premium": premium, "timestamp": timestamp, "tier": "notable", "dte": 30}


TRADES = {
    "AAPL": [
        _trade("AAPL", "CALL", 150000.10, "2026-11-20T15:00:00Z"),
        _trade("AAPL", "PUT", 210000.25, "2026-11-23T19:59:59.123456789Z"),  # nanosecond precision
        _trade("AAPL", "CALL", 333333.33, "2026-11-27T17:30:00Z"),
    ],
    "MSFT": [
        _trade("MSFT", "PUT", 120000.05, "2026-11-20T20:00:00Z"),
        _trade("MSFT", "CALL", 101010.01, "2026-11-23T14:31:00Z"),
        _trade("MSFT", "CALL", 99999.99, "2026-11-27T14:45:00Z"),
    ],
}  # nothing on 2026-11-24 or 2026-11-25


def _summary(trades=TRADES, sessions=SESSIONS):
    return whales.build_summary_json(trades, [], {}, whales.load_config(), session_dates=sessions)


def test_daily_rows_sum_to_overall_totals():
    summary = _summary()
    rows, overall = summary["daily_premium"], summary["overall_sentiment"]

    assert sum(r["call_premium"] for r in rows) == pytest.approx(overall["call_premium_total"])
    assert sum(r["put_premium"] for r in rows) == pytest.approx(overall["put_premium_total"])
    assert sum(r["trade_count"] for r in rows) == overall["total_whale_trades"]


def test_one_row_per_session_oldest_first_with_zero_days():
    rows = _summary()["daily_premium"]

    assert [r["date"] for r in rows] == [d.isoformat() for d in SESSIONS]
    assert rows[2] == {"date": "2026-11-24", "call_premium": 0.0, "put_premium": 0.0, "trade_count": 0}
    assert rows[3] == {"date": "2026-11-25", "call_premium": 0.0, "put_premium": 0.0, "trade_count": 0}
    assert rows[0] == {"date": "2026-11-20", "call_premium": pytest.approx(150000.10),
                       "put_premium": pytest.approx(120000.05), "trade_count": 2}
    assert isinstance(rows[0]["trade_count"], int) and isinstance(rows[2]["call_premium"], float)


def test_no_trades_gives_all_zero_rows():
    rows = _summary(trades={})["daily_premium"]

    assert [r["date"] for r in rows] == [d.isoformat() for d in SESSIONS]
    assert all(r["call_premium"] == 0 and r["put_premium"] == 0 and r["trade_count"] == 0 for r in rows)


def test_session_is_new_york_date_not_utc_date():
    # 00:30 UTC on Nov 24 is 19:30 ET on Nov 23 (EST, UTC-5): it belongs to the Nov 23 session.
    late = {"XYZ": [_trade("XYZ", "PUT", 500000.0, "2026-11-24T00:30:00Z"),
                    _trade("XYZ", "CALL", 400000.0, "2026-11-23T23:59:59Z")]}

    rows = {r["date"]: r for r in _summary(trades=late)["daily_premium"]}

    assert rows["2026-11-23"]["put_premium"] == 500000.0
    assert rows["2026-11-23"]["call_premium"] == 400000.0
    assert rows["2026-11-23"]["trade_count"] == 2
    assert rows["2026-11-24"]["trade_count"] == 0


def test_rows_are_ordered_regardless_of_trade_order():
    shuffled = {"Z": list(reversed(TRADES["AAPL"] + TRADES["MSFT"]))}

    assert _summary(trades=shuffled)["daily_premium"] == _summary()["daily_premium"]
    dates = [r["date"] for r in _summary(trades=shuffled)["daily_premium"]]
    assert dates == sorted(dates)


def test_collector_passes_its_lookback_sessions(monkeypatch):
    from datetime import datetime, timezone
    from tests.test_options_whales_coverage import _FakeClient

    fake = _FakeClient()
    fake.request_count = 0
    fake.deadline = None
    monkeypatch.setattr(whales, "AlpacaOptionsClient", lambda *a, **k: fake)

    summary, _trades = whales.collect_options_whales(
        ["XYZ"], whales.load_config(), "k", "s", now_utc=datetime(2026, 11, 28, 12, tzinfo=timezone.utc))

    rows = summary["daily_premium"]
    assert [r["date"] for r in rows] == [d.isoformat() for d in SESSIONS]
    assert sum(r["call_premium"] for r in rows) == pytest.approx(summary["overall_sentiment"]["call_premium_total"])
    assert sum(r["put_premium"] for r in rows) == pytest.approx(summary["overall_sentiment"]["put_premium_total"])
    assert sum(r["trade_count"] for r in rows) == summary["overall_sentiment"]["total_whale_trades"] > 0


@pytest.mark.parametrize("bad_timestamp", ["", None, "not a time", "2026-11-23T15:00:00"])
def test_trade_without_usable_timestamp_is_skipped(bad_timestamp):
    # '' and None parse to NaT without raising; a naive timestamp cannot be tz-converted.
    trades = {"XYZ": [_trade("XYZ", "CALL", 200000.0, bad_timestamp),
                      _trade("XYZ", "PUT", 300000.0, "2026-11-23T15:00:00Z")]}

    rows = {r["date"]: r for r in _summary(trades=trades)["daily_premium"]}

    assert list(rows) == [d.isoformat() for d in SESSIONS]
    assert sum(r["trade_count"] for r in rows.values()) == 1
    assert rows["2026-11-23"]["put_premium"] == 300000.0
    assert all(r["call_premium"] == 0 for r in rows.values())


def test_daily_premium_description_only_in_summary_readme():
    config = whales.load_config()
    summary = whales.build_summary_json(TRADES, [], {}, config, session_dates=SESSIONS)
    trades_json = whales.build_trades_json(TRADES, {}, [], {}, config)

    assert "daily_premium" in summary["_README"]["field_descriptions"]
    assert "daily_premium" not in trades_json["_README"]["field_descriptions"]
