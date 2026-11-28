"""Options whales: full pagination, expired-contract coverage, session window, sentiment rule.

No network: requests.get and the API client are faked.
"""

from datetime import date, datetime, timezone

import pytest

from tests.test_options_whales_cli import whales
from optionswhales.utils import BEARISH_CALL_PUT_RATIO, BULLISH_CALL_PUT_RATIO, calculate_sentiment, detect_sweeps, sentiment_direction

WINDOW_START = datetime(2026, 11, 20, 14, 30, tzinfo=timezone.utc)
WINDOW_END = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)


class _NoWait:
    def wait_if_needed(self):
        pass


class _Response:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _client_with_pages(monkeypatch, pages):
    """A client whose requests.get serves `pages` in order and records each call."""
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None):
        calls.append((url, dict(params or {})))
        return _Response(pages.pop(0))

    monkeypatch.setattr(whales.requests, "get", fake_get)
    return whales.AlpacaOptionsClient("k", "s", _NoWait()), calls


def test_trades_follow_next_page_token_and_merge_symbols(monkeypatch):
    client, calls = _client_with_pages(monkeypatch, [
        {"trades": {"A": [{"p": 1}], "B": [{"p": 2}]}, "next_page_token": "t1"},
        {"trades": {"B": [{"p": 3}]}, "next_page_token": "t2"},
        {"trades": {"C": [{"p": 4}]}, "next_page_token": None},
    ])

    trades = client.get_option_trades(["A", "B", "C"], WINDOW_START, WINDOW_END)

    assert trades == {"A": [{"p": 1}], "B": [{"p": 2}, {"p": 3}], "C": [{"p": 4}]}
    assert [c[1].get("page_token") for c in calls] == [None, "t1", "t2"]
    first = calls[0][1]
    assert first["limit"] == 10000
    assert first["start"] == "2026-11-20T14:30:00Z"
    assert first["end"] == "2026-11-27T18:00:00Z"  # explicit end: the last session's close


def test_chain_pages_to_exhaustion_at_max_limit(monkeypatch):
    client, calls = _client_with_pages(monkeypatch, [
        {"snapshots": {"A": {}}, "next_page_token": "t1"},
        {"snapshots": {"B": {}}, "next_page_token": None},
    ])

    assert set(client.get_option_chain("XYZ")) == {"A", "B"}
    assert [c[1]["limit"] for c in calls] == [1000, 1000]
    assert calls[1][1]["page_token"] == "t1"


def test_contracts_list_active_and_expired_with_explicit_bounds(monkeypatch):
    client, calls = _client_with_pages(monkeypatch, [
        {"option_contracts": [{"symbol": "A"}], "next_page_token": "t1"},
        {"option_contracts": [{"symbol": "B"}], "next_page_token": None},
        {"option_contracts": [{"symbol": "C"}], "next_page_token": None},
    ])

    contracts = client.get_option_contracts("XYZ", date(2026, 11, 20), date(2029, 11, 20))

    assert [c["symbol"] for c in contracts] == ["A", "B", "C"]
    assert [c[1]["status"] for c in calls] == ["active", "active", "inactive"]
    assert all(c[0] == "https://paper-api.alpaca.markets/v2/options/contracts" for c in calls)
    assert calls[0][1]["underlying_symbols"] == "XYZ"
    assert calls[0][1]["expiration_date_gte"] == "2026-11-20"
    assert calls[0][1]["expiration_date_lte"] == "2029-11-20"
    assert calls[0][1]["limit"] == 10000


def test_failed_page_marks_contract_list_incomplete(monkeypatch):
    client, _ = _client_with_pages(monkeypatch, [])
    monkeypatch.setattr(client, "_request", lambda *a, **k: None)

    assert client.get_option_contracts("XYZ", date(2026, 11, 20), date(2029, 11, 20)) is None


EXPIRED = "XYZ261120C00110000"  # expired Fri Nov 20, inside the window
ACTIVE = "XYZ261218C00110000"
DORMANT = "XYZ270115C00200000"  # last traded before the window


