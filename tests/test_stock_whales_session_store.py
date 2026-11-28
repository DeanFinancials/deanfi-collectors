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

    # A cursor at the window end is not completion: the end is inclusive and is read again.
    late = datetime(2026, 11, 28, 3, 0, tzinfo=timezone.utc)
    window_end = datetime(2026, 11, 28, 1, 0, tzinfo=timezone.utc)
    session.ticker("AAPL").covered_through = "2026-11-28T01:00:00.000000Z"
    assert store_mod.fetch_window(session, "AAPL", late) == (window_end, window_end)
    assert not session.is_complete(["AAPL"])
    # Caught up to the available data (not the window end): nothing to read yet.
    session.ticker("AAPL").covered_through = "2026-11-27T17:00:00.000000Z"
    assert store_mod.fetch_window(session, "AAPL", noon) is None

    session.ticker("AAPL").complete = True
    assert store_mod.fetch_window(session, "AAPL", late) is None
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
    session.ticker("AAPL").note_closing_print(raw(8, 300_000, 278.5, conditions=(" ", "6")))
    store.save(session)
    store.save(store_mod.SessionFile(date(2026, 11, 10)))

    loaded = store.load(date(2026, 11, 27))
    assert loaded.tickers["AAPL"].trades[0]["i"] == 7
    assert loaded.tickers["AAPL"].covered_through == "2026-11-27T20:00:00.000000Z"
    assert loaded.tickers["AAPL"].closing_price == 278.5
    assert loaded.tickers["AAPL"].complete is False

    removed = store.prune([date(2026, 11, 27)])
    assert [p.name for p in removed] == ["2026-11-10.json"]
    assert store.load(date(2026, 11, 30)).tickers == {}


def test_largest_closing_print_is_the_closing_auction():
    # KEYS Nov 24: a 91-share closing print on Cboe EDGX before the 292,190-share NYSE auction.
    ts = store_mod.TickerSession()
    assert ts.closing_price is None
    ts.note_closing_print(raw(1, 91, 272.24, conditions=(" ", "6", "X"), x="T"))
    ts.note_closing_print(raw(2, 292_190, 272.22, conditions=(" ", "6"), x="N"))
    ts.note_closing_print(raw(3, 100, 272.18, conditions=(" ", "6"), x="P"))
    ts.note_closing_print(None)
    assert ts.closing_price == 272.22
    assert store_mod.is_closing_print(raw(2, conditions=(" ", "6")))
    assert not store_mod.is_closing_print(raw(2, conditions=(" ", "M")))


def test_unclassifiable_reason():
    close = 317.1
    regular_close = datetime(2026, 11, 24, 21, 0, tzinfo=timezone.utc)
    after = "2026-11-24T21:24:40.213993971Z"
    # JPM Nov 24: after-hours dark prints at the 317.10 closing auction price.
    for code in ("T", "U"):
        trade = raw(1, price=317.1, conditions=(" ", code), t=after)
        assert store_mod.unclassifiable_reason(trade, close, regular_close) == "closing_price"
    # Late reports: the timestamp is the report time, not the execution time.
    for code in ("Z", "U", "L"):
        trade = raw(1, price=316.0, conditions=(" ", code), t=after)
        assert store_mod.unclassifiable_reason(trade, close, regular_close) == "late_report"
        assert store_mod.unclassifiable_reason(trade, None, None) == "late_report"
    # Classifiable: an after-hours trade away from the close, a regular-hours trade at the
    # close price, a premarket Form T trade at the close price, and an unknown close.
    assert store_mod.unclassifiable_reason(raw(1, price=318.0, conditions=(" ", "T"), t=after), close, regular_close) is None
    assert store_mod.unclassifiable_reason(raw(1, price=317.1, conditions=(" ", "F"), t=after), close, regular_close) is None
    premarket = raw(1, price=317.1, conditions=(" ", "T"), t="2026-11-24T12:00:00Z")
    assert store_mod.unclassifiable_reason(premarket, close, regular_close) is None
    assert store_mod.unclassifiable_reason(raw(1, price=317.1, conditions=(" ", "T"), t=after), None, regular_close) is None


def test_canceled_and_corrected_trades():
    # Alpaca flags the original row: {"u": "canceled"} (seen live on JPM, KEYS and A, Nov 24).
    canceled = dict(raw(1), u="canceled")
    assert not store_mod.is_countable_trade(canceled)
    assert not store_mod.is_countable_trade(dict(raw(1), u="incorrect"))
    assert store_mod.is_countable_trade(dict(raw(1), u="corrected"))

    ts = store_mod.TickerSession()
    ts.note_closing_print(dict(raw(5, 900_000, conditions=(" ", "6")), u="canceled"))
    assert ts.closing_price is None
    # A canceled auction print falls back to the next largest closing print.
    ts.note_closing_print(raw(6, 900_000, price=317.1, conditions=(" ", "6"), x="N"))
    ts.note_closing_print(raw(7, 100, price=317.2, conditions=(" ", "6"), x="P"))
    assert ts.closing_price == 317.1
    ts.remove_trades([("N", 6)])
    assert ts.closing_price == 317.2
    ts.closes = []

    ts.add_trades([store_mod.compact_trade(raw(1), 1_000_000), store_mod.compact_trade(raw(2), 2_000_000)], keep=5)
    ts.remove_trades([("D", 1)])
    assert [t["i"] for t in ts.trades] == [2]

    corrected = store_mod.compact_trade(dict(raw(2, price=101.0), u="corrected"), 2_020_000)
    ts.add_trades([corrected], keep=5)
    assert [(t["i"], t["v"], t.get("u")) for t in ts.trades] == [(2, 2_020_000, "corrected")]


def test_shift_ts_keeps_nanoseconds():
    assert store_mod.shift_ts("2026-11-27T15:00:00.123456789Z", -10) == "2026-11-27T14:59:50.123456789Z"
    assert store_mod.shift_ts("2026-11-28T00:00:05Z", -10) == "2026-11-27T23:59:55Z"
