#!/usr/bin/env python3
"""Pull from every ETF flow source and drill the fallbacks. Writes and publishes nothing.

Run by etf-fund-flows.yml with mode=test-fallbacks, or by hand. Exit 1 when a source cannot be
pulled or a drill gives the wrong answer.

1. Pull: ETFIQ's edition, State Street's workbooks and Yahoo's fields, with what each is dated.
2. Backtest: cut the last sessions off ETFIQ's file for every tracked State Street fund, rebuild
   them from State Street, and compare with what ETFIQ really published.
3. Live run: the collector on today's edition with every source.
4. Fail closed: the same edition with one tracked fund behind and State Street switched off must
   raise and write nothing.
"""
from __future__ import annotations

import argparse
import copy
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_etf_fund_flows as fff  # noqa: E402
from fallback_fill import extend_fund_file, Fill, group_members  # noqa: E402
from fallback_sources import SourceUnavailable, StateStreetSource, YahooSource, flows_from_counts  # noqa: E402

CUT_SESSIONS = 3
YAHOO_SAMPLE = ("SPY", "XLK", "QQQ", "BITB", "SOXL")


class Replay:
    """Serves each ETFIQ file once from the network, then from memory; edits stand in for a late source."""

    def __init__(self, client):
        self.client, self.docs = client, {}

    @property
    def requests(self):
        return self.client.requests

    def get_json(self, path):
        if path not in self.docs:
            self.docs[path] = self.client.get_json(path)
        return copy.deepcopy(self.docs[path])


class Cached:
    """A fallback source that reads each fund once, so the drills do not repeat 176 downloads."""

    def __init__(self, source):
        self._source, self._seen = source, {}

    def __getattr__(self, name):
        return getattr(self._source, name)

    def counts(self, ticker):
        if ticker not in self._seen:
            self._seen[ticker] = self._source.counts(ticker)
        return self._seen[ticker]


def cut(doc: dict, sessions: list, n: int = CUT_SESSIONS) -> dict:
    """ETFIQ's per-fund file as it stood n sessions earlier: older asOf, daily rows and streak."""
    out = copy.deepcopy(doc)
    out["asOf"] = [d for d in sessions if d <= doc["asOf"]][-n - 1]
    out["daily"] = [r for r in out["daily"] if r["d"] <= out["asOf"]]
    out["streak"] = None
    return out


def backtest(doc: dict, counts: list, aggregates: dict, sessions: list, source: str) -> list:
    """Differences between ETFIQ's file and the same file rebuilt from the source's counts."""
    as_of, short = doc["asOf"], cut(doc, sessions)
    new = [d for d in sessions if short["asOf"] < d <= as_of]
    flows = flows_from_counts(counts, sessions)
    if any(d not in flows for d in new):
        return [f"no reading for {', '.join(d for d in new if d not in flows)}"]
    spans = copy.deepcopy(aggregates)
    for w in spans["windows"].values():
        w["to"] = min(w["to"], as_of)
        w["from"] = min(w["from"], as_of)
    built = extend_fund_file(short, Fill(doc["ticker"], source, flows, {c.d: c.assets for c in counts}, new),
                             spans, as_of, sessions)
    theirs, bad = {r["d"]: r.get("flow") for r in doc["daily"]}, []
    for r in built["daily"][-len(new):]:
        if theirs.get(r["d"]) is None or abs(r["flow"] - theirs[r["d"]]) > 2:
            bad.append(f"{r['d']} {r['flow']} against {theirs.get(r['d'])}")
    for k in ("1W", "1M"):
        w = doc["windows"].get(k) or {}
        if w.get("from") == built["windows"][k]["from"] and w.get("flow") is not None:
            if abs(built["windows"][k]["flow"] - w["flow"]) > 25:
                bad.append(f"{k} {built['windows'][k]['flow']} against {w['flow']}")
            if w.get("flowPct") is not None and abs((built["windows"][k]["flowPct"] or 0) - w["flowPct"]) > 0.02:
                bad.append(f"{k} {built['windows'][k]['flowPct']}% against {w['flowPct']}%")
    return bad


