"""Bring funds ETFIQ is late on up to its edition, from a fallback source.

ETFIQ publishes an edition before every issuer's counts are in. A late issuer is then
missing from the one-day totals and a few sessions short in the week and month ones,
so filling only the named funds would leave the headline wrong. fill_issuer() computes
every late fund of the issuer and adds the missing sessions to ETFIQ's documents in
place, wherever ETFIQ would have counted them.

Nothing is used on trust: before any figure is added, the source must reproduce
ETFIQ's own week and month totals for that issuer (fill_issuer) or the fund's own last
readings (extend_fund_file). Failures raise SourceUnavailable and change nothing.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

from fallback_sources import SourceUnavailable, flows_from_counts

WINDOWS = ("1D", "1W", "1M")
# How far a source may be from ETFIQ on sessions both have: share of the money moved, and a floor in USD.
AGREE_SHARE = 0.01
AGREE_FLOOR_USD = 1e6
# Sessions of a fund's own ETFIQ history a source must reproduce, and the fewest that count as a check.
OVERLAP_SESSIONS = 5
MIN_OVERLAP = 3
# Share of an issuer's funds a source may fail on. The totals check still bounds what they are worth.
MAX_MISSING_SHARE = 0.05


@dataclass
class Fill:
    """One late fund: its flow on every session the source has, and the sessions ETFIQ lacks."""

    ticker: str
    source: str
    flows: Dict[str, int]
    assets: Dict[str, float]
    new_days: List[str]
    name: Optional[str] = None


@dataclass
class IssuerFill:
    source: str
    url: str
    fills: Dict[str, Fill] = field(default_factory=dict)
    unfilled: List[str] = field(default_factory=list)


def group_members(group: dict) -> Set[str]:
    """Every fund ETFIQ lists in a group: the ranked lists of all its windows, and those left out of the ranking."""
    out: Set[str] = set()
    for win in group.values():
        for key in ("order", "orderPrev", "pctOrder"):
            lists = win.get(key) if isinstance(win, dict) else None
            for side in ("inflows", "outflows", "leftOut"):
                out.update(t for t in (lists or {}).get(side) or [] if isinstance(t, str))
    return out


def _span(aggregates: dict, k: str, sessions: List[str]) -> List[str]:
    s = aggregates["windows"][k]
    return [d for d in sessions if s["from"] <= d <= s["to"]]


def _before(day: str, sessions: List[str]) -> Optional[str]:
    return max((d for d in sessions if d < day), default=None)


def _pct(flow: float, assets: Optional[float]) -> Optional[float]:
    return round(100 * flow / assets, 2) if assets else None


def fill_issuer(source, latest: dict, aggregates: dict, index: dict, series: dict, as_of: str,
                sessions: List[str]) -> Optional[IssuerFill]:
    """Fill every late fund of source.issuer. None when none is late. sessions run past the 1M window's start."""
    group = ((aggregates.get("groups") or {}).get("issuer") or {}).get(source.issuer)
    if not isinstance(group, dict):
        return None
    last = {t: (index["funds"].get(t) or {}).get("lastDaily") for t in group_members(group)
            if (index["funds"].get(t) or {}).get("coverage") == "daily"}
    # A fund silent since before the week began has stopped reporting; it is not late.
    oldest = _before(aggregates["windows"]["1W"]["from"], sessions)
    rows = {f.get("ticker") for f in latest["funds"] if isinstance(f, dict)}
    late = sorted(t for t, d in last.items() if d and oldest <= d < as_of and t not in rows)
    if not late:
        return None

    flows, assets, failed = {}, {}, []
    for t in sorted(last):
        try:
            counts = source.counts(t)
        except SourceUnavailable as e:
            failed.append(str(e))
            continue
        flows[t] = flows_from_counts(counts, sessions)
        assets[t] = {c.d: c.assets for c in counts}
    if len(failed) > MAX_MISSING_SHARE * len(last):
        raise SourceUnavailable(f"{len(failed)} of {len(last)} files failed, first: {failed[0]}")
    _check_totals(source.name, group, flows, last, aggregates, sessions)

    out = IssuerFill(source.name, source.url)
    for t in late:
        new = [d for d in sessions if last[t] < d <= as_of]
        if t in flows and all(d in flows[t] for d in new):
            out.fills[t] = Fill(t, source.name, flows[t], assets[t], new, source.fund_names.get(t))
        else:
            out.unfilled.append(t)
    if len(out.unfilled) > MAX_MISSING_SHARE * len(late):
        t = out.unfilled[0]
        newest = max(flows.get(t) or {"nothing": 0})
        raise SourceUnavailable(f"no {as_of} reading for {len(out.unfilled)} of {len(late)} late funds "
                                f"({t} ends {newest})")
    _apply(out.fills, latest, aggregates, index, series, as_of, sessions, source.issuer)
    return out


