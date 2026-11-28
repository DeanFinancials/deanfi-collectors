"""Stock whale collection end to end, through the real Alpaca client against a fake HTTP API."""

import copy
import importlib
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _import_collector():
    saved = {key: sys.modules.pop(key, None) for key in ("utils", "session_store")}
    sys.path.insert(0, str(REPO_ROOT / "stockwhales"))
    try:
        return importlib.import_module("stockwhales.fetch_stock_whales")
    finally:
        sys.path.remove(str(REPO_ROOT / "stockwhales"))
        for key, module in saved.items():
            sys.modules.pop(key, None)
            if module is not None:
                sys.modules[key] = module


whales = _import_collector()

SESSION = date(2026, 11, 27)  # early close: 1pm ET = 18:00 UTC
# Saturday morning: the Nov 27 session window (to 01:00 UTC Nov 28) is fully available.
NOW = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)


def ns(ts):
    """Nanoseconds since the epoch for an RFC-3339 UTC timestamp, keeping all digits."""
    head, _, frac = ts.rstrip("Z").partition(".")
    seconds = datetime.fromisoformat(head).replace(tzinfo=timezone.utc).timestamp()
    return int(seconds) * 10**9 + int((frac + "000000000")[:9])


def trade(i, shares, price, t, conditions=(" ",), x="D", **extra):
    return {"i": i, "s": shares, "p": price, "t": t, "x": x, "z": "A", "c": list(conditions), **extra}


class Response:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = str(body)

    def json(self):
        return self._body


class FakeAlpaca:
    """Serves /v2/stocks/{symbol}/trades (paginated) and /quotes like Alpaca, in nanoseconds."""

    def __init__(self, trades, quotes=None, fail=None, clock=None):
        self.trades = trades
        self.quotes = quotes or {}
        self.fail = fail  # (symbol, kind, params) -> HTTP status or None
        self.clock = clock  # [monotonic seconds], advanced one per request
        self.requests = []

    def kinds(self, kind):
        return [r for r in self.requests if r[1] == kind]

    def __call__(self, url, headers=None, params=None, timeout=None):
        symbol, kind = url.rsplit("/", 2)[-2:]
        params = dict(params)
        self.requests.append((symbol, kind, params))
        if self.clock is not None:
            self.clock[0] += 1
        status = self.fail(symbol, kind, params) if self.fail else None
        if status:
            return Response(status, {"message": "error"})
        start, end = ns(params["start"]), ns(params["end"])
        if kind == "trades":
            rows = sorted((t for t in self.trades.get(symbol, []) if start <= ns(t["t"]) < end), key=lambda t: ns(t["t"]))
            offset = int(params.get("page_token") or 0)
            limit = params["limit"]
            more = offset + limit < len(rows)
            return Response(200, {"trades": rows[offset:offset + limit], "symbol": symbol,
                                  "next_page_token": str(offset + limit) if more else None})
        rows = sorted((q for q in self.quotes.get(symbol, []) if start <= ns(q["t"]) <= end), key=lambda q: -ns(q["t"]))
        return Response(200, {"quotes": rows[:1], "symbol": symbol, "next_page_token": None})


