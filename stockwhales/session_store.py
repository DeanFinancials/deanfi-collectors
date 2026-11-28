"""
Per-session store for stock whale trades.

Alpaca's Basic plan allows 200 requests/minute and SIP data only once it is 15 minutes
old, and its trades endpoint has no size filter, so one run cannot read a whole day of
trades for 500 tickers. Hourly runs instead read each ticker forward from a cursor and
keep that session's largest qualifying trades in one JSON file per NYSE session
(deanfi-data stock-whales/sessions/YYYY-MM-DD.json). The published 5-session view is
built from those files.
"""

import heapq
import json
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")

# Extended-hours day covered for each session, New York time.
SESSION_OPEN_ET = time(4, 0)
SESSION_CLOSE_ET = time(20, 0)

# Trade conditions that are not a single buyer or seller trading at the market
# (labels from Alpaca's market data FAQ condition table):
#   O, Q, 5, 6, M, 9  opening/reopening/closing auction prints and official open/close
#                     reports. The official reports repeat the auction print, and an
#                     auction cross has no aggressor side.
#   W, B              average price trade (B is "bunched" on tape C)
#   4                 derivatively priced
#   7, V              qualified contingent / contingent trade (legs of a combination)
#   P                 prior reference price
#   C, N, R           cash, next-day and seller settlement (negotiated terms)
#   H                 price variation trade
#   X                 cross trade
EXCLUDED_CONDITIONS = frozenset({"O", "Q", "5", "6", "M", "9", "W", "B", "4", "7", "V", "P", "C", "N", "R", "H", "X"})

# Closing prints ("Market Center Closing Trade" / "Closing Prints"). The largest one in a
# session is the listing market's closing auction.
CLOSING_PRINT_CONDITION = "6"

# Kept trades that no quote can classify (stored direction "basis"):
#   T, U after the regular close, at the closing auction price
#               trades done at the close (benchmark/guaranteed-close facilitation) and
#               reported after it. The auction set the price, not a bid or an offer.
#   Z, U, L     reported late (sold out of sequence, extended-hours sold out of sequence,
#               sold last). Alpaca gives only the report timestamp, so the quote at that
#               time is not the quote the trade executed against.
LATE_REPORT_CONDITIONS = frozenset({"Z", "U", "L"})
EXTENDED_HOURS_CONDITIONS = frozenset({"T", "U"})
UNCLASSIFIABLE_BASES = frozenset({"closing_price", "late_report"})

# Alpaca's trade update flag `u`: "canceled", or "incorrect" (replaced by a separate
# trade flagged "corrected", which is valid). A missing flag means the trade is valid.
INVALID_UPDATES = frozenset({"canceled", "incorrect"})


def is_invalidated(trade: Dict) -> bool:
    """True when Alpaca flags the trade as canceled or replaced by a correction."""
    return trade.get("u") in INVALID_UPDATES


def is_countable_trade(trade: Dict) -> bool:
    """True when a raw Alpaca trade is a valid ordinary trade at the market."""
    conditions = trade.get("c") or []
    if is_invalidated(trade):
        return False
    return not any(code.strip() in EXCLUDED_CONDITIONS for code in conditions if code)


def _codes(trade: Dict) -> set:
    return {code.strip() for code in trade.get("c") or [] if code and code.strip()}


def is_closing_print(trade: Dict) -> bool:
    return CLOSING_PRINT_CONDITION in _codes(trade)


def is_after_close_print(trade: Dict, regular_close: Optional[datetime]) -> bool:
    """An extended-hours print (T, U) after the session's regular close."""
    return (regular_close is not None and bool(_codes(trade) & EXTENDED_HOURS_CONDITIONS)
            and parse_ts(trade["t"]) >= regular_close)


def unclassifiable_reason(trade: Dict, closing_price: Optional[float],
                          regular_close: Optional[datetime]) -> Optional[str]:
    """Why a stored trade cannot be labelled buy/sell from a quote, or None when it can."""
    codes = _codes(trade)
    if closing_price is not None and is_after_close_print(trade, regular_close) and trade.get("p") == closing_price:
        return "closing_price"
    if codes & LATE_REPORT_CONDITIONS:
        return "late_report"
    return None


def session_window(session_date: date) -> tuple:
    """UTC start and end of a session's extended-hours day."""
    start = datetime.combine(session_date, SESSION_OPEN_ET, tzinfo=NEW_YORK)
    end = datetime.combine(session_date, SESSION_CLOSE_ET, tzinfo=NEW_YORK)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def parse_ts(value: str) -> datetime:
    """Parse an Alpaca RFC-3339 timestamp (nanosecond precision is truncated)."""
    text = value.replace("Z", "+00:00")
    if "." in text:
        head, rest = text.split(".", 1)
        frac = rest
        tz = ""
        for sep in ("+", "-"):
            if sep in rest:
                frac, tz = rest.split(sep, 1)
                tz = sep + tz
                break
        text = f"{head}.{frac[:6]}{tz}"
    return datetime.fromisoformat(text)


