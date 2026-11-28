"""Stock whale collection end to end against a fake Alpaca client."""

import importlib
import sys
from datetime import date, datetime, timezone
from pathlib import Path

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

SESSION = date(2026, 11, 27)
# Saturday morning: the Nov 27 session window (to 01:00 UTC Nov 28) is fully available.
NOW = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)


def trade(i, shares, price, t, conditions=(" ",), x="D"):
    return {"i": i, "s": shares, "p": price, "t": t, "x": x, "z": "A", "c": list(conditions)}


TRADES = {
    "JPM": [
        trade(1, 20_000, 322.0, "2026-11-27T15:00:00.1Z"),                         # $6.44M at the ask -> BUY
        trade(2, 858_809, 322.96, "2026-11-27T18:00:36.8Z", ("6",), x="N"),       # closing auction
        trade(3, 858_809, 322.96, "2026-11-27T21:00:00.0Z", ("M",), x="N"),       # official close report
        trade(4, 2_000, 322.0, "2026-11-27T15:30:00.0Z"),                         # $644K, under $1M
        trade(5, 10_000, 322.96, "2026-11-27T21:30:00.0Z", (" ", "T")),           # $3.23M at the close, after hours
        trade(6, 5_000, 322.5, "2026-11-27T19:00:00.0Z", (" ", "Z")),             # $1.61M late report
    ],
    "AAPL": [
        trade(9, 10_000, 358.0, "2026-11-27T16:00:00.0Z"),                        # $3.58M at the bid -> SELL
    ],
}
QUOTES = {
    "2026-11-27T15:00:00.1Z": {"bp": 321.9, "ap": 322.0},
    "2026-11-27T16:00:00.0Z": {"bp": 358.0, "ap": 358.1},
}


class FakeClient:
    def __init__(self, *args, **kwargs):
        self.trade_requests = []
        self.quote_requests = 0

    def iter_trade_pages(self, symbol, start, end, page_limit=10000):
        self.trade_requests.append((symbol, start, end))
        rows = [t for t in TRADES.get(symbol, []) if start <= whales.parse_ts(t["t"]) < end]
        # Two pages, to exercise pagination.
        yield rows[:2], True
        yield rows[2:], True

    def get_quote_at(self, symbol, timestamp, lookback_seconds=10):
        self.quote_requests += 1
        key = timestamp.strftime("%Y-%m-%dT%H:%M:%S.") + str(timestamp.microsecond // 100000) + "Z"
        return QUOTES.get(key), True


def run(monkeypatch, tmp_path, client):
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_API_SECRET", "s")
    monkeypatch.setattr(whales, "AlpacaStockClient", lambda *a, **k: client)
    monkeypatch.setattr(whales, "get_nyse_trading_days", lambda start, end: [datetime(2026, 11, d) for d in (20, 23, 24, 25, 27)])
    config = whales.load_config()
    store = whales.SessionStore(tmp_path)
    return whales.collect_whale_trades(["JPM", "AAPL"], config, store, now=NOW, verbose=False), store


def test_collect_excludes_auction_prints_and_classifies_against_quotes(monkeypatch, tmp_path):
    client = FakeClient()
    (all_trades, _, metadata), store = run(monkeypatch, tmp_path, client)

    jpm = sorted(all_trades["JPM"], key=lambda t: -t["value"])
    assert [(t["value"], t["direction"], t["direction_basis"]) for t in jpm] == [
        (6_440_000.0, "BUY", "quote"),
        (3_229_600.0, "UNKNOWN", "closing_price"),
        (1_612_500.0, "UNKNOWN", "late_report"),
    ]
    assert [(t["value"], t["direction"]) for t in all_trades["AAPL"]] == [(3_580_000.0, "SELL")]
    assert "_stored" not in jpm[0] and "_closing_price" not in jpm[0]
    # Only the two classifiable trades cost a quote request.
    assert client.quote_requests == 2
    assert metadata["direction_unknown"] == {"closing_price": 1, "late_report": 1}

    # All five sessions were read to the end (the older ones had no qualifying trades).
    assert metadata["lookback_start"] == "2026-11-20"
    assert metadata["lookback_end"] == "2026-11-27"
    assert metadata["trading_days"] == 5
    assert all(s["complete"] and s["in_view"] for s in metadata["sessions"])
    assert metadata["direction_pending"] == 0

    # Every older session was read too (empty here), each from its window start.
    assert {s for s, _, _ in client.trade_requests} == {"JPM", "AAPL"}
    session = store.load(SESSION)
    assert session.tickers["JPM"].covered_through == "2026-11-28T01:00:00.000000Z"
    assert session.tickers["JPM"].trades[0]["dir"] == "BUY"
    assert session.tickers["JPM"].closing_price == 322.96


def test_second_run_reads_nothing_new_and_reuses_stored_directions(monkeypatch, tmp_path):
    run(monkeypatch, tmp_path, FakeClient())
    client = FakeClient()
    (all_trades, _, metadata), _ = run(monkeypatch, tmp_path, client)

    assert client.trade_requests == []
    assert client.quote_requests == 0
    assert max(all_trades["JPM"], key=lambda t: t["value"])["direction"] == "BUY"
    assert metadata["total_raw_trades_scanned"] == 0


def test_partly_read_older_sessions_stay_out_of_the_view(monkeypatch, tmp_path):
    # A budget cut leaves every session but the newest unread.
    class OneSessionClient(FakeClient):
        def iter_trade_pages(self, symbol, start, end, page_limit=10000):
            if start.date() < SESSION:
                yield [], False  # request error: cursor stays put
                return
            yield from super().iter_trade_pages(symbol, start, end, page_limit)

    (all_trades, _, metadata), _ = run(monkeypatch, tmp_path, OneSessionClient())
    assert metadata["lookback_start"] == "2026-11-27"
    assert metadata["trading_days"] == 1
    assert [s["date"] for s in metadata["sessions"] if s["in_view"]] == ["2026-11-27"]
    assert metadata["tickers_skipped"] == 2
    assert max(all_trades["JPM"], key=lambda t: t["value"])["direction"] == "BUY"
