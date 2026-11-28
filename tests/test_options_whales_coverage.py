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


class _ErrorResponse:
    def __init__(self, status):
        self.status_code = status
        self.text = "error"


def _client_with_responses(monkeypatch, responses, **kwargs):
    """Like _client_with_pages, but each item may be a payload or an HTTP status code."""
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None):
        calls.append((url, dict(params or {})))
        item = responses.pop(0)
        return _ErrorResponse(item) if isinstance(item, int) else _Response(item)

    monkeypatch.setattr(whales.requests, "get", fake_get)
    monkeypatch.setattr(whales.time, "sleep", lambda s: None)
    return whales.AlpacaOptionsClient("k", "s", _NoWait(), **kwargs), calls


def test_second_page_failure_makes_trades_incomplete(monkeypatch):
    page1 = {"trades": {"A": [{"t": "1", "p": 1, "s": 1}]}, "next_page_token": "t1"}
    client, calls = _client_with_responses(monkeypatch, [page1, 500, 500, 500, 500])

    with pytest.raises(whales.ScanIncomplete):
        client.get_option_trades(["A"], WINDOW_START, WINDOW_END)
    assert len(calls) == 5  # page 1, then page 2 tried 1 + 3 retries; page 1 is not kept


def test_transient_failure_is_retried(monkeypatch):
    client, calls = _client_with_responses(monkeypatch, [503, {"snapshots": {"A": {}}, "next_page_token": None}])

    assert set(client.get_option_chain("XYZ")) == {"A"}
    assert len(calls) == 2


def test_non_transient_error_is_not_retried(monkeypatch):
    client, calls = _client_with_responses(monkeypatch, [403])

    with pytest.raises(whales.ScanIncomplete):
        client.get_option_chain("XYZ")
    assert len(calls) == 1


def test_replayed_cursor_is_incomplete_not_duplicated(monkeypatch):
    trade = {"t": "2026-11-20T15:00:00.000000001Z", "x": "C", "p": 1.0, "s": 5, "c": "I"}
    client, _ = _client_with_responses(monkeypatch, [
        {"trades": {"A": [trade]}, "next_page_token": "t1"},
        {"trades": {"A": [trade]}, "next_page_token": "t1"},  # API hands back the same cursor
    ])

    with pytest.raises(whales.ScanIncomplete, match="repeated page token"):
        client.get_option_trades(["A"], WINDOW_START, WINDOW_END)


def test_duplicate_trades_across_pages_are_dropped(monkeypatch):
    trade = {"t": "2026-11-20T15:00:00.000000001Z", "x": "C", "p": 1.0, "s": 5, "c": "I"}
    other = {**trade, "x": "N"}
    client, _ = _client_with_responses(monkeypatch, [
        {"trades": {"A": [trade]}, "next_page_token": "t1"},
        {"trades": {"A": [trade, other]}, "next_page_token": None},
    ])

    assert client.get_option_trades(["A"], WINDOW_START, WINDOW_END) == {"A": [trade, other]}


def test_more_than_10000_contracts_on_one_underlying(monkeypatch):
    first = [{"symbol": f"XYZ261218C{i:08d}"} for i in range(10000)]
    second = [{"symbol": f"XYZ261218P{i:08d}"} for i in range(324)]
    client, calls = _client_with_responses(monkeypatch, [
        {"option_contracts": first, "next_page_token": "t1"},
        {"option_contracts": second, "next_page_token": None},
        {"option_contracts": [], "next_page_token": None},
    ])

    contracts = client.get_option_contracts("XYZ", date(2026, 11, 20), date(2029, 11, 20))

    assert len(contracts) == 10324
    assert calls[1][1]["page_token"] == "t1"


def test_stock_prices_are_batched(monkeypatch):
    client, calls = _client_with_responses(monkeypatch, [
        {"trades": {f"S{i}": {"p": 10.0} for i in range(100)}},
        {"trades": {"S100": {"p": 0}}},
    ])

    prices = client.get_stock_prices([f"S{i}" for i in range(101)])

    assert len(calls) == 2 and len(prices) == 100 and "S100" not in prices


def test_deadline_stops_requests(monkeypatch):
    client, calls = _client_with_responses(monkeypatch, [], deadline=0.0)

    with pytest.raises(whales.DeadlineExceeded):
        client.get_option_chain("XYZ")
    assert calls == []


EXPIRED = "XYZ261120C00110000"  # expired Fri Nov 20, inside the window
ACTIVE = "XYZ261218C00110000"
DORMANT = "XYZ270115C00200000"  # last traded before the window
UNKNOWN = "XYZ261120P00090000"  # expired, no snapshot and no close_price_date: activity unknown
DEACTIVATED = "XYZ261231C00110000"  # inactive, expires after the window
ADJUSTED = "XYZ1261218C00110000"  # adjusted root: the OCC parser rejects it


