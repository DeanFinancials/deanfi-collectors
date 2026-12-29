"""Share counts from outside ETFIQ, for funds ETFIQ has not caught up on.

A flow is ETFIQ's own arithmetic (https://etfiq.com/methodology/flows): the change
in shares outstanding between two sessions, times the earlier session's NAV, dated
to the later one. Any source that publishes dated counts can therefore stand in.

- StateStreetSource: State Street's daily NAV history workbook, one per fund. Used
  with State Street's permission. The counts, NAVs and net assets are read to work
  out flows and are never stored or published.
- YahooSource: any fund, but only if Yahoo returns dated share counts. In Dec 2026 it
  returned none for ETFs, and its net assets field is the last month-end value, so it
  is refused as stale rather than used.

A source says what it has; fetch_etf_fund_flows.py decides whether that is current
and whether it agrees with ETFIQ.
"""
from __future__ import annotations

import io
import math
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional

import requests

# ETFIQ holds a one-day flow of 90% or more of net assets back for review; so do we.
HELD_FLOW_SHARE = 0.9
# A NAV move this large in a day is a split, not a market move: the count changed with no flow.
SPLIT_NAV_RATIO = 1.35


class SourceUnavailable(Exception):
    """The source could not be read, or has nothing usable for this fund."""


@dataclass(frozen=True)
class Count:
    """One session's published figures for a fund. assets is None where the source has none."""

    d: str
    nav: float
    shares: float
    assets: Optional[float] = None


def flows_from_counts(counts: List[Count], sessions: List[str]) -> Dict[str, int]:
    """Flow per session, only where the session before it also has a count.

    sessions are consecutive NYSE sessions: a gap in the counts gives no flow for the
    session after it, never a several-day change dated to one day.
    """
    by_day = {c.d: c for c in counts}
    out: Dict[str, int] = {}
    for prev, d in zip(sessions, sessions[1:]):
        a, b = by_day.get(prev), by_day.get(d)
        if a is None or b is None:
            continue
        ratio = b.nav / a.nav
        flow = (b.shares - a.shares) * a.nav
        if not 1 / SPLIT_NAV_RATIO < ratio < SPLIT_NAV_RATIO or abs(flow) >= HELD_FLOW_SHARE * a.shares * a.nav:
            continue
        out[d] = round(flow)
    return out


