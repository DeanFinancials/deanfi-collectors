"""Stock whale session store: trade filters, dedupe, cursors and session windows."""

import importlib
import sys
from datetime import date, datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _import(name):
    # Collector directories share module names such as `utils`, so import against
    # stockwhales/ and restore whatever was there.
    saved = {key: sys.modules.pop(key, None) for key in ("utils", "session_store")}
    sys.path.insert(0, str(REPO_ROOT / "stockwhales"))
    try:
        return importlib.import_module(name)
    finally:
        sys.path.remove(str(REPO_ROOT / "stockwhales"))
        for key, module in saved.items():
            sys.modules.pop(key, None)
            if module is not None:
                sys.modules[key] = module


store_mod = _import("stockwhales.session_store")


def raw(i, value_shares=10_000, price=100.0, conditions=(" ",), x="D", t="2026-11-27T15:00:00.123456789Z"):
    return {"i": i, "s": value_shares, "p": price, "x": x, "z": "C", "c": list(conditions), "t": t}


def test_auction_and_official_close_prints_are_not_countable():
    # JPM's Nov 27 closing print appeared five times as auction and official-close reports.
    for code in ("6", "M", "O", "Q", "5", "9"):
        assert not store_mod.is_countable_trade(raw(1, conditions=(" ", code)))
    for code in ("W", "4", "7", "V", "X"):
        assert not store_mod.is_countable_trade(raw(1, conditions=(code,)))
    assert store_mod.is_countable_trade(raw(1, conditions=(" ",)))
    assert store_mod.is_countable_trade(raw(1, conditions=("@", "F")))
    assert store_mod.is_countable_trade(raw(1, conditions=("T",)))  # extended hours
    assert store_mod.is_countable_trade({"i": 1, "s": 1, "p": 1})  # no conditions


def test_add_trades_dedupes_by_exchange_and_id_and_keeps_the_largest():
    ts = store_mod.TickerSession()
    a = store_mod.compact_trade(raw(1), 1_000_000)
    a["dir"] = "BUY"
    ts.add_trades([a], keep=2)
    ts.add_trades([
        store_mod.compact_trade(raw(1), 1_000_000),          # same trade read again after a resume
        store_mod.compact_trade(raw(1, x="N"), 3_000_000),   # same id on another exchange is another trade
        store_mod.compact_trade(raw(2), 2_000_000),
    ], keep=2)
    assert [(t["x"], t["i"], t["v"]) for t in ts.trades] == [("N", 1, 3_000_000), ("D", 2, 2_000_000)]

    ts = store_mod.TickerSession(trades=[a])
    ts.add_trades([store_mod.compact_trade(raw(1), 1_000_000)], keep=5)
    assert ts.trades[0]["dir"] == "BUY"  # the stored copy and its direction survive


def test_session_window_is_4am_to_8pm_new_york():
    start, end = store_mod.session_window(date(2026, 11, 27))  # EST
    assert start == datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 11, 28, 1, 0, tzinfo=timezone.utc)
    start, _ = store_mod.session_window(date(2026, 7, 1))  # EDT
    assert start == datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)


def test_fetch_window_resumes_at_the_cursor_and_stops_at_available_data():
    session = store_mod.SessionFile(date(2026, 11, 27))
    noon = datetime(2026, 11, 27, 17, 0, tzinfo=timezone.utc)
    assert store_mod.fetch_window(session, "AAPL", noon) == (datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc), noon)

    session.ticker("AAPL").covered_through = "2026-11-27T16:00:00.000000Z"
    start, end = store_mod.fetch_window(session, "AAPL", noon)
    assert (start, end) == (datetime(2026, 11, 27, 16, 0, tzinfo=timezone.utc), noon)

    session.ticker("AAPL").covered_through = "2026-11-28T01:00:00.000000Z"
    assert store_mod.fetch_window(session, "AAPL", datetime(2026, 11, 28, 3, 0, tzinfo=timezone.utc)) is None
    assert session.is_complete(["AAPL"])
    assert not session.is_complete(["AAPL", "MSFT"])


def test_recent_sessions_skips_holidays_and_sessions_not_started():
    days = [date(2026, 11, d) for d in (20, 23, 24, 25, 27, 30)]
    saturday = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)
    assert store_mod.recent_sessions(days, saturday, 5) == [date(2026, 11, d) for d in (20, 23, 24, 25, 27)]
    monday_3am_et = datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc)
    assert store_mod.recent_sessions(days, monday_3am_et, 5)[-1] == date(2026, 11, 27)


def test_parse_ts_handles_nanoseconds():
    assert store_mod.parse_ts("2026-11-27T21:00:00.002076656Z") == datetime(2026, 11, 27, 21, 0, 0, 2076, tzinfo=timezone.utc)
    assert store_mod.parse_ts("2026-11-27T21:00:00Z") == datetime(2026, 11, 27, 21, 0, tzinfo=timezone.utc)


def test_store_round_trip_and_prune(tmp_path):
    store = store_mod.SessionStore(tmp_path)
    session = store_mod.SessionFile(date(2026, 11, 27))
    session.ticker("AAPL").add_trades([store_mod.compact_trade(raw(7), 5_000_000)], keep=20)
    session.ticker("AAPL").covered_through = "2026-11-27T20:00:00.000000Z"
    store.save(session)
    store.save(store_mod.SessionFile(date(2026, 11, 10)))

    loaded = store.load(date(2026, 11, 27))
    assert loaded.tickers["AAPL"].trades[0]["i"] == 7
    assert loaded.tickers["AAPL"].covered_through == "2026-11-27T20:00:00.000000Z"

    removed = store.prune([date(2026, 11, 27)])
    assert [p.name for p in removed] == ["2026-11-10.json"]
    assert store.load(date(2026, 11, 30)).tickers == {}