def _contract(symbol, status, expiration, close_date, kind="call", strike="110", multiplier="100"):
    return {"symbol": symbol, "status": status, "expiration_date": expiration, "close_price_date": close_date,
            "type": kind, "strike_price": strike, "multiplier": multiplier}


class _FakeClient:
    def __init__(self):
        self.trade_calls = []
        self.unqueryable_contracts = {}

    def count_unqueryable(self, ticker, count):
        self.unqueryable_contracts[ticker] = self.unqueryable_contracts.get(ticker, 0) + count

    def get_stock_prices(self, symbols):
        return {}  # batch miss: each ticker fetches its own price

    def get_stock_price(self, ticker):
        return 100.0

    def get_option_contracts(self, ticker, expiration_gte, expiration_lte):
        assert expiration_gte == date(2026, 11, 20)
        return [
            _contract(EXPIRED, "inactive", "2026-11-20", "2026-11-20"),
            _contract(ACTIVE, "active", "2026-12-18", "2026-11-26"),
            _contract(DORMANT, "active", "2027-01-15", "2026-10-01", strike="200"),
            _contract(UNKNOWN, "inactive", "2026-11-20", None, kind="put", strike="90"),
            _contract(DEACTIVATED, "inactive", "2026-12-31", "2026-11-24"),
            _contract(ADJUSTED, "active", "2026-12-18", "2026-11-25", multiplier="200"),
        ]

    def get_option_chain(self, ticker):
        # Snapshots list active contracts only: expired and deactivated ones are absent.
        return {
            ACTIVE: {"latestTrade": {"t": "2026-11-27T17:00:00.5Z"}, "latestQuote": {"bs": 10, "as": 10}},
            DORMANT: {"latestTrade": {"t": "2026-10-01T15:00:00Z"}},
        }

    def get_option_trades(self, symbols, start, end):
        self.trade_calls.append((list(symbols), start, end))
        trade = {"s": 50, "p": 30.0, "t": "2026-11-20T15:00:00Z", "x": "C"}
        answers = {
            EXPIRED: [trade],
            ACTIVE: [{"s": 10, "p": 2.0, "t": "2026-11-27T17:00:00Z", "x": "C"}],  # $2K: below the floor
            UNKNOWN: [trade],
            DEACTIVATED: [trade],
            ADJUSTED: [trade],
        }
        # Like the API, answer only for the symbols requested.
        return {symbol: answers[symbol] for symbol in symbols if symbol in answers}


def _config():
    return {
        "collection": {"atm_threshold_pct": 1.0},
        "rate_limiting": {"options_batch_size": 100},
        "interpretation": {"vol_oi_flags": {"high_threshold": 0.2, "notable_threshold": 0.05}},
    }


def test_contract_enumeration_covers_expired_deactivated_unknown_and_adjusted():
    client = _FakeClient()

    otm = whales.process_trades_for_ticker(client, "XYZ", WINDOW_START, WINDOW_END, _config(), min_premium=100000)

    ((symbols, start, end),) = client.trade_calls
    # DORMANT is skipped as inactive; ADJUSTED because the trades endpoint rejects non-OCC roots
    assert sorted(symbols) == sorted([EXPIRED, ACTIVE, UNKNOWN, DEACTIVATED])
    assert (start, end) == (WINDOW_START, WINDOW_END)
    by_contract = {t["contract"]: t for t in otm}
    assert set(by_contract) == {EXPIRED, UNKNOWN, DEACTIVATED}  # ACTIVE's $2K trade dropped in-worker
    assert client.unqueryable_contracts == {"XYZ": 1}  # ADJUSTED, counted for the published metadata
    assert by_contract[EXPIRED]["premium"] == 150000
    assert by_contract[EXPIRED]["dte"] == 0  # traded on its expiration day
    assert by_contract[UNKNOWN]["type"] == "PUT" and by_contract[UNKNOWN]["strike"] == 90


def test_trades_query_only_sends_symbols_the_endpoint_accepts():
    # Alpaca answered "invalid symbol: \"1NVDA261218C00699000\" does not match ^[A-Z]{1,5}..."
    ok = whales.TRADES_QUERYABLE_SYMBOL.fullmatch
    assert ok("NVDA261218C00699000") and ok("F261218P00010000")
    assert not ok("1NVDA261218C00699000") and not ok(ADJUSTED)
    assert not ok("NVDA261218C00699000\n")  # fullmatch: no trailing newline
    assert not ok("NVDA261218C0069900\u0663")  # ASCII digits only