def _check_totals(name: str, group: dict, flows: dict, last: dict, aggregates: dict, sessions: List[str]) -> None:
    """The source must reproduce ETFIQ's week and month totals over the sessions ETFIQ has."""
    for k in ("1W", "1M"):
        theirs = (group.get(k) or {}).get("flowWithRoundTrips")
        span = _span(aggregates, k, sessions)
        per_fund = [sum(f.get(d, 0) for d in span if d <= last[t]) for t, f in flows.items()]
        mine, moved = sum(per_fund), sum(abs(x) for x in per_fund)
        if theirs is None or abs(mine - theirs) > max(AGREE_FLOOR_USD, AGREE_SHARE * moved):
            raise SourceUnavailable(f"{name}'s {k} total {mine} does not reproduce ETFIQ's {theirs}")
        print(f"   {name} reproduces ETFIQ's {k} issuer total: {mine} against {theirs}")


def _apply(fills: Dict[str, Fill], latest: dict, aggregates: dict, index: dict, series: dict, as_of: str,
           sessions: List[str], issuer: str) -> None:
    groups = aggregates["groups"]
    desk_of = {t: n for n, g in groups["desk"].items() for t in group_members(g) & set(fills)}
    category_of = {t: n for n, g in groups["category"].items() for t in group_members(g) & set(fills)}
    homeless = sorted(set(fills) - set(desk_of))
    if homeless:
        raise SourceUnavailable(f"ETFIQ lists no desk for {', '.join(homeless[:5])}")

    universe = ((index.get("coverage") or {}).get("universe") or {}).get("assets")
    scopes = [(aggregates["net"], set(fills), True)] + [
        (g, group_members(g) & set(fills), False) for kind in ("category", "desk", "segment")
        for g in groups[kind].values()]
    for wins, tickers, is_net in scopes:
        for k in WINDOWS:
            if tickers and isinstance(wins.get(k), dict):
                _add_to_window(wins[k], [fills[t] for t in tickers], _span(aggregates, k, sessions), sessions,
                               as_of, universe if is_net else None)

    opens = _before(as_of, sessions)
    total = latest["total"]
    for t, f in sorted(fills.items()):
        flow = f.flows[as_of]
        latest["funds"].append({
            "ticker": t, "name": f.name, "issuer": issuer, "category": category_of.get(t), "flowUsd": flow,
            "roundTripUsd": None, "flowPctOfStartNetAssets": _pct(flow, f.assets.get(opens)),
            "status": "ok", "why": None, "dataSource": f.source})
        for key in ("flowUsd", "flowWithRoundTripsUsd", "inflowsUsd" if flow > 0 else "outflowsUsd"):
            total[key] = (total.get(key) or 0) + flow
        if flow:
            key = "fundsIn" if flow > 0 else "fundsOut"
            total[key] = (total.get(key) or 0) + 1
        total["funds"] = (total.get("funds") or 0) + 1
        index["funds"][t]["lastDaily"] = as_of
    latest["lead"] = None  # ETFIQ's sentence states its own total

    _rerank(aggregates["top"], fills, aggregates, sessions, desk_of, issuer)
    _add_to_series(series, aggregates, fills)


def _add_to_window(w: dict, fills: List[Fill], span: List[str], sessions: List[str], as_of: str,
                   universe: Optional[float]) -> None:
    """Add the sessions ETFIQ lacks to one total, with its fund counts and percentage."""
    if w.get("flow") is None:
        return  # under ETFIQ's coverage floor: it states no total, so there is nothing to complete
    add = sum(f.flows[d] for f in fills for d in f.new_days if d in span)
    first_reading = [f for f in fills if f.new_days[0] <= span[0]]  # not in this total at all yet
    for key in ("flow", "flowWithRoundTrips", "pctFlow"):
        if w.get(key) is not None:
            w[key] += add
    for key, n in (("withFlow", len(first_reading)), ("pctFunds", len(first_reading)), ("complete", len(fills))):
        if w.get(key) is not None:
            w[key] += n
    if first_reading:
        opens = _before(span[0], sessions)
        if w.get("startAssets") is not None:
            w["startAssets"] += sum(f.assets.get(opens) or 0 for f in first_reading)
        # Only the market total states the assets behind its coverage, so only it can be restated.
        if universe and w.get("flowAssets") is not None:
            w["flowAssets"] += sum(f.assets.get(as_of) or 0 for f in first_reading)
            w["flowAssetsPct"] = round(100 * w["flowAssets"] / universe, 1)
        else:
            w["flowAssetsPct"] = None
    w["flowPct"] = _pct(w.get("pctFlow") or 0, w.get("startAssets"))


def _rerank(top: dict, fills: Dict[str, Fill], aggregates: dict, sessions: List[str], desk_of: dict,
            issuer: str) -> None:
    """Put the filled funds where they belong in ETFIQ's ranked lists (flow net of round trips)."""
    def net(e):
        return (e.get("flow") or 0) - (e.get("heartbeat") or 0)

    for k in ("1D", "1W"):
        span = _span(aggregates, k, sessions)
        opens = _before(span[0], sessions)
        flagged = {e["t"]: e.get("heartbeat") for side in ("inflows", "outflows") for e in top[k][side]}
        for side, sign in (("inflows", 1), ("outflows", -1)):
            # A fund below the list's last entry may be behind funds ETFIQ did not list.
            floor = min(abs(net(e)) for e in top[k][side])
            entries = [e for e in top[k][side] if e.get("t") not in fills]
            for t, f in fills.items():
                flow = sum(f.flows.get(d, 0) for d in span)
                e = {"t": t, "flow": flow, "heartbeat": flagged.get(t), "complete": all(d in f.flows for d in span),
                     "flowPct": _pct(flow, f.assets.get(opens)), "desk": desk_of[t], "issuer": issuer}
                if sign * net(e) > 0 and abs(net(e)) >= floor:
                    entries.append(e)
            top[k][side] = sorted(entries, key=lambda e: -sign * net(e))