def format_ts(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def shift_ts(value: str, seconds: int) -> str:
    """An Alpaca UTC timestamp moved by whole seconds, keeping all its fractional digits."""
    head, _, frac = value.rstrip("Z").partition(".")
    moved = datetime.fromisoformat(head).replace(tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return moved.strftime("%Y-%m-%dT%H:%M:%S") + (f".{frac}" if frac else "") + "Z"


def compact_trade(trade: Dict, value: float) -> Dict:
    """The fields kept per stored trade (Alpaca keys, plus value)."""
    compact = {
        "i": trade.get("i"),
        "t": trade.get("t"),
        "p": trade.get("p"),
        "s": trade.get("s"),
        "x": trade.get("x", ""),
        "z": trade.get("z", ""),
        "c": trade.get("c") or [],
        "v": value,
    }
    if trade.get("u"):
        compact["u"] = trade["u"]
    return compact


def trade_key(trade: Dict) -> tuple:
    """Alpaca trade ids are unique per exchange."""
    return (trade.get("x", ""), trade.get("i"))


class TickerSession:
    """One ticker's cursor and largest qualifying trades for one session."""

    def __init__(self, covered_through: Optional[str] = None, trades: Optional[List[Dict]] = None,
                 closes: Optional[List[Dict]] = None, complete: bool = False):
        self.covered_through = covered_through
        self.trades = list(trades or [])
        # Every closing print read ({"i", "x", "p", "s", "t"}; a handful per session).
        # The largest is the closing auction; keeping all of them lets a cancel or
        # correction of the auction print fall back to the next one.
        self.closes = list(closes or [])
        # Set only when the last page up to the window end was read (no page token left).
        self.complete = complete

    def remove_trades(self, keys: Iterable[tuple]) -> None:
        """Drop stored trades and closing prints by (exchange, id): canceled or corrected rows."""
        drop = set(keys)
        if drop:
            self.trades = [t for t in self.trades if trade_key(t) not in drop]
            self.closes = [c for c in self.closes if trade_key(c) not in drop]

    def note_closing_print(self, trade: Optional[Dict]) -> None:
        """Record a closing print (the largest one is the listing market's auction)."""
        if trade and not is_invalidated(trade):
            self.remove_trades([trade_key(trade)])
            self.closes.append({k: trade.get(k) for k in ("i", "x", "p", "s", "t")})

    @property
    def closing_price(self) -> Optional[float]:
        if not self.closes:
            return None
        return max(self.closes, key=lambda c: c.get("s") or 0).get("p")

    def add_trades(self, candidates: Iterable[Dict], keep: int) -> None:
        """Merge candidates, drop duplicates by trade id, keep the `keep` largest by value."""
        merged = {trade_key(t): t for t in self.trades}
        for trade in candidates:
            key = trade_key(trade)
            if trade.get("u") == "corrected":
                merged[key] = trade  # a correction replaces what was stored
            else:
                # Keep the stored copy: it may already carry a direction lookup.
                merged.setdefault(key, trade)
        self.trades = heapq.nlargest(keep, merged.values(), key=lambda t: t.get("v", 0))

    def to_json(self) -> Dict:
        return {"covered_through": self.covered_through, "complete": self.complete,
                "closes": self.closes, "trades": self.trades}


class SessionFile:
    """All tickers for one NYSE session."""

    def __init__(self, session_date: date, tickers: Optional[Dict[str, TickerSession]] = None):
        self.session_date = session_date
        self.tickers = tickers or {}

    @property
    def window(self) -> tuple:
        return session_window(self.session_date)

    def ticker(self, symbol: str) -> TickerSession:
        if symbol not in self.tickers:
            self.tickers[symbol] = TickerSession()
        return self.tickers[symbol]

    def is_complete(self, symbols: Iterable[str]) -> bool:
        """Every symbol has been read through the end of the session window."""
        return all(self.tickers.get(symbol, TickerSession()).complete for symbol in symbols)

    def to_json(self) -> Dict:
        start, end = self.window
        return {
            "session_date": self.session_date.isoformat(),
            "window_start": format_ts(start),
            "window_end": format_ts(end),
            "tickers": {symbol: ts.to_json() for symbol, ts in sorted(self.tickers.items())},
        }

    @classmethod
    def from_json(cls, data: Dict) -> "SessionFile":
        tickers = {
            symbol: TickerSession(entry.get("covered_through"), entry.get("trades"), entry.get("closes"),
                                  bool(entry.get("complete")))
            for symbol, entry in (data.get("tickers") or {}).items()
        }
        return cls(date.fromisoformat(data["session_date"]), tickers)


class SessionStore:
    """Directory of session files."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)

    def path(self, session_date: date) -> Path:
        return self.directory / f"{session_date.isoformat()}.json"

    def load(self, session_date: date) -> SessionFile:
        path = self.path(session_date)
        if path.exists():
            return SessionFile.from_json(json.loads(path.read_text()))
        return SessionFile(session_date)

    def save(self, session: SessionFile) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        # Compact JSON: the file is committed to deanfi-data every hour.
        self.path(session.session_date).write_text(json.dumps(session.to_json(), separators=(",", ":")))

    def prune(self, keep_dates: Iterable[date]) -> List[Path]:
        """Delete session files for dates not in keep_dates."""
        keep = {d.isoformat() for d in keep_dates}
        removed = []
        if not self.directory.exists():
            return removed
        for path in self.directory.glob("*.json"):
            if path.stem not in keep:
                path.unlink()
                removed.append(path)
        return removed


def recent_sessions(trading_days: List[date], now: datetime, count: int) -> List[date]:
    """The last `count` NYSE sessions whose window has started by `now`."""
    started = [d for d in sorted(trading_days) if session_window(d)[0] <= now]
    return started[-count:]


def fetch_window(session: SessionFile, symbol: str, available_until: datetime) -> Optional[tuple]:
    """
    The (start, end) still to read for a symbol, both inclusive as in Alpaca's API, or None
    when the session is complete for it or nothing new is available yet.
    """
    window_start, window_end = session.window
    ticker = session.tickers.get(symbol, TickerSession())
    if ticker.complete:
        return None
    start = parse_ts(ticker.covered_through) if ticker.covered_through else window_start
    end = min(window_end, available_until)
    # start == end is still read when it is the window end: a failed page after a trade at
    # exactly the end leaves the cursor there without completing the session.
    if start > end or (start == end and end < window_end):
        return None
    return start, end