def test_collect_uses_last_completed_sessions(monkeypatch):
    fake = _FakeClient()
    fake.request_count = 0
    fake.deadline = None
    monkeypatch.setattr(whales, "AlpacaOptionsClient", lambda *a, **k: fake)
    config = whales.load_config()

    summary, _trades = whales.collect_options_whales(
        ["XYZ"], config, "k", "s", now_utc=datetime(2026, 11, 28, 12, tzinfo=timezone.utc))

    meta = summary["metadata"]
    assert (meta["lookback_start"], meta["lookback_end"]) == ("2026-11-20", "2026-11-27")
    assert meta["incomplete_tickers"] == []
    assert meta["unqueryable_contracts"] == {"XYZ": 1}
    assert fake.trade_calls[0][1:] == (WINDOW_START, WINDOW_END)


class _FailingClient(_FakeClient):
    def __init__(self, failing, deadline=None):
        super().__init__()
        self.failing = failing
        self.deadline = deadline
        self.request_count = 0

    def get_stock_price(self, ticker):
        if ticker in self.failing:
            raise whales.ScanIncomplete("boom")
        return 100.0


def _collect(monkeypatch, client, tickers):
    monkeypatch.setattr(whales, "AlpacaOptionsClient", lambda *a, **k: client)
    return whales.collect_options_whales(
        tickers, whales.load_config(), "k", "s", now_utc=datetime(2026, 11, 28, 12, tzinfo=timezone.utc))


def test_incomplete_scan_beyond_tolerance_aborts(monkeypatch):
    with pytest.raises(whales.ScanIncomplete, match="incomplete tickers"):
        _collect(monkeypatch, _FailingClient({"AAA"}), ["AAA", "BBB"])  # 1 of 2 > 1% tolerance


def test_incomplete_within_tolerance_is_listed_and_dropped(monkeypatch):
    tickers = [f"T{i:03d}" for i in range(200)]  # 1% of 200 = 2 allowed
    summary, trades = _collect(monkeypatch, _FailingClient({"T000"}), tickers)
    assert summary["metadata"]["incomplete_tickers"] == ["T000"]
    assert "T000" not in trades["by_ticker"] and "T001" in trades["by_ticker"]


def test_deadline_abort(monkeypatch):
    with pytest.raises(whales.ScanIncomplete, match="deadline"):
        _collect(monkeypatch, _FailingClient(set(), deadline=0.0), ["AAA"])


def test_complete_scan_with_no_whales_still_publishes(monkeypatch):
    class Quiet(_FailingClient):
        def get_option_trades(self, symbols, start, end):
            return {}
    summary, _ = _collect(monkeypatch, Quiet(set()), ["AAA"])
    assert summary["metadata"]["total_whale_trades"] == 0
    assert summary["overall_sentiment"]["call_put_ratio"] is None


def test_main_writes_nothing_when_incomplete(monkeypatch, tmp_path):
    import sys as _sys
    config = whales.load_config()
    config["api_keys"] = {"api_key_env": "TEST_WHALES_KEY", "api_secret_env": "TEST_WHALES_SECRET"}
    monkeypatch.setattr(whales, "load_config", lambda: config)
    monkeypatch.setenv("TEST_WHALES_KEY", "k")
    monkeypatch.setenv("TEST_WHALES_SECRET", "s")

    def incomplete(*a, **k):
        raise whales.ScanIncomplete("run deadline reached")

    monkeypatch.setattr(whales, "collect_options_whales", incomplete)
    monkeypatch.setattr(_sys, "argv", ["fetch_options_whales.py", "--tickers", "AAA", "--output-dir", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        whales.main()
    assert exc.value.code == 1
    assert list(tmp_path.iterdir()) == []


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


def test_exact_bounds_are_neutral_in_cents():
    # 0.1 + 0.2 style float sums must not tip an exact 1.25 or 0.8 ratio.
    calls = [{"type": "CALL", "premium": p} for p in (0.1, 0.2, 124.95)]  # 125.25
    puts = [{"type": "PUT", "premium": 100.2}]
    assert calculate_sentiment(calls + puts)["direction"] == "NEUTRAL"  # 125.25 / 100.20 = 1.25
    assert sentiment_direction(80.16, 100.2) == "NEUTRAL"  # exactly 0.8
    assert sentiment_direction(80.15, 100.2) == "BEARISH"
    assert sentiment_direction(125.26, 100.2) == "BULLISH"


def test_call_only_ticker():
    result = calculate_sentiment([{"type": "CALL", "premium": 250000}])
    assert result["direction"] == "BULLISH" and result["call_put_ratio"] is None
    assert calculate_sentiment([])["call_put_ratio"] is None