class StateStreetSource:
    """State Street's `navhist-us-en-<ticker>.xlsx`: date, NAV, shares outstanding, total net assets."""

    name = "State Street"
    issuer = "State Street"  # ETFIQ's name for the issuer whose funds this covers
    url = "https://www.ssga.com/us/en/intermediary/fund-finder"
    HEADER = ["Date", "NAV", "Shares Outstanding", "Total Net Assets"]

    def __init__(self, base_url: str, user_agent: str, min_interval: float = 0.5, timeout: float = 30,
                 retry_wait: float = 10, max_rows: int = 60, sleep: Callable[[float], None] = time.sleep):
        self.base_url = base_url.rstrip("/")
        self.headers = {"User-Agent": user_agent}
        self.min_interval, self.timeout, self.retry_wait = min_interval, timeout, retry_wait
        self.max_rows, self.sleep = max_rows, sleep
        self.requests = 0
        self.fund_names: Dict[str, str] = {}
        self._last: Optional[float] = None

    def covers(self, issuer: Optional[str]) -> bool:
        return issuer == self.issuer

    def _get(self, url: str) -> bytes:
        for attempt in (1, 2):
            if self._last is not None:
                self.sleep(max(0.0, self.min_interval - (time.monotonic() - self._last)))
            self._last = time.monotonic()
            self.requests += 1
            try:
                resp = requests.get(url, headers=self.headers, timeout=self.timeout)
            except requests.RequestException as e:
                err = type(e).__name__
            else:
                if resp.status_code == 200:
                    return resp.content
                err = f"HTTP {resp.status_code}"
                if resp.status_code < 500:
                    break
            if attempt == 1:
                self.sleep(self.retry_wait)
        raise SourceUnavailable(f"{url}: {err}")

    def counts(self, ticker: str) -> List[Count]:
        """The newest max_rows sessions, oldest first."""
        url = f"{self.base_url}/navhist-us-en-{ticker.lower()}.xlsx"
        return self.parse(self._get(url), ticker)

    def parse(self, content: bytes, ticker: str) -> List[Count]:
        from openpyxl import load_workbook

        if not content.startswith(b"PK"):
            raise SourceUnavailable(f"{ticker}: not a workbook")
        try:
            rows = load_workbook(io.BytesIO(content), read_only=True, data_only=True).active.iter_rows(
                values_only=True, max_row=self.max_rows + 10)
            rows = [list(r) for r in rows]
        except Exception as e:  # a damaged or restructured workbook
            raise SourceUnavailable(f"{ticker}: unreadable workbook ({type(e).__name__})") from e
        label = {str(r[0]).strip().rstrip(":"): r[1] for r in rows[:5] if len(r) > 1 and r[0]}
        symbol = re.sub(r"[^A-Z]", "", str(label.get("Ticker Symbol") or "").upper())
        if symbol != ticker.upper():
            raise SourceUnavailable(f"{ticker}: the workbook is for {symbol or 'an unnamed fund'}")
        head = next((i for i, r in enumerate(rows) if [str(c).strip() for c in r[:4]] == self.HEADER), None)
        if head is None:
            raise SourceUnavailable(f"{ticker}: columns are not {self.HEADER}")
        out = []
        for r in rows[head + 1:]:
            d = _day(r[0])
            if d is None:
                break  # the notes under the table
            nav, shares, assets = (_number(c) for c in r[1:4])
            if not nav or not shares or not assets:
                continue
            if abs(nav * shares / assets - 1) > 0.01:
                raise SourceUnavailable(f"{ticker}: NAV times shares is not net assets on {d}")
            out.append(Count(d, nav, shares, assets))
        if not out:
            raise SourceUnavailable(f"{ticker}: no dated rows")
        self.fund_names[ticker] = re.sub(r"\s+", " ", re.sub("[®™]", "", str(label.get("Fund Name") or ""))).strip()
        return sorted(out, key=lambda c: c.d)


class YahooSource:
    """Yahoo Finance's dated share-count series, valued at the closing price (Yahoo has no NAV history)."""

    name = "Yahoo Finance"
    url = "https://finance.yahoo.com/"

    def __init__(self, ticker_factory: Optional[Callable] = None):
        self._factory = ticker_factory

    def covers(self, issuer: Optional[str]) -> bool:
        return True

    def _ticker(self, ticker: str):
        if self._factory:
            return self._factory(ticker)
        import yfinance as yf

        from shared.yf_session import make_session
        session = make_session()
        return yf.Ticker(ticker, session=session) if session else yf.Ticker(ticker)

    def snapshot(self, ticker: str) -> dict:
        """Yahoo's undated current fields: only for the source check, never for a flow."""
        try:
            info = self._ticker(ticker).info or {}
        except Exception as e:
            raise SourceUnavailable(f"{ticker}: {type(e).__name__}") from e
        return {k: _number(info.get(k)) for k in ("navPrice", "totalAssets", "sharesOutstanding")}

    def counts(self, ticker: str) -> List[Count]:
        start = (date.today() - timedelta(days=90)).isoformat()
        try:
            t = self._ticker(ticker)
            shares = t.get_shares_full(start=start)
            if shares is None or not len(shares):
                raise SourceUnavailable(f"{ticker}: no dated share counts (its net assets are month-end only)")
            closes = t.history(start=start, auto_adjust=False)["Close"]
        except SourceUnavailable:
            raise
        except Exception as e:
            raise SourceUnavailable(f"{ticker}: {type(e).__name__}") from e
        price = {i.date().isoformat(): float(v) for i, v in closes.items()}
        by_day = {i.date().isoformat(): float(v) for i, v in shares.items()}  # the last count of each day
        out = [Count(d, price[d], n) for d, n in sorted(by_day.items()) if price.get(d) and n > 0]
        if not out:
            raise SourceUnavailable(f"{ticker}: no share count on a day with a price")
        return out


def _number(x) -> Optional[float]:
    try:
        v = float(str(x).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _day(x) -> Optional[str]:
    if isinstance(x, datetime):
        return x.date().isoformat()
    try:
        return datetime.strptime(str(x).strip(), "%d-%b-%Y").date().isoformat()
    except ValueError:
        return None