TRADES = {
    "JPM": [
        trade(7, 4_000, 322.96, "2026-11-27T13:00:00.0Z", (" ", "T")),            # $1.29M premarket at the later close price -> quote (BUY)
        trade(1, 20_000, 322.0, "2026-11-27T15:00:00.123456789Z"),                  # $6.44M at the ask -> BUY
        trade(2, 858_809, 322.96, "2026-11-27T18:00:36.8Z", (" ", "6"), x="N"),    # closing auction (1pm early close)
        trade(8, 91, 322.90, "2026-11-27T18:00:30.0Z", (" ", "6"), x="T"),         # small closing print on another venue
        trade(3, 858_809, 322.96, "2026-11-27T21:00:00.0Z", (" ", "M"), x="N"),    # official close report
        trade(4, 2_000, 322.0, "2026-11-27T15:30:00.0Z"),                           # $644K, under $1M
        trade(5, 10_000, 322.96, "2026-11-27T21:30:00.0Z", (" ", "T")),            # $3.23M at the close, after hours
        trade(6, 5_000, 322.5, "2026-11-27T17:00:00.0Z", (" ", "Z")),              # $1.61M late report
        trade(9, 50_000, 320.0, "2026-11-27T16:00:00.0Z", u="canceled"),           # $16M, canceled
    ],
    "AAPL": [
        trade(9, 10_000, 358.0, "2026-11-27T16:00:00.0Z"),                          # $3.58M at the bid -> SELL
    ],
}
QUOTES = {
    # 100ns before the trade: inside the same microsecond, so only a nanosecond end finds it.
    "JPM": [{"t": "2026-11-27T15:00:00.123456689Z", "bp": 321.9, "ap": 322.0},
            {"t": "2026-11-27T12:59:59.0Z", "bp": 322.5, "ap": 322.96}],
    "AAPL": [{"t": "2026-11-27T15:59:59.5Z", "bp": 358.0, "ap": 358.1}],
}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_API_SECRET", "s")
    monkeypatch.setattr(whales.time, "sleep", lambda s: None)


def config(page_limit=2, **collection):
    cfg = whales.load_config()
    cfg["collection"]["page_limit"] = page_limit
    cfg["collection"].update(collection)
    return cfg


def run(monkeypatch, tmp_path, api, now=NOW, tickers=("JPM", "AAPL"), cfg=None):
    monkeypatch.setattr(whales.requests, "get", api)
    store = whales.SessionStore(tmp_path)
    result = whales.collect_whale_trades(list(tickers), cfg or config(), store, now=now, verbose=False)
    return result, store


def by_value(trades):
    return [(t["value"], t["direction"], t["direction_basis"]) for t in sorted(trades, key=lambda t: -t["value"])]


def test_collect_labels_trades_and_leaves_unclassifiable_ones_unknown(env, monkeypatch, tmp_path):
    api = FakeAlpaca(TRADES, QUOTES)
    (all_trades, _, metadata), store = run(monkeypatch, tmp_path, api)

    assert by_value(all_trades["JPM"]) == [
        (6_440_000.0, "BUY", "quote"),
        (3_229_600.0, "UNKNOWN", "closing_price"),
        (1_612_500.0, "UNKNOWN", "late_report"),
        (1_291_840.0, "BUY", "quote"),  # premarket T at the same price is not a closing-price print
    ]
    assert by_value(all_trades["AAPL"]) == [(3_580_000.0, "SELL", "quote")]
    assert "_stored" not in all_trades["JPM"][0] and "_closing" not in all_trades["JPM"][0]
    # Only the three classifiable trades cost a quote request; the end keeps nanoseconds.
    quotes = api.kinds("quotes")
    assert len(quotes) == 3
    assert "2026-11-27T15:00:00.123456789Z" in [p["end"] for _, _, p in quotes]
    assert metadata["direction_unknown"] == {"closing_price": 1, "late_report": 1}
    assert metadata["direction_pending"] == 0

    # Real NYSE calendar: Thanksgiving (Nov 26) is skipped.
    assert [s["date"] for s in metadata["sessions"]] == ["2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-27"]
    assert all(s["complete"] and s["in_view"] for s in metadata["sessions"])
    assert metadata["trading_days"] == 5
    session = store.load(SESSION)
    assert session.tickers["JPM"].covered_through == "2026-11-28T01:00:00.000000Z"
    assert session.tickers["JPM"].closing_price == 322.96  # the auction, not the small print
    assert 9 not in [t["i"] for t in session.tickers["JPM"].trades]  # canceled print dropped