def main(argv=None) -> int:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default=str(here / "config.yml"))
    cfg = yaml.safe_load(Path(ap.parse_args(argv).config).read_text())
    problems = []

    def verdict(ok: bool, text: str) -> None:
        print(f"{'✅' if ok else '❌'} {text}")
        if not ok:
            problems.append(text)

    print("== 1. Pull from each source")
    e = cfg["etfiq"]
    etfiq = Replay(fff.EtfiqClient(e["base_url"], e["user_agent"], float(e["min_interval_seconds"])))
    aggregates, index = etfiq.get_json("aggregates.json"), etfiq.get_json("index.json")
    as_of = etfiq.get_json("daily/latest.json")["asOf"]
    sessions = fff._nyse_sessions(date.fromisoformat(aggregates["windows"]["1M"]["from"]) - timedelta(days=14),
                                  date.fromisoformat(as_of))
    verdict(True, f"ETFIQ: edition {as_of}, one-day totals cover {aggregates['net']['1D'].get('flowAssetsPct')}% of assets")

    sources = [Cached(s) for s in fff.build_sources(cfg)]
    street = next(s for s in sources if isinstance(s._source, StateStreetSource))
    yahoo = next(s for s in sources if isinstance(s._source, YahooSource))
    funds = sorted(t for t in group_members(aggregates["groups"]["issuer"][street.issuer])
                   if (index["funds"].get(t) or {}).get("coverage") == "daily")
    newest, failed = {}, []
    for t in funds:
        try:
            newest[t] = street.counts(t)[-1].d
        except SourceUnavailable as err:
            failed.append(str(err))
    current = sum(1 for d in newest.values() if d >= as_of)
    verdict(current >= 0.95 * len(funds), f"State Street: {len(newest)} of {len(funds)} funds read, {current} current "
            f"for {as_of}, newest {max(newest.values(), default='none')}" + (f"; first failure {failed[0]}" if failed else ""))

    for t in YAHOO_SAMPLE:
        try:
            s = yahoo.snapshot(t)
            verdict(bool(s["navPrice"]), f"Yahoo {t}: NAV {s['navPrice']}, net assets {s['totalAssets']}, "
                                         f"undated share count {s['sharesOutstanding']}")
            if t in newest and s["totalAssets"]:
                real = street.counts(t)[-1].assets
                print(f"     net assets are {100 * (s['totalAssets'] / real - 1):+.1f}% from State Street's {newest[t]} figure")
        except SourceUnavailable as err:
            verdict(False, f"Yahoo {err}")
        try:
            print(f"     dated share counts through {yahoo.counts(t)[-1].d}")
        except SourceUnavailable as err:
            print(f"     cannot stand in: {err}")

    print("== 2. Backtest State Street against ETFIQ")
    wanted = fff.wanted_fund_files(cfg, index)
    for t in [t for t in wanted if t in newest]:
        doc = etfiq.get_json(f"funds/{t.lower()}.json")
        try:
            bad = backtest(doc, street.counts(t), aggregates, sessions, street.name)
        except SourceUnavailable as err:
            bad = [str(err)]
        verdict(not bad, f"{t}: last {CUT_SESSIONS} sessions to {doc['asOf']} rebuilt" + (f"; {'; '.join(bad)}" if bad else ", identical"))

    with tempfile.TemporaryDirectory() as tmp:
        print("== 3. Live run with every source")
        out = Path(tmp) / "live"
        try:
            fff.collect(etfiq, cfg, None, out, sources=sources)
            print("   a full run would publish this edition")
        except fff.SourceError as err:
            print(f"   a full run would fail and publish nothing: {err}")
            verdict(not out.exists(), "nothing was written")

        print("== 4. One tracked fund behind, State Street switched off")
        late = Replay(etfiq)
        spy = late.get_json("funds/spy.json")
        late.docs["funds/spy.json"] = cut(spy, sessions, 1) if spy["asOf"] == as_of else spy
        out = Path(tmp) / "closed"
        try:
            fff.collect(late, cfg, None, out, sources=[yahoo])
            verdict(False, "the run published with SPY behind the edition")
        except fff.SourceError as err:
            verdict("SPY" in str(err) and not out.exists(), f"refused, nothing written: {str(err)[:300]}")

    print(f"{'❌ ' + str(len(problems)) + ' problem(s)' if problems else '✅ every source pulled and every drill passed'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