class _FakeClient:
    def __init__(self):
        self.trade_calls = []

    def get_stock_price(self, ticker):
        return 100.0

    def get_option_contracts(self, ticker, expiration_gte, expiration_lte):
        assert expiration_gte == date(2026, 11, 20)
        return [
            {"symbol": EXPIRED, "status": "inactive", "expiration_date": "2026-11-20", "close_price_date": "2026-11-20"},
            {"symbol": ACTIVE, "status": "active", "expiration_date": "2026-12-18", "close_price_date": "2026-11-26"},
            {"symbol": DORMANT, "status": "active", "expiration_date": "2027-01-15", "close_price_date": "2026-10-01"},
            # Inactive but expiring after the window: an adjusted contract, not a lookback expiry.
            {"symbol": "XYZ261231C00110000", "status": "inactive", "expiration_date": "2026-12-31", "close_price_date": "2026-11-24"},
        ]

    def get_option_chain(self, ticker):
        # Snapshots list active contracts only: the expired one is absent.
        return {
            ACTIVE: {"latestTrade": {"t": "2026-11-27T17:00:00.5Z"}, "latestQuote": {"bs": 10, "as": 10}},
            DORMANT: {"latestTrade": {"t": "2026-10-01T15:00:00Z"}},
        }

    def get_option_trades(self, symbols, start, end):
        self.trade_calls.append((list(symbols), start, end))
        return {
            EXPIRED: [{"s": 50, "p": 30.0, "t": "2026-11-20T15:00:00Z", "x": "C"}],
            ACTIVE: [{"s": 10, "p": 2.0, "t": "2026-11-27T17:00:00Z", "x": "C"}],
        }


def _config():
    return {
        "collection": {"atm_threshold_pct": 1.0},
        "rate_limiting": {"options_batch_size": 100},
        "interpretation": {"vol_oi_flags": {"high_threshold": 0.2, "notable_threshold": 0.05}},
    }


def test_contract_expired_inside_window_is_still_queried():
    client = _FakeClient()

    otm, _atm, ok = whales.process_trades_for_ticker(client, "XYZ", WINDOW_START, WINDOW_END, _config())

    assert ok
    ((symbols, start, end),) = client.trade_calls
    assert sorted(symbols) == sorted([EXPIRED, ACTIVE])  # dormant and adjusted contracts skipped
    assert (start, end) == (WINDOW_START, WINDOW_END)
    expired_trades = [t for t in otm if t["contract"] == EXPIRED]
    assert expired_trades and expired_trades[0]["premium"] == 150000
    assert expired_trades[0]["dte"] == 0  # traded on its expiration day


def test_snapshot_fallback_when_contract_list_fails():
    chain = {ACTIVE: {"latestTrade": {"t": "2026-11-27T17:00:00Z"}}, DORMANT: {}}
    assert whales.select_contracts_to_query(None, chain, WINDOW_START, date(2026, 11, 27)) == [ACTIVE]


def test_collect_uses_last_completed_sessions(monkeypatch):
    fake = _FakeClient()
    fake.request_count = 0
    monkeypatch.setattr(whales, "AlpacaOptionsClient", lambda *a, **k: fake)
    config = whales.load_config()

    summary, _trades = whales.collect_options_whales(
        ["XYZ"], config, "k", "s", now_utc=datetime(2026, 11, 28, 12, tzinfo=timezone.utc))

    meta = summary["metadata"]
    assert (meta["lookback_start"], meta["lookback_end"]) == ("2026-11-20", "2026-11-27")
    assert fake.trade_calls[0][1:] == (WINDOW_START, WINDOW_END)


@pytest.mark.parametrize("calls, puts, expected", [
    (126, 100, "BULLISH"),
    (125, 100, "NEUTRAL"),  # exactly 1.25
    (100, 100, "NEUTRAL"),
    (80, 100, "NEUTRAL"),  # exactly 0.8
    (79, 100, "BEARISH"),
    (1, 0, "BULLISH"),  # no puts: unbounded ratio
    (0, 0, "NEUTRAL"),
    (0, 1, "BEARISH"),
])
def test_sentiment_rule(calls, puts, expected):
    assert (BULLISH_CALL_PUT_RATIO, BEARISH_CALL_PUT_RATIO) == (1.25, 0.8)
    assert sentiment_direction(calls, puts) == expected
    trades = [{"type": "CALL", "premium": calls}, {"type": "PUT", "premium": puts}]
    assert calculate_sentiment(trades)["direction"] == expected


def test_no_put_premium_has_null_ratio():
    result = calculate_sentiment([{"type": "CALL", "premium": 500}])
    assert result["direction"] == "BULLISH" and result["call_put_ratio"] is None


def test_sweeps_use_the_same_rule():
    def leg(kind, premium, second):
        return {"underlying": "XYZ", "type": kind, "premium": premium, "contract": f"{kind}{second}",
                "timestamp": f"2026-11-20T15:00:{second:02d}Z", "contracts": 1, "strike": 100}

    neutral = detect_sweeps([leg("CALL", 110, 1), leg("PUT", 100, 2), leg("CALL", 0, 3)], 60, 3)
    assert neutral[0]["sentiment"] == "NEUTRAL"  # 1.1: calls >= puts used to say BULLISH
    bullish = detect_sweeps([leg("CALL", 130, 1), leg("PUT", 100, 2), leg("CALL", 0, 3)], 60, 3)
    assert bullish[0]["sentiment"] == "BULLISH"