def test_second_run_reads_nothing_new_and_reuses_stored_directions(env, monkeypatch, tmp_path):
    run(monkeypatch, tmp_path, FakeAlpaca(TRADES, QUOTES))
    api = FakeAlpaca(TRADES, QUOTES)
    (all_trades, _, metadata), _ = run(monkeypatch, tmp_path, api)

    assert api.requests == []
    assert by_value(all_trades["JPM"])[0] == (6_440_000.0, "BUY", "quote")
    assert metadata["total_raw_trades_scanned"] == 0


def test_rejected_continuation_page_keeps_the_cursor_and_resumes(env, monkeypatch, tmp_path):
    # Page size 2: JPM's Nov 27 trades span five pages; the second page's token is rejected.
    def fail(symbol, kind, params):
        if symbol == "JPM" and kind == "trades" and params.get("page_token") == "2":
            return 422
        if symbol == "GONE":
            return 422  # first page rejected: a symbol Alpaca does not know is read
    (all_trades, _, metadata), store = run(monkeypatch, tmp_path, FakeAlpaca(TRADES, QUOTES, fail=fail),
                                           tickers=("JPM", "AAPL", "GONE"))
    session = store.load(SESSION)
    assert session.tickers["JPM"].covered_through == "2026-11-27T15:00:00.123456789Z"  # last trade of page 1
    assert session.tickers["GONE"].covered_through == "2026-11-28T01:00:00.000000Z"
    assert metadata["tickers_skipped"] == 1
    assert not metadata["sessions"][-1]["complete"]

    (all_trades, _, metadata), store = run(monkeypatch, tmp_path, FakeAlpaca(TRADES, QUOTES), tickers=("JPM", "AAPL", "GONE"))
    assert store.load(SESSION).is_complete(["JPM", "AAPL", "GONE"])
    assert [v for v, _, _ in by_value(all_trades["JPM"])] == [6_440_000.0, 3_229_600.0, 1_612_500.0, 1_291_840.0]


def test_deadline_cut_then_resume(env, monkeypatch, tmp_path):
    clock = [0.0]
    monkeypatch.setattr(whales.time, "monotonic", lambda: clock[0])
    api = FakeAlpaca(TRADES, QUOTES, clock=clock)
    monkeypatch.setattr(whales.requests, "get", api)
    client = whales.AlpacaStockClient("k", "s", whales.RateLimiter(1000))
    session = whales.SessionFile(SESSION)
    available = datetime(2026, 11, 28, 2, 0, tzinfo=timezone.utc)

    # Past the deadline: nothing is requested and the ticker is not finished.
    result = whales.scan_ticker(client, "JPM", session, available, 0.0, config())
    assert (api.requests, result["requested"], result["finished"], result["cursor"]) == ([], False, False, None)

    # The deadline passes after the first page: the cursor stops there.
    result = whales.scan_ticker(client, "JPM", session, available, clock[0] + 1, config())
    assert len(api.requests) == 1 and not result["finished"] and not result["error"]
    ticker = session.ticker("JPM")
    ticker.add_trades(result["candidates"], 20)
    ticker.covered_through = result["cursor"]
    assert ticker.covered_through == "2026-11-27T15:00:00.123456789Z"

    result = whales.scan_ticker(client, "JPM", session, available, clock[0] + 100, config())
    assert result["finished"]
    ticker.add_trades(result["candidates"], 20)
    assert sorted(t["i"] for t in ticker.trades) == [1, 5, 6, 7]  # overlap at the cursor deduped


def test_budget_spent_counts_untouched_tickers_as_cut(env, monkeypatch, tmp_path):
    api = FakeAlpaca(TRADES, QUOTES)
    (all_trades, _, metadata), _ = run(monkeypatch, tmp_path, api, cfg=config(scan_budget_minutes=0))
    assert api.kinds("trades") == []
    assert metadata["tickers_cut_by_budget"] == 2
    assert all_trades == {} and metadata["trading_days"] == 0