def _add_to_series(series: dict, aggregates: dict, fills: Dict[str, Fill]) -> None:
    by_day: Dict[str, int] = {}
    funds: Dict[str, int] = {}
    for f in fills.values():
        for d in f.new_days:
            by_day[d] = by_day.get(d, 0) + f.flows[d]
            funds[d] = funds.get(d, 0) + 1
    allg = series["groups"]["all"]["all"]
    allg["cum"] = [c + sum(v for d, v in by_day.items() if d <= day) for day, c in zip(series["days"], allg["cum"])]
    for d, v in by_day.items():
        for dates, key in ((series["weeks"], "weekly"), (series["months"], "monthly")):
            i = max((i for i, start in enumerate(dates) if start <= d), default=None)
            for name in (key, f"{key}WithRoundTrips"):
                if i is not None and allg.get(name):
                    allg[name][i] += v
    for p in ((aggregates.get("timeline") or {}).get("days") or {}).get("points") or []:
        if p[0] in by_day:  # [date, flow, round trips, funds, flow with round trips]
            p[1] += by_day[p[0]]
            p[3] += funds[p[0]]
            if len(p) > 4:
                p[4] += by_day[p[0]]


# --------------------------------------------------------------------------- one fund


def fill_fund(source, doc: dict, as_of: str, sessions: List[str]) -> Fill:
    """A Fill for one fund from a source that is not tied to an issuer."""
    ticker = str(doc["ticker"]).upper()
    counts = source.counts(ticker)
    flows = flows_from_counts(counts, sessions)
    new = [d for d in sessions if str(doc.get("asOf")) < d <= as_of]
    missing = [d for d in new if d not in flows]
    if not new or missing:
        raise SourceUnavailable(f"{ticker}: no reading for {', '.join(missing) or as_of} (newest {counts[-1].d})")
    return Fill(ticker, source.name, flows, {c.d: c.assets for c in counts}, new, doc.get("name"))


def extend_fund_file(doc: dict, fill: Fill, aggregates: dict, as_of: str, sessions: List[str]) -> dict:
    """ETFIQ's per-fund file carried forward to as_of: daily rows, windows and streak. No unusual ranks."""
    known = [(r["d"], r["flow"]) for r in doc.get("daily") or []
             if r.get("flow") is not None and r["d"] in fill.flows and r["d"] not in fill.new_days][-OVERLAP_SESSIONS:]
    off = [d for d, flow in known if abs(fill.flows[d] - flow) > max(AGREE_FLOOR_USD, AGREE_SHARE * abs(flow))]
    if len(known) < MIN_OVERLAP or off:
        why = f"differs from ETFIQ on {', '.join(off)}" if off else f"only {len(known)} sessions to check against"
        raise SourceUnavailable(f"{fill.ticker}: {fill.source} {why}")

    out = copy.deepcopy(doc)
    out["asOf"] = as_of
    out["daily"] = [r for r in out["daily"] if r["d"] not in fill.new_days] + [
        {"d": d, "flow": fill.flows[d], "src": fill.source} for d in fill.new_days]
    by_day = {r["d"]: r.get("flow") for r in out["daily"]}
    for k in WINDOWS:
        span = _span(aggregates, k, sessions)
        have = [d for d in span if by_day.get(d) is not None]
        old = (doc.get("windows") or {}).get(k) or {}
        flow = sum(by_day[d] for d in have)
        out["windows"][k] = {
            "flow": flow, "heartbeat": old.get("heartbeat") if old.get("from") == span[0] else None,
            "days": len(have), "of": len(span), "from": span[0], "to": span[-1],
            "flowPct": _pct(flow, fill.assets.get(_before(span[0], sessions)))}
    out["streak"] = _streak(doc, fill)
    out["unusual"] = None  # a rank among the fund's own year is ETFIQ's to give
    return out


def _streak(doc: dict, fill: Fill) -> Optional[dict]:
    """The current run of one-way days: ETFIQ's, carried on or replaced by the new sessions."""
    old = doc.get("streak")
    run = dict(old) if isinstance(old, dict) and old.get("side") and old.get("to") == doc.get("asOf") else None
    for d in fill.new_days:
        flow = fill.flows[d]
        side = "in" if flow > 0 else "out" if flow < 0 else None
        if side is None:
            run = None
        elif run and run["side"] == side:
            run.update(days=run["days"] + 1, sessions=run["sessions"] + 1, to=d, flow=run["flow"] + flow)
        else:
            run = {"side": side, "days": 1, "sessions": 1, "from": d, "to": d, "flow": flow}
    return run
