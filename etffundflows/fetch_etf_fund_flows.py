#!/usr/bin/env python3
"""ETF fund flows from ETFIQ (etfiq.com).

Reads ETFIQ's nightly flow files and writes three outputs (README.md has the
schema and the methodology):

- etf_flows_latest.json: headline, categories and desks, rotation panels, top
  movers, signals, barometer and crypto box for the latest ETFIQ edition.
- daily/YYYY-MM-DD.json: a copy of that file per ETFIQ edition date.
- etf_flows_history.json: daily, weekly and monthly covered totals, plus each
  barometer fund's recent daily flows.

Licence (https://etfiq.com/license/): ETFIQ-computed numbers may be republished
with attribution. Issuer-published data (NAV, shares outstanding, stated net
assets) may not, so no such field is ever copied, and none is derived.

Request order keeps no-change runs to one request: daily/latest.json first; if
its asOf is not newer than the published file (--published), the run stops
without writing. Any fetch, parse or completeness failure exits 1 and writes
nothing.

Funds ETFIQ is late on are filled from State Street, then Yahoo Finance
(fallback_sources.py, fallback_fill.py). A fund still behind the edition after that
is left out of the outputs, and the run fails if it is one the config requires (SPY):
old figures are never published, labelled or not.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sys
import time
from decimal import Decimal, ROUND_HALF_UP
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fallback_fill import extend_fund_file, fill_fund, fill_issuer  # noqa: E402
from fallback_sources import SourceUnavailable, StateStreetSource, YahooSource  # noqa: E402
from shared.fetch_guard import assert_enough_succeeded  # noqa: E402

# Window keys, the same as ETFIQ's (methodology/flows): 1D is the flow date, 1W
# the last five trading days, 1M the trading days since the same date a month
# earlier. Each block states its sessions.
WINDOWS = ("1D", "1W", "1M")

# ETFIQ schemaVersion each file was built against. A change fails the run
# with a clear message instead of publishing a misread file.
# From these versions (Dec 24, 2026) ETFIQ's market, category, desk, segment and
# series totals leave round trips out of `flow` and name them in `roundTrips`; a
# single fund's `flow` still includes them, named in `heartbeat`.
EXPECTED_SCHEMA = {"daily/latest.json": 2, "aggregates.json": 4, "index.json": 4,
                   "series.json": 4, "funds": 4}

# schema_version of the files written here. 3: totals leave round trips out of flow_usd.
OUTPUT_SCHEMA_VERSION = 3

# Any output field name matching this is issuer-published data (or derived
# from it) and must never be stored. Checked on every payload before writing.
FORBIDDEN_KEY = re.compile(r"nav|net_?assets|start_?assets|shares|aum|flow_?assets", re.IGNORECASE)

# Minimum share of the index's daily-covered funds with an `ok` row for a run to publish.
MIN_OK_SHARE = 0.5
# ETFIQ's latest edition may trail the last completed NYSE session by its own
# lag (orders of D-1 dated D, published a session or two later). Beyond this
# many sessions the source is treated as frozen and the run fails.
MAX_SOURCE_LAG_SESSIONS = 3

DESK_LABELS = {
    "core": "Core", "leverage": "Leverage", "crypto": "Crypto", "themes": "Themes",
    "income": "Income", "buffer": "Buffer", "alternatives": "Alternatives",
}
CATEGORY_ORDER = ["Stocks", "Bonds", "Commodities", "Allocation"]
DESK_ORDER = ["core", "leverage", "crypto", "themes", "income", "buffer", "alternatives"]


class SourceError(Exception):
    """A fetch, parse or completeness failure: the run must exit non-zero and write nothing."""


# --------------------------------------------------------------------------- fetch


class EtfiqClient:
    """Polite JSON fetcher: one generic User-Agent, a minimum gap between requests."""

    def __init__(self, base_url: str, user_agent: str, min_interval: float = 1.1,
                 timeout: float = 30, retry_wait: float = 10,
                 sleep: Callable[[float], None] = time.sleep):
        self.base_url = base_url.rstrip("/")
        self.headers = {"User-Agent": user_agent, "Accept": "application/json"}
        self.min_interval = min_interval
        self.timeout = timeout
        self.retry_wait = retry_wait
        self.sleep = sleep
        self.requests = 0
        self._last = None

    def _wait(self) -> None:
        if self._last is not None:
            gap = time.monotonic() - self._last
            if gap < self.min_interval:
                self.sleep(self.min_interval - gap)

    def get_json(self, path: str) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        for attempt in (1, 2):
            self._wait()
            self._last = time.monotonic()
            self.requests += 1
            try:
                resp = requests.get(url, headers=self.headers, timeout=self.timeout)
            except requests.RequestException as e:
                err = f"{url}: {type(e).__name__}"
            else:
                if resp.status_code < 500:
                    if resp.status_code != 200:
                        raise SourceError(f"{url}: HTTP {resp.status_code}")
                    try:
                        return resp.json()
                    except ValueError as e:
                        raise SourceError(f"{url}: not JSON ({e})") from e
                err = f"{url}: HTTP {resp.status_code}"
            if attempt == 1:
                print(f"⚠️  {err}; retrying in {self.retry_wait}s", file=sys.stderr)
                self.sleep(self.retry_wait)
        raise SourceError(err)


# --------------------------------------------------------------------------- dates


def _nyse_sessions(start: date, end: date) -> List[str]:
    import pandas_market_calendars as mcal

    if end < start:
        return []
    return [d.date().isoformat() for d in
            mcal.get_calendar("NYSE").valid_days(start_date=start, end_date=end)]


def order_date_for(as_of: str) -> str:
    """The NYSE session before ETFIQ's flow date: the day the orders were struck.

    ETFIQ dates a flow by the share count it reads on day D, which holds the
    orders of the session before D (methodology §01).
    """
    d = date.fromisoformat(as_of)
    days = _nyse_sessions(d - timedelta(days=14), d - timedelta(days=1))
    if not days:
        raise SourceError(f"no NYSE session in the 14 days before {as_of}")
    return days[-1]


def last_completed_session(now: datetime) -> str:
    """The most recent NYSE session whose close (early closes included) is at or before now."""
    import pandas_market_calendars as mcal

    today = now.astimezone(timezone.utc).date()
    sched = mcal.get_calendar("NYSE").schedule(start_date=today - timedelta(days=14), end_date=today)
    done = [idx.date().isoformat() for idx, close in zip(sched.index, sched["market_close"])
            if close.to_pydatetime() <= now]
    if not done:
        raise SourceError(f"no completed NYSE session in the 14 days before {today}")
    return done[-1]


def sessions_after(prev: str, as_of: str) -> int:
    """NYSE sessions in (prev, as_of]: how far the published edition is behind."""
    return len(_nyse_sessions(date.fromisoformat(prev) + timedelta(days=1), date.fromisoformat(as_of)))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- helpers


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise SourceError(msg)


def _num(x: Any) -> bool:
    """A finite int or float (bool, NaN and infinity are not numbers here)."""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _source(cite: dict, as_of: str) -> dict:
    """The attribution block every output file carries."""
    return {
        "publisher": cite.get("publisher") or "ETFIQ",
        "url": cite.get("page"),
        "methodology_url": cite.get("methodology"),
        "license_url": cite.get("license"),
        "license_text": cite.get("license_text"),
        "cite_as": cite.get("cite_as"),
        "as_of": cite.get("as_of") or as_of,
    }


def _cite(cite: dict) -> dict:
    return {k: cite.get(k) for k in ("cite_as", "license_text", "fields_note", "class")}


def _span(spans: dict, key: str) -> dict:
    """from, to and session count of one ETFIQ window (aggregates.json `windows`)."""
    s = spans.get(key) or {}
    return {"from": s.get("from"), "to": s.get("to"), "sessions": s.get("days")}


def _window(e: Optional[dict], span: dict) -> Optional[dict]:
    """One group/total window from aggregates.json, licensed fields only. Missing stays None.

    flow leaves round trips out; roundTrips is the amount left out.
    """
    if not isinstance(e, dict):
        return None
    return {
        **span,
        "flow_usd": e.get("flow"),
        "round_trip_usd": e.get("roundTrips"),
        "funds_with_flow": e.get("withFlow"),
        "funds_complete": e.get("complete"),
        "funds_total": e.get("funds"),
        "coverage_assets_pct": e.get("flowAssetsPct"),
        "flow_pct": e.get("flowPct"),
    }


def _windows(entry: Optional[dict], spans: dict, keys: Iterable[str] = WINDOWS) -> Dict[str, Optional[dict]]:
    entry = entry if isinstance(entry, dict) else {}
    return {k: _window(entry.get(k), _span(spans, k)) for k in keys}


def _sum_or_none(values: Iterable[Optional[float]]) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return sum(vals) if vals else None


def _page(ticker: str) -> str:
    return f"https://etfiq.com/funds/{ticker.lower()}"


def assert_no_forbidden_keys(obj: Any, path: str = "$", ticker_maps: Iterable[str] = ()) -> None:
    """Raise if any field name in obj names issuer-published data (NAV, net assets, shares).

    Dicts at the paths in ticker_maps are keyed by ticker, so their own keys are
    symbols, not field names, and are not checked (their contents are).
    """
    ticker_maps = tuple(ticker_maps)
    if isinstance(obj, dict):
        for k, v in obj.items():
            if path not in ticker_maps and FORBIDDEN_KEY.search(str(k)):
                raise ValueError(f"licence: forbidden key {path}.{k}")
            assert_no_forbidden_keys(v, f"{path}.{k}", ticker_maps)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            assert_no_forbidden_keys(v, f"{path}[{i}]", ticker_maps)


def published_as_of(path: Optional[Path]) -> Optional[str]:
    """asOf of the file already published, or None when there is none (or it is unreadable)."""
    if not path or not path.exists():
        return None
    try:
        return json.loads(path.read_text()).get("meta", {}).get("as_of")
    except (ValueError, AttributeError):
        return None


# --------------------------------------------------------------------------- validation


def check_schema(name: str, doc: Any, expected: int) -> None:
    got = doc.get("schemaVersion") if isinstance(doc, dict) else None
    _require(got == expected, f"{name}: ETFIQ schemaVersion {got!r}, collector expects {expected}; "
                              "review the file layout and update EXPECTED_SCHEMA")


def validate_edition(latest: dict) -> None:
    _require(isinstance(latest, dict), "daily/latest.json: not an object")
    check_schema("daily/latest.json", latest, EXPECTED_SCHEMA["daily/latest.json"])
    as_of = latest.get("asOf")
    _require(isinstance(as_of, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", as_of or "") is not None,
             f"daily/latest.json: bad asOf {as_of!r}")
    funds = latest.get("funds")
    _require(isinstance(funds, list) and funds, "daily/latest.json: no fund rows")
    ok = sum(1 for f in funds if isinstance(f, dict) and f.get("status") == "ok"
             and f.get("flowUsd") is not None)
    # Zero one-day readings means a broken edition: never publish it.
    assert_enough_succeeded(ok, len(funds), label="etf fund flows (ETFIQ daily edition)")


def validate_core(latest: dict, aggregates: dict, index: dict, series: dict) -> None:
    """Every part the outputs are built from is present; a thin file fails the run."""
    total = latest.get("total")
    _require(isinstance(total, dict) and _num(total.get("flowUsd")),
             "daily/latest.json: total.flowUsd is not a number")

    spans = aggregates.get("windows")
    _require(isinstance(spans, dict), "aggregates.json: windows is not an object")
    for k in WINDOWS:
        _require(isinstance(spans.get(k), dict) and _num(spans[k].get("days")),
                 f"aggregates.json: window {k} missing from windows")
    net = aggregates.get("net")
    _require(isinstance(net, dict), "aggregates.json: net is not an object")
    for k in WINDOWS:
        _require(isinstance(net.get(k), dict) and _num(net[k].get("flow")),
                 f"aggregates.json: net.{k}.flow is not a number")
        _require(_num(net[k].get("roundTrips")), f"aggregates.json: net.{k}.roundTrips is not a number")
    groups = aggregates.get("groups")
    _require(isinstance(groups, dict), "aggregates.json: groups is not an object")
    for kind in ("category", "desk", "segment"):
        _require(isinstance(groups.get(kind), dict) and groups[kind], f"aggregates.json: groups.{kind} is empty")
        for name, wins in groups[kind].items():
            for k in WINDOWS:
                w = wins.get(k) if isinstance(wins, dict) else None
                _require(not isinstance(w, dict) or w.get("flow") is None or _num(w.get("roundTrips")),
                         f"aggregates.json: groups.{kind}.{name}.{k} has a flow but no roundTrips")
    top = aggregates.get("top")
    _require(isinstance(top, dict), "aggregates.json: top is not an object")
    for k in ("1D", "1W"):
        for side in ("inflows", "outflows"):
            lst = (top.get(k) or {}).get(side) if isinstance(top.get(k), dict) else None
            _require(isinstance(lst, list) and lst, f"aggregates.json: top.{k}.{side} is empty")

    funds = index.get("funds")
    _require(isinstance(funds, dict) and funds, "index.json: funds is empty")
    cov = index.get("coverage")
    _require(isinstance(cov, dict) and isinstance(cov.get("daily"), dict) and cov["daily"],
             "index.json: coverage.daily is empty")

    days = series.get("days")
    groups_s = series.get("groups")
    allg = ((groups_s.get("all") or {}).get("all") if isinstance(groups_s, dict) else None) or {}
    cum = allg.get("cum")
    _require(isinstance(days, list) and days and isinstance(cum, list) and len(days) == len(cum),
             "series.json: days and groups.all.all.cum differ in length")
    _require(all(_num(c) for c in cum), "series.json: groups.all.all.cum has a non-number")
    for dates_key, keys in (("weeks", ("weekly", "weeklyFunds", "weeklyRoundTrips")),
                            ("months", ("monthly", "monthlyFunds", "monthlyRoundTrips"))):
        dates = series.get(dates_key)
        _require(isinstance(dates, list) and dates, f"series.json: {dates_key} is missing or empty")
        for k in keys:
            vals = allg.get(k)
            _require(isinstance(vals, list) and len(vals) == len(dates),
                     f"series.json: groups.all.all.{k} is missing or not aligned with {dates_key}")
        _require(all(_num(v) for v in allg[keys[0]]), f"series.json: groups.all.all.{keys[0]} has a non-number")

    daily_covered = {t for t, v in funds.items() if isinstance(v, dict) and v.get("coverage") == "daily"}
    # Distinct daily-covered tickers with a finite one-day flow: repeated or
    # malformed rows cannot make a thin edition look complete.
    ok = {f.get("ticker") for f in latest["funds"] if isinstance(f, dict) and f.get("status") == "ok"
          and _num(f.get("flowUsd")) and f.get("ticker") in daily_covered}
    _require(len(ok) >= MIN_OK_SHARE * len(daily_covered),
             f"daily/latest.json: only {len(ok)} daily-covered funds with an ok flow of "
             f"{len(daily_covered)} (need {MIN_OK_SHARE:.0%})")


def valid_fund_file(doc: Any, ticker: str, as_of: str) -> Optional[str]:
    """None when a per-fund file is usable for ticker on as_of, else why not. Nulls are allowed."""
    if not isinstance(doc, dict):
        return "not an object"
    if str(doc.get("ticker") or "").upper() != ticker.upper():
        return f"ticker {doc.get('ticker')!r}"
    if doc.get("asOf") != as_of:
        return f"asOf {doc.get('asOf')!r}"
    windows = doc.get("windows")
    if not isinstance(windows, dict):
        return "windows is not an object"
    for k in ("1W", "1M"):
        w = windows.get(k)
        if w is not None and not (isinstance(w, dict) and (w.get("flow") is None or _num(w.get("flow")))):
            return f"windows.{k} is malformed"
    daily = doc.get("daily")
    if not isinstance(daily, list) or not all(
            isinstance(r, dict) and isinstance(r.get("d"), str) and (r.get("flow") is None or _num(r.get("flow")))
            for r in daily):
        return "daily is malformed"
    for k in ("streak", "unusual"):
        if doc.get(k) is not None and not isinstance(doc.get(k), dict):
            return f"{k} is malformed"
    return None


def source_warnings(aggregates: dict, index: dict, latest: dict, cfg: dict) -> List[str]:
    """Configured segments and barometer tickers the source no longer has."""
    warnings = []
    segs = (aggregates.get("groups") or {}).get("segment") or {}
    rot = cfg.get("rotation") or {}
    wanted = []
    for key in ("sectors", "bond_duration", "bond_credit"):
        wanted += (rot.get(key) or {}).get("segments", [])
    wanted += [c["segment"] for c in (rot.get("size_style") or {}).get("cells", [])]
    rg = rot.get("regions") or {}
    for b in rg.get("buckets", []):
        wanted += b.get("segments", [])
    wanted += rg.get("unbucketed", [])
    for s in dict.fromkeys(wanted):
        if s not in segs:
            warnings.append(f"segment not in aggregates.json: {s}")
    funds = index.get("funds") or {}
    rows = {f.get("ticker") for f in latest.get("funds") or [] if isinstance(f, dict)}
    for item in cfg.get("barometer", []):
        t = item["ticker"]
        if not funds.get(t):
            warnings.append(f"barometer ticker not in index.json: {t}")
        elif funds[t].get("coverage") == "daily" and t not in rows:
            warnings.append(f"barometer ticker has no row in the edition: {t}")
    return warnings


# --------------------------------------------------------------------------- sections


def build_headline(latest: dict, aggregates: dict, order_date: str) -> dict:
    net = aggregates.get("net") or {}
    total = latest.get("total") or {}
    spans = aggregates.get("windows") or {}
    out = {
        "as_of": latest["asOf"],
        "order_date": order_date,
        "lead": latest.get("lead"),
        "windows": {},
        "day": {
            "inflows_usd": total.get("inflowsUsd"),
            "outflows_usd": total.get("outflowsUsd"),
            "funds_in": total.get("fundsIn"),
            "funds_out": total.get("fundsOut"),
            "funds_held": total.get("heldFunds"),
        },
    }
    for k in WINDOWS:
        w = _window(net.get(k), _span(spans, k)) or {**_span(spans, k), "flow_usd": None}
        w.pop("funds_total", None)  # the whole universe, not a count of this window
        w.pop("funds_complete", None)
        out["windows"][k] = w
    return out


def _whole_pct(pct):
    """Nearest whole percent, halves up (57.5 -> 58); the site and Market Pulse use the same rule."""
    if pct is None:
        return "n/a"
    return int(Decimal(str(pct)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def build_coverage(index: dict, notable: List[str]) -> dict:
    cov = index.get("coverage") or {}
    daily = cov.get("daily") or index.get("daily") or {}
    by_issuer = cov.get("byIssuer") or {}
    excluded = []
    for name in notable:
        row = by_issuer.get(name)
        if row is None:
            excluded.append({"issuer": name, "funds": None, "coverage": "not listed"})
        elif not row.get("daily"):
            kind = "monthly only" if row.get("monthlyOnly") else "none"
            excluded.append({"issuer": name, "funds": row.get("funds"), "coverage": kind})
    pct = daily.get("assetsPct")
    funds = daily.get("funds")
    names = [e["issuer"] for e in excluded]
    statement = (
        f"Covered funds only: ETFIQ has daily flows for {funds:,} ETFs, about {_whole_pct(pct)}% of US ETF assets"
        if isinstance(funds, int) and pct is not None else "Covered funds only"
    )
    if names:
        statement += f". Not included (monthly reporting or no data): {', '.join(names)}."
    else:
        statement += "."
    return {
        "as_of": index.get("asOf"),
        "daily_funds": funds,
        "daily_assets_pct": pct,
        "monthly_only_funds": (cov.get("monthlyOnly") or {}).get("funds"),
        "monthly_only_assets_pct": (cov.get("monthlyOnly") or {}).get("assetsPct"),
        "no_data_funds": (cov.get("none") or {}).get("funds"),
        "no_data_assets_pct": (cov.get("none") or {}).get("assetsPct"),
        "universe_funds": (cov.get("universe") or {}).get("funds"),
        "excluded_issuers": excluded,
        "statement": statement,
    }


def build_groups(aggregates: dict, index: dict) -> dict:
    groups = aggregates.get("groups") or {}
    spans = aggregates.get("windows") or {}
    cov = index.get("coverage") or {}

    def rows(kind: str, order: List[str], cov_key: str, label: Callable[[str], str]):
        present = groups.get(kind) or {}
        names = [n for n in order if n in present] + sorted(n for n in present if n not in order)
        return [{
            "id": n,
            "label": label(n),
            "daily_coverage_assets_pct": ((cov.get(cov_key) or {}).get(n) or {}).get("dailyAssetsPct"),
            "windows": _windows(present.get(n), spans),
        } for n in names]

    return {
        "categories": rows("category", CATEGORY_ORDER, "byCategory", lambda n: n),
        "desks": rows("desk", DESK_ORDER, "byDesk", lambda n: DESK_LABELS.get(n, n.title())),
    }


def build_rotation(aggregates: dict, cfg: dict) -> dict:
    segs = (aggregates.get("groups") or {}).get("segment") or {}
    meta = (aggregates.get("meta") or {}).get("segment") or {}
    spans = aggregates.get("windows") or {}
    wins = cfg.get("windows") or ["1W", "1M"]

    def row(seg: str, **extra) -> dict:
        m = meta.get(seg) or {}
        return {"segment": seg, "label": m.get("segment") or seg.split(" / ", 1)[-1],
                "slug": m.get("slug"), **extra, "windows": _windows(segs.get(seg), spans, wins)}

    out = {"windows": wins}
    for key in ("sectors", "bond_duration", "bond_credit"):
        panel = cfg.get(key) or {}
        out[key] = {"title": panel.get("title"), "rows": [row(s) for s in panel.get("segments", [])]}

    ss = cfg.get("size_style") or {}
    out["size_style"] = {"title": ss.get("title"), "rows": [
        row(c["segment"], size=c.get("size"), style=c.get("style")) for c in ss.get("cells", [])]}

    rg = cfg.get("regions") or {}
    buckets, rows = [], []
    for b in rg.get("buckets", []):
        members = [row(s, bucket=b["id"]) for s in b.get("segments", [])]
        rows.extend(members)
        totals = {}
        for w in wins:
            ws = [m["windows"][w] for m in members
                  if m["windows"].get(w) and m["windows"][w].get("flow_usd") is not None]
            totals[w] = {
                **_span(spans, w),
                "flow_usd": _sum_or_none(x["flow_usd"] for x in ws),
                "funds_with_flow": _sum_or_none(x.get("funds_with_flow") for x in ws),
                "segments_with_data": len(ws),
            }
        buckets.append({"id": b["id"], "label": b.get("label"), "segments": b.get("segments", []),
                        "windows": totals})
    out["regions"] = {"title": rg.get("title"), "buckets": buckets, "rows": rows,
                      "unbucketed": [row(s) for s in rg.get("unbucketed", [])]}
    return out


def _is_round_trip(flow: Optional[float], rt: Optional[float], share: float) -> bool:
    """A flow that is mostly a creation reversed within days (ETFIQ's heartbeat)."""
    if not rt:
        return False
    if not flow:
        return True
    return abs(rt) >= share * abs(flow)


def build_top_movers(aggregates: dict, rows_by_ticker: Dict[str, dict], count: int,
                     rt_share: float = 0.5, late: Iterable[str] = ()) -> dict:
    """ETFIQ's top lists in ETFIQ's order (flow net of round trips), round-trip-dominated funds left out.

    late funds are left out without a note: ETFIQ still ranks them on a week that stops short.
    """
    late = set(late)
    top = aggregates.get("top") or {}
    spans = aggregates.get("windows") or {}
    out = {}
    for k in ("1D", "1W"):
        lists = top.get(k) or {}
        section = {**_span(spans, k), "excluded": []}
        for side in ("inflows", "outflows"):
            kept = []
            for e in lists.get(side) or []:
                t = e.get("t")
                if t in late:
                    continue
                r = rows_by_ticker.get(t) or {}
                if _is_round_trip(e.get("flow"), e.get("heartbeat"), rt_share):
                    section["excluded"].append({"ticker": t, "side": side, "reason": "round_trip",
                                                "flow_usd": e.get("flow"),
                                                "round_trip_usd": e.get("heartbeat")})
                    continue
                if k == "1D" and r.get("status") != "ok":
                    section["excluded"].append({"ticker": t, "side": side,
                                                "reason": f"status {r.get('status') or 'not in edition'}"})
                    continue
                if e.get("flow") is None:
                    continue
                kept.append({
                    "rank": len(kept) + 1, "ticker": t, "name": r.get("name"),
                    "issuer": e.get("issuer") or r.get("issuer"), "desk": e.get("desk"),
                    "flow_usd": e.get("flow"), "round_trip_usd": e.get("heartbeat"),
                    "flow_pct": e.get("flowPct"), "complete": e.get("complete"),
                    "page": r.get("page") or _page(t),
                })
                if len(kept) == count:
                    break
            section[side] = kept
        out[k] = section
    return out


def build_signals(aggregates: dict, names: Dict[str, str]) -> dict:
    un = aggregates.get("unusual") or {}
    st = aggregates.get("streaks") or {}
    rule = un.get("rule") or {}
    srule = st.get("rule") or {}
    longest = st.get("longest") or {}

    def streak(e):
        return {"ticker": e.get("t"), "name": names.get(e.get("t")), "side": e.get("side"),
                "days": e.get("days"), "sessions": e.get("sessions"), "from": e.get("from"),
                "to": e.get("to"), "flow_usd": e.get("flow"), "page": _page(e.get("t") or "")}

    return {
        "unusual": {
            "rule": {"lookback_sessions": rule.get("days"), "top_share": rule.get("share"),
                     "how": rule.get("how")},
            "day": [{"ticker": e.get("t"), "name": names.get(e.get("t")), "date": e.get("d"),
                     "flow_usd": e.get("flow"), "side": e.get("side"), "rank": e.get("rank"),
                     "of": e.get("of")} for e in un.get("day") or []],
            "week": [{"ticker": e.get("t"), "name": names.get(e.get("t")), "from": e.get("from"),
                      "to": e.get("to"), "flow_usd": e.get("flow"), "side": e.get("side"),
                      "rank": e.get("rank"), "of": e.get("of")} for e in un.get("week") or []],
        },
        "streaks": {
            "rule": {"min_days": srule.get("minDays"), "how": srule.get("how")},
            "counts": {k: {"in": v.get("in"), "out": v.get("out"), "on_run": v.get("onRun")}
                       for k, v in (((st.get("groups") or {}).get("all") or {}).items())},
            "longest_in": [streak(e) for e in longest.get("in") or []],
            "longest_out": [streak(e) for e in longest.get("out") or []],
        },
    }


def _fund_windows(fund: Optional[dict]) -> Dict[str, Optional[dict]]:
    out = {}
    for k in ("1W", "1M"):
        w = ((fund or {}).get("windows") or {}).get(k)
        if not isinstance(w, dict):
            out[k] = None
            continue
        days, of = w.get("days"), w.get("of")
        out[k] = {
            "from": w.get("from"), "to": w.get("to"), "sessions": of,
            "sessions_with_data": days,
            "complete": (days == of) if days is not None and of is not None else None,
            "flow_usd": w.get("flow"), "round_trip_usd": w.get("heartbeat"),
            "flow_pct": w.get("flowPct"),
        }
    return out


def _fund_streak(fund: Optional[dict]) -> Optional[dict]:
    s = (fund or {}).get("streak")
    if not isinstance(s, dict) or not s.get("side"):
        return None
    return {"side": s.get("side"), "days": s.get("days"), "sessions": s.get("sessions"),
            "from": s.get("from"), "to": s.get("to"), "flow_usd": s.get("flow")}


def _fund_unusual(fund: Optional[dict]) -> Optional[dict]:
    u = (fund or {}).get("unusual")
    if not isinstance(u, dict):
        return None
    return {k: {"rank": (u.get(k) or {}).get("rank"), "of": (u.get(k) or {}).get("of"),
                "side": (u.get(k) or {}).get("side")} if u.get(k) else None for k in ("day", "week")}


def fund_row(ticker: str, rows_by_ticker: Dict[str, dict], fund: Optional[dict]) -> dict:
    """One barometer/crypto fund: 1D from the edition (status-aware), 1W/1M, streak, unusual from its file."""
    r = rows_by_ticker.get(ticker)
    status = r.get("status") if r else "not_in_edition"
    ok = status == "ok"
    return {
        "ticker": ticker,
        "name": (r or {}).get("name") or (fund or {}).get("name"),
        "issuer": (r or {}).get("issuer"),
        "status": status,
        "why": (r or {}).get("why") if r else "no row in this edition",
        "day": {
            "flow_usd": r.get("flowUsd") if ok else None,
            "round_trip_usd": r.get("roundTripUsd") if ok else None,
            "flow_pct": r.get("flowPctOfStartNetAssets") if ok else None,
        },
        "windows": _fund_windows(fund),
        "streak": _fund_streak(fund),
        "unusual": _fund_unusual(fund),
        "fund_file": fund is not None,
        "data_source": (r or {}).get("dataSource") or "ETFIQ",
        "page": (r or {}).get("page") or _page(ticker),
    }


def barometer_selection(cfg: List[dict], index: dict) -> Tuple[List[dict], List[dict]]:
    """Split the configured barometer into daily-covered funds and dropped ones."""
    funds = index.get("funds") or {}
    kept, dropped = [], []
    for item in cfg:
        info = funds.get(item["ticker"])
        cov = (info or {}).get("coverage")
        if cov == "daily":
            kept.append(item)
        else:
            dropped.append({"ticker": item["ticker"], "group": item.get("group"),
                            "coverage": cov or "not covered"})
    return kept, dropped


def late_funds(index: dict, as_of: str) -> List[str]:
    """Daily-covered funds whose newest reading is older than the edition."""
    return sorted(t for t, v in (index.get("funds") or {}).items()
                  if isinstance(v, dict) and v.get("coverage") == "daily" and (v.get("lastDaily") or as_of) < as_of)


def without_funds(cfg: dict, tickers: Iterable[str]) -> dict:
    """The config with those funds taken out of the barometer and crypto lists, so no output names them."""
    out, gone = copy.deepcopy(cfg), set(tickers)
    out["barometer"] = [b for b in out.get("barometer") or [] if b["ticker"] not in gone]
    if out.get("crypto"):
        out["crypto"]["tickers"] = [t for t in out["crypto"].get("tickers") or [] if t not in gone]
    return out


def wanted_fund_files(cfg: dict, index: dict) -> List[str]:
    """Daily-covered barometer and crypto tickers: the per-fund files a run fetches."""
    kept, _ = barometer_selection(cfg.get("barometer", []), index)
    wanted = [b["ticker"] for b in kept]
    for t in (cfg.get("crypto") or {}).get("tickers", []):
        if t not in wanted and ((index.get("funds") or {}).get(t) or {}).get("coverage") == "daily":
            wanted.append(t)
    return wanted


def build_barometer(kept: List[dict], dropped: List[dict], rows_by_ticker, fund_files, index, proxies):
    funds = index.get("funds") or {}
    notes = []
    for p in proxies or []:
        if (funds.get(p["for"]) or {}).get("coverage") != "daily":
            notes.append({"for": p["for"], "use": p.get("use", []), "note": p.get("note")})
    return {
        "funds": [{"group": item.get("group"),
                   **fund_row(item["ticker"], rows_by_ticker, fund_files.get(item["ticker"]))}
                  for item in kept],
        "dropped": dropped,
        "proxies": notes,
    }


def build_crypto(cfg: dict, rows_by_ticker, fund_files, aggregates, index) -> dict:
    funds = index.get("funds") or {}
    tickers = [t for t in cfg.get("tickers", []) if (funds.get(t) or {}).get("coverage") == "daily"]
    not_daily = [t for t in cfg.get("expected_peers", []) if (funds.get(t) or {}).get("coverage") != "daily"]
    label = f"Covers {', '.join(tickers)} only"
    if not_daily:
        label += f"; excludes {', '.join(not_daily)} and other spot funds ETFIQ does not cover daily"
    desk = ((aggregates.get("groups") or {}).get("desk") or {}).get("crypto")
    desk_cov = (((index.get("coverage") or {}).get("byDesk") or {}).get("crypto") or {}).get("dailyAssetsPct")
    return {
        "label": label,
        "excluded": not_daily,
        "funds": [fund_row(t, rows_by_ticker, fund_files.get(t)) for t in tickers],
        "desk_total": {"label": "ETFIQ crypto desk, daily-covered funds only",
                       "daily_coverage_assets_pct": desk_cov,
                       "windows": _windows(desk, aggregates.get("windows") or {})},
    }


# --------------------------------------------------------------------------- files


LATEST_README = {
    "title": "ETF Fund Flows (ETFIQ covered funds)",
    "description": "Net creations minus redemptions for US ETFs that publish daily share counts, "
                   "as computed by ETFIQ (etfiq.com). Covered funds only, not the whole market.",
    "dates": "meta.as_of is ETFIQ's flow date D (the share-count date). The flows hold orders struck "
             "on meta.order_date, the NYSE session before D.",
    "windows": "1D = the as_of session; 1W = the last five trading days (ETFIQ's 1W); 1M = the "
               "trading days since the same date a month earlier (ETFIQ's 1M). Each window block "
               "states from, to and sessions.",
    "nulls": "null means ETFIQ published no value; it is never zero. Funds with status "
             "'spans-sessions' or 'held' have no one-day flow.",
    "flow_pct": "Flow as a percentage of the fund's or group's assets at the window's start, as "
                "ETFIQ publishes it; absent where ETFIQ has none.",
    "round_trips": "round_trip_usd is money ETFIQ flags as a creation reversed within days (e.g. index "
                   "rebalances). Totals (headline, categories, desks, rotation) leave it out of "
                   "flow_usd; a single fund's flow_usd includes it. Editions before 2026-12-24 "
                   "(meta.schema_version 2) included it in totals too. Top movers keep ETFIQ's order "
                   "(flow net of round trips) and leave out a fund whose round trip is at least half "
                   "its flow.",
    "fallbacks": "meta.fallbacks lists any other source used for funds ETFIQ was late on, with the "
                 "sessions filled; barometer and crypto funds name theirs in data_source. Empty means "
                 "every figure is ETFIQ's.",
    "licence": "ETFIQ-computed numbers, republished with attribution under https://etfiq.com/license/. "
               "Issuer NAV, shares outstanding and net assets are not included.",
    "fields_doc": "deanfi-collectors etffundflows/README.md",
}

HISTORY_README = {
    "title": "ETF Fund Flows History (ETFIQ covered funds)",
    "description": "Daily, weekly and monthly totals of ETFIQ's covered ETF flows, for charts.",
    "daily": "flow_usd per flow date. Includes counts that span several sessions on the day they "
             "land, so it can differ from the latest file's 1D headline, which leaves them out.",
    "round_trips": "Daily, weekly and monthly flow_usd leave out round trips (creations reversed "
                   "within days); round_trip_usd is the amount left out. ETFIQ restated its past "
                   "totals this way on 2026-12-24.",
    "coverage_change": "Before coverage_change.capture_from only funds with issuer history files "
                       "(about 720-760) are counted; after it about 2,700-3,100. Weekly and monthly "
                       "'funds' show the count.",
    "barometer": "Each barometer fund's recent daily flows (date, flow_usd); a fund with no "
                 "current reading is left out.",
    "licence": "ETFIQ-computed numbers, republished with attribution under https://etfiq.com/license/.",
    "fields_doc": "deanfi-collectors etffundflows/README.md",
}


def _fallback_note(fallbacks: Optional[List[dict]]) -> str:
    return "".join(f"; flows of {f['funds']} funds on {', '.join(f['sessions'])}, and the totals they are "
                   f"part of (computed here from {f['source']} data)" for f in fallbacks or [])


def build_latest(latest: dict, aggregates: dict, index: dict, fund_files: Dict[str, dict],
                 cfg: dict, generated_at: str, order_date: str,
                 warnings: Optional[List[str]] = None, fallbacks: Optional[List[dict]] = None,
                 omitted: Iterable[str] = ()) -> dict:
    as_of = latest["asOf"]
    rows_by_ticker = {f["ticker"]: f for f in latest["funds"] if isinstance(f, dict) and f.get("ticker")}
    names = {t: r.get("name") for t, r in rows_by_ticker.items()}
    kept, dropped = barometer_selection(cfg.get("barometer", []), index)
    tm = cfg.get("top_movers") or {}
    payload = {
        "_README": LATEST_README,
        "source": _source(latest.get("cite") or {}, as_of),
        "cite": {
            "daily_edition": _cite(latest.get("cite") or {}),
            "aggregates": _cite(aggregates.get("cite") or {}),
            "coverage": _cite(index.get("cite") or {}),
            "etfiq_fields": "every flow, round trip, flow_pct, count, coverage percentage, streak, "
                            "unusual rank, label and the lead sentence",
            "derived_fields": "meta.order_date (NYSE calendar); rotation.regions.buckets totals "
                              "(sums of ETFIQ segment flows); windows.*.complete (days == of)"
                              + _fallback_note(fallbacks),
        },
        "meta": {
            "as_of": as_of,
            "order_date": order_date,
            "generated_at": generated_at,
            "schema_version": OUTPUT_SCHEMA_VERSION,
            "etfiq_schema_versions": {"daily": latest.get("schemaVersion"),
                                      "aggregates": aggregates.get("schemaVersion"),
                                      "index": index.get("schemaVersion")},
            "warnings": list(warnings or []),
            "fallbacks": list(fallbacks or []),
            "omitted": sorted(omitted),
        },
        "headline": build_headline(latest, aggregates, order_date),
        "coverage": build_coverage(index, cfg.get("notable_issuers", [])),
        **build_groups(aggregates, index),
        "rotation": build_rotation(aggregates, cfg.get("rotation") or {}),
        "top_movers": build_top_movers(aggregates, rows_by_ticker, int(tm.get("count", 10)),
                                       float(tm.get("round_trip_exclude_share", 0.5)),
                                       late_funds(index, as_of)),
        "signals": build_signals(aggregates, names),
        "barometer": build_barometer(kept, dropped, rows_by_ticker, fund_files, index, cfg.get("proxies")),
        "crypto": build_crypto(cfg.get("crypto") or {}, rows_by_ticker, fund_files, aggregates, index),
    }
    assert_no_forbidden_keys(payload)
    return payload


def build_history(series: dict, aggregates: dict, index: dict, fund_files: Dict[str, dict],
                  cfg: dict, generated_at: str, wanted: Optional[List[str]] = None,
                  fallbacks: Optional[List[dict]] = None) -> dict:
    out_cfg = cfg.get("output") or {}
    n = int(out_cfg.get("history_sessions", 250))
    nb = int(out_cfg.get("barometer_history_sessions", 63))
    days = series.get("days") or []
    allg = ((series.get("groups") or {}).get("all") or {}).get("all") or {}
    cum = allg.get("cum") or []
    _require(days and len(days) == len(cum), "series.json: days and groups.all.all.cum differ in length")
    # series.json publishes the running total; each day's flow is the step between points.
    daily_flow = [cum[0]] + [cum[i] - cum[i - 1] for i in range(1, len(cum))]
    tl = {p[0]: p for p in (((aggregates.get("timeline") or {}).get("days") or {}).get("points") or [])
          if isinstance(p, list) and len(p) >= 4}
    daily = [{"date": d, "flow_usd": f,
              "round_trip_usd": tl[d][2] if d in tl else None,
              "funds": tl[d][3] if d in tl else None}
             for d, f in list(zip(days, daily_flow))[-n:]]

    def series_rows(dates_key, key_name, vals, funds, rt):
        dates = series.get(dates_key) or []
        vals, funds, rt = allg.get(vals) or [], allg.get(funds) or [], allg.get(rt) or []
        _require(len(dates) == len(vals), f"series.json: {dates_key} and values differ in length")
        return [{key_name: d, "flow_usd": vals[i],
                 "round_trip_usd": rt[i] if i < len(rt) else None,
                 "funds": funds[i] if i < len(funds) else None} for i, d in enumerate(dates)]

    capture = next((s for s in index.get("sources") or [] if s.get("id") == "capture"), {})
    as_of = series.get("asOf")
    barometer: Dict[str, Optional[list]] = {}
    pages: Dict[str, str] = {}
    for t in (wanted if wanted is not None else list(fund_files)):
        pages[t] = _page(t)
        f = fund_files.get(t)
        if f is None:
            barometer[t] = None  # the file failed this run; shown, not dropped
            continue
        rows = [r for r in f.get("daily") or [] if r.get("d") and r["d"] <= (as_of or r["d"])]
        barometer[t] = [{"date": r["d"], "flow_usd": r.get("flow")} for r in rows[-nb:]]
    payload = {
        "_README": HISTORY_README,
        "source": _source(series.get("cite") or {}, as_of),
        "cite": {"series": _cite(series.get("cite") or {}),
                 "etfiq_fields": "every flow, round trip and fund count",
                 "derived_fields": "daily[].flow_usd is the step between consecutive points of "
                                   "ETFIQ's running total (series.json groups.all.all.cum)"
                                   + _fallback_note(fallbacks)},
        "meta": {"as_of": as_of, "generated_at": generated_at, "schema_version": OUTPUT_SCHEMA_VERSION,
                 "fallbacks": list(fallbacks or [])},
        "coverage_change": {"capture_from": capture.get("from"),
                            "note": "Before this date only funds with issuer history files are counted."},
        "daily": daily,
        "weekly": series_rows("weeks", "week_start", "weekly", "weeklyFunds", "weeklyRoundTrips"),
        "monthly": series_rows("months", "month", "monthly", "monthlyFunds", "monthlyRoundTrips"),
        "barometer": barometer,
        "barometer_pages": pages,
    }
    assert_no_forbidden_keys(payload, ticker_maps=("$.barometer", "$.barometer_pages"))
    return payload


def serialize(payload: dict, indent: int) -> str:
    """JSON text; NaN or infinity anywhere raises ValueError instead of writing invalid JSON."""
    return json.dumps(payload, indent=indent, ensure_ascii=False, allow_nan=False) + "\n"


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def check_attribution(name: str, payload: dict, as_of: str) -> None:
    src = payload.get("source") or {}
    url = src.get("url")
    _require(isinstance(url, str) and url.startswith("https://etfiq.com/"),
             f"{name}: source.url {url!r} is not an etfiq.com link")
    _require(src.get("as_of") == as_of, f"{name}: source.as_of {src.get('as_of')!r} is not {as_of}")
    _require(isinstance(src.get("license_url"), str) and src["license_url"].startswith("https://"),
             f"{name}: source.license_url is missing")


# --------------------------------------------------------------------------- run


def build_sources(cfg: dict, disabled: Iterable[str] = ()) -> list:
    """The fallback sources in the config's order, less any disabled for a drill."""
    ss = cfg.get("state_street") or {}
    make = {
        "state_street": lambda: StateStreetSource(
            ss["base_url"], ss["user_agent"], float(ss.get("min_interval_seconds", 0.5)),
            float(ss.get("timeout_seconds", 30)), float(ss.get("retry_wait_seconds", 10))),
        "yahoo": YahooSource,
    }
    return [make[n]() for n in (cfg.get("fallback") or {}).get("sources") or [] if n not in set(disabled)]


def _fallback_record(source, tickers: Iterable[str], sessions: Iterable[str]) -> dict:
    return {"source": source.name, "url": source.url, "funds": len(list(tickers)), "sessions": sorted(set(sessions))}


def fill_late_funds(sources: list, docs: Dict[str, dict], stale: Dict[str, dict], fund_files: Dict[str, dict],
                    as_of: str) -> Tuple[List[dict], List[str]]:
    """Fill what ETFIQ is late on, each source in turn. Returns the sources used and why others were not.

    An issuer's own source completes the totals (docs, in place) as well as its tracked funds; any
    other source is tried for one tracked fund at a time. stale and fund_files are updated.
    """
    latest, aggregates, index, series = (docs[k] for k in ("latest", "aggregates", "index", "series"))
    start = date.fromisoformat(aggregates["windows"]["1M"]["from"]) - timedelta(days=14)
    sessions = _nyse_sessions(start, date.fromisoformat(as_of))
    used, why = [], []
    for source in sources:
        try:
            if getattr(source, "issuer", None):
                done = fill_issuer(source, latest, aggregates, index, series, as_of, sessions)
                if done is None:
                    continue
                fills = done.fills
                used.append(_fallback_record(source, fills, [d for f in fills.values() for d in f.new_days]))
                print(f"   {source.name}: filled {len(fills)} funds"
                      + (f"; no reading for {', '.join(done.unfilled)}" if done.unfilled else ""))
            else:
                fills = {}
                for t in sorted(stale):
                    try:
                        fills[t] = fill_fund(source, stale[t], as_of, sessions)
                    except SourceUnavailable as e:
                        why.append(f"{source.name}: {e}")
        except SourceUnavailable as e:
            why.append(f"{source.name}: {e}")
            continue
        extended = {}
        for t in sorted(set(fills) & set(stale)):
            try:
                extended[t] = extend_fund_file(stale[t], fills[t], aggregates, as_of, sessions)
            except SourceUnavailable as e:
                why.append(f"{source.name}: {e}")
        if extended and not getattr(source, "issuer", None):
            used.append(_fallback_record(source, extended, [d for t in extended for d in fills[t].new_days]))
            for t in extended:
                if not any(f.get("ticker") == t for f in latest["funds"]):
                    latest["funds"].append({
                        "ticker": t, "name": stale[t].get("name"), "issuer": stale[t].get("issuer"),
                        "flowUsd": fills[t].flows[as_of], "roundTripUsd": None, "flowPctOfStartNetAssets": None,
                        "status": "ok", "why": None, "dataSource": source.name})
                index["funds"][t]["lastDaily"] = as_of
        for t, doc in extended.items():
            fund_files[t] = doc
            stale.pop(t)
    return used, why


def check_current(cfg: dict, aggregates: dict, stale: Iterable[str], as_of: str, why: List[str]) -> None:
    """Fail unless every required fund is current and enough of the market is in the one-day total."""
    rules = cfg.get("fallback") or {}
    needed = [t for t in rules.get("required_funds") or [] if t in set(stale)]
    detail = f" ({'; '.join(why)})" if why else ""
    _require(not needed, f"{', '.join(needed)} still behind edition {as_of} after every source{detail}")
    day = aggregates["net"]["1D"].get("flowAssetsPct")
    floor = float(rules.get("min_day_coverage_pct", 50))
    _require(_num(day) and day >= floor,
             f"the {as_of} one-day total covers {day}% of US ETF assets (need {floor:g}%){detail}")


def collect(client: EtfiqClient, cfg: dict, published: Optional[Path], out_dir: Path,
            max_fund_files: Optional[int] = None, now: Optional[datetime] = None,
            allow_lagging: bool = False, sources: Optional[list] = None) -> int:
    """Fetch, build and write. Returns 0 (written or nothing new); raises SourceError on failure.

    sources are the fallbacks for funds ETFIQ is late on, in order. allow_lagging is for unpublished
    test output: it writes although a required fund is still behind the edition after them.
    """
    latest = client.get_json("daily/latest.json")
    validate_edition(latest)
    as_of = latest["asOf"]
    # A frozen source fails the run even when there is nothing new to write.
    last_session = last_completed_session(now or _now())
    lag = sessions_after(as_of, last_session)
    if lag > MAX_SOURCE_LAG_SESSIONS:
        msg = (f"ETFIQ edition {as_of} is {lag} NYSE sessions behind the last completed session "
               f"{last_session} (allowed {MAX_SOURCE_LAG_SESSIONS})")
        print(f"::error::{msg}", file=sys.stderr)
        raise SourceError(msg)
    prev = published_as_of(published)
    if prev and as_of <= prev:
        print(f"⏭  ETFIQ edition {as_of} is not newer than the published {prev}; nothing written")
        return 0

    aggregates = client.get_json("aggregates.json")
    index = client.get_json("index.json")
    series = client.get_json("series.json")
    for name, doc in (("aggregates.json", aggregates), ("index.json", index), ("series.json", series)):
        _require(isinstance(doc, dict), f"{name}: not an object")
        check_schema(name, doc, EXPECTED_SCHEMA[name])
    others = {"aggregates": aggregates.get("asOf"), "index": index.get("asOf"), "series": series.get("asOf")}
    # ETFIQ rebuilds its files one by one; a run in the middle fails and the next one retries.
    _require(all(v == as_of for v in others.values()),
             f"ETFIQ files disagree on asOf (edition {as_of}: "
             + ", ".join(f"{k} {v}" for k, v in others.items()) + ")")
    validate_core(latest, aggregates, index, series)

    order_date = order_date_for(as_of)
    opens = ((latest.get("window") or {}).get("opens"))
    if opens and opens != order_date:
        print(f"⚠️  order date {order_date} (NYSE) differs from ETFIQ window.opens {opens}", file=sys.stderr)

    wanted = wanted_fund_files(cfg, index)
    if max_fund_files is not None:
        wanted = wanted[:max_fund_files]
    fund_files: Dict[str, dict] = {}
    stale: Dict[str, dict] = {}  # files whose only problem is an older asOf
    broken: List[str] = []
    for t in wanted:
        try:
            doc = client.get_json(f"funds/{t.lower()}.json")
        except SourceError as e:
            print(f"⚠️  {e}", file=sys.stderr)
            broken.append(t)
            continue
        check_schema(f"funds/{t.lower()}.json", doc, EXPECTED_SCHEMA["funds"])
        problem = valid_fund_file(doc, t, as_of)
        if problem is None:
            fund_files[t] = doc
        else:
            older = isinstance(doc, dict) and isinstance(doc.get("asOf"), str) and doc["asOf"] < as_of
            if older and valid_fund_file(doc, t, doc["asOf"]) is None:
                stale[t] = doc
            else:
                broken.append(t)
            print(f"⚠️  funds/{t.lower()}.json not used: {problem}", file=sys.stderr)

    docs = {"latest": latest, "aggregates": aggregates, "index": index, "series": series}
    fallbacks, why = fill_late_funds(sources or [], docs, stale, fund_files, as_of)
    assert_enough_succeeded(len(fund_files), len(wanted), label="etf fund flows (per-fund readings)")
    try:
        check_current(cfg, aggregates, [*stale, *broken], as_of, why)
    except SourceError as e:
        if not allow_lagging:
            print(f"::error::{e}", file=sys.stderr)
            raise
        print(f"::warning::{e}; writing test output anyway, a publishing run would not")

    # Late funds are left out of the files rather than shown empty; the log and meta.omitted keep the record.
    omitted = sorted([*stale, *broken])
    if omitted:
        print(f"::notice::left out of edition {as_of}: {', '.join(omitted)}" + (f" ({'; '.join(why)})" if why else ""))
    cfg = without_funds(cfg, omitted)
    wanted = [t for t in wanted if t not in omitted]
    warnings = source_warnings(aggregates, index, latest, cfg)
    for w in warnings:
        print(f"::warning::{w}")
    generated_at = _utc_now()
    latest_payload = build_latest(latest, aggregates, index, fund_files, cfg, generated_at, order_date,
                                  warnings, fallbacks, omitted)
    history_payload = build_history(series, aggregates, index, fund_files, cfg, generated_at, wanted, fallbacks)

    check_attribution("etf_flows_latest.json", latest_payload, as_of)
    check_attribution("etf_flows_history.json", history_payload, as_of)

    o = cfg.get("output") or {}
    indent = int(o.get("indent", 2))
    # Serialize both before writing either, so a NaN cannot leave a half-written set.
    latest_text = serialize(latest_payload, indent)
    history_text = serialize(history_payload, indent)
    write_text(out_dir / o.get("history_file", "etf_flows_history.json"), history_text)
    write_text(out_dir / o.get("archive_dir", "daily") / f"{as_of}.json", latest_text)
    write_text(out_dir / o.get("latest_file", "etf_flows_latest.json"), latest_text)
    h = latest_payload["headline"]["windows"]
    print(f"✅ ETFIQ edition {as_of} (orders {order_date}): 1D {h['1D'].get('flow_usd')}, "
          f"1W {h['1W'].get('flow_usd')}, 1M {h['1M'].get('flow_usd')}; "
          f"{len(fund_files)} funds current, {len(omitted)} left out; coverage {h['1D'].get('coverage_assets_pct')}%; "
          f"fallbacks: {', '.join(f['source'] for f in fallbacks) or 'none needed'}; {client.requests} ETFIQ requests")
    for label, key, rows in (("day", "date", history_payload["daily"][-5:]),
                             ("week of", "week_start", history_payload["weekly"][-1:])):
        for r in rows:
            print(f"   {label} {r[key]}: flow {r['flow_usd']}, round trips {r['round_trip_usd']}, funds {r['funds']}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default=str(here / "config.yml"))
    ap.add_argument("--output-dir", help="overrides output.directory in the config")
    ap.add_argument("--published", help="the published etf_flows_latest.json; an edition not newer "
                                        "than its meta.as_of is skipped")
    ap.add_argument("--max-fund-files", type=int, help="fetch at most this many per-fund files (testing)")
    ap.add_argument("--allow-lagging", action="store_true",
                    help="write even when a required fund is behind or coverage is thin (test output, never published)")
    ap.add_argument("--disable-source", action="append", default=[], choices=["state_street", "yahoo"],
                    help="leave a fallback source out, to see what the run does without it")
    args = ap.parse_args(argv)
    if args.allow_lagging and args.published:
        ap.error("--allow-lagging is for test output; it cannot be used with --published")

    cfg_path = Path(args.config)
    cfg = yaml.safe_load(cfg_path.read_text())
    out_dir = Path(args.output_dir) if args.output_dir else (cfg_path.parent / cfg["output"]["directory"])
    e = cfg.get("etfiq") or {}
    client = EtfiqClient(e["base_url"], e["user_agent"], float(e.get("min_interval_seconds", 1.1)),
                         float(e.get("timeout_seconds", 30)), float(e.get("retry_wait_seconds", 10)))
    try:
        return collect(client, cfg, Path(args.published) if args.published else None, out_dir,
                       args.max_fund_files, allow_lagging=args.allow_lagging,
                       sources=build_sources(cfg, args.disable_source))
    except SourceError as err:
        print(f"❌ etf fund flows: {err}; nothing written", file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError, AttributeError) as err:
        print(f"❌ etf fund flows: unexpected ETFIQ data shape ({type(err).__name__}: {err}); "
              "nothing written", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