def test_rate_limit_retries_are_bounded_and_respect_the_deadline(env, monkeypatch):
    sleeps = []
    monkeypatch.setattr(whales.time, "sleep", sleeps.append)
    api = FakeAlpaca({}, fail=lambda *a: 429)
    monkeypatch.setattr(whales.requests, "get", api)
    client = whales.AlpacaStockClient("k", "s", whales.RateLimiter(1000))
    assert client._request("/v2/stocks/JPM/quotes", {"start": "2026-11-27T15:00:00Z", "end": "2026-11-27T15:00:01Z"}) is None
    assert sleeps == [5, 10, 20, 40] and len(api.requests) == 5

    sleeps.clear()
    api.requests.clear()
    assert client._request("/v2/stocks/JPM/quotes", {"start": "2026-11-27T15:00:00Z", "end": "2026-11-27T15:00:01Z"},
                           deadline=whales.time.monotonic() + 1) is None
    assert sleeps == [] and len(api.requests) == 1


def test_alpaca_outage_fails_the_run(env, monkeypatch, tmp_path):
    with pytest.raises(SystemExit):
        run(monkeypatch, tmp_path, FakeAlpaca(TRADES, QUOTES, fail=lambda *a: 500))


def test_closing_price_found_in_a_later_run_relabels_the_trade(env, monkeypatch, tmp_path):
    session_date = date(2026, 11, 24)  # regular close 21:00 UTC
    trades = {"JPM": [
        trade(1, 10_000, 317.1, "2026-11-24T21:00:30.0Z", (" ", "T")),           # $3.17M after the close
        trade(2, 1_452_421, 317.1, "2026-11-24T21:01:30.0Z", (" ", "6"), x="N"),  # auction print, read later
    ]}
    quotes = {"JPM": [{"t": "2026-11-24T21:00:29.0Z", "bp": 316.0, "ap": 317.1}]}

    # 21:17 UTC: SIP data reaches 21:01, so the trade is read but not the auction print.
    first = datetime(2026, 11, 24, 21, 17, tzinfo=timezone.utc)
    api = FakeAlpaca(trades, quotes)
    (all_trades, _, metadata), store = run(monkeypatch, tmp_path, api, now=first, tickers=("JPM",))
    assert by_value(all_trades["JPM"]) == [(3_171_000.0, "UNKNOWN", None)]
    assert metadata["direction_pending"] == 1 and api.kinds("quotes") == []

    # Even a label cached from a quote (an older run) is replaced once the auction is read.
    session = store.load(session_date)
    session.tickers["JPM"].trades[0].update({"dir": "BUY", "conf": 95, "basis": "quote"})
    store.save(session)
    api = FakeAlpaca(trades, quotes)
    (all_trades, _, metadata), store = run(monkeypatch, tmp_path, api, now=datetime(2026, 11, 24, 21, 40, tzinfo=timezone.utc),
                                           tickers=("JPM",))
    assert by_value(all_trades["JPM"]) == [(3_171_000.0, "UNKNOWN", "closing_price")]
    assert metadata["direction_pending"] == 0 and api.kinds("quotes") == []
    assert store.load(session_date).tickers["JPM"].closing_price == 317.1


def test_empty_view_keeps_the_full_summary_shape():
    cfg = whales.load_config()
    record = {"ticker": "JPM", "timestamp": "2026-11-27T15:00:00Z", "price": 322.0, "shares": 20_000,
              "value": 6_440_000.0, "exchange": "D", "is_dark_pool": True, "tape": "A", "direction": "BUY",
              "direction_confidence": 95, "direction_basis": "quote", "tier": "whale", "tier_label": "Whale"}
    full = whales.build_summary_json({"JPM": [record]}, {}, cfg)
    empty = whales.build_summary_json({}, {}, cfg)
    assert set(empty) == set(full)
    for key in ("overall_sentiment", "dark_pool_sentiment", "lit_exchange_sentiment"):
        assert set(empty[key]) == set(full[key])
