"""ETF flow fallbacks: State Street and Yahoo stand in for funds ETFIQ is late on, or the run fails.

late_edition() takes a complete edition and removes State Street's last session from
it the way ETFIQ's files look when that issuer is late. Filling it must give the
complete edition back. Every share count and net-asset figure is synthetic: NAV is 1,
so a change in shares is the flow.
"""
from __future__ import annotations

import copy
import io
import json
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_etf_fund_flows import AS_OF, FakeClient, cfg, docs, fff, fixed_clock  # noqa: E402,F401 (fixtures)

import fallback_sources as fs  # noqa: E402  (test_etf_fund_flows puts etffundflows on the path)
from fallback_fill import fill_issuer  # noqa: E402

PREV = "2026-11-24"
SESSIONS = fff._nyse_sessions(date(2026, 10, 12), date(2026, 11, 25))
SHARES = 10**12
# SPY and XLK are the fixture edition's own one-day flows; ZZA and ZZB are made up.
LAST_DAY = {"SPY": -4814040718, "XLK": 306214787, "ZZA": 900_000_000, "ZZB": 0}
FLOWS = {t: {d: (i + 1) * 1_000_000 * (n % 7 - 3) for n, d in enumerate(SESSIONS)} | {AS_OF: LAST_DAY[t]}
         for i, t in enumerate(LAST_DAY)}
GROUPS = {"category": {"SPY": "Stocks", "XLK": "Stocks", "ZZA": "Bonds", "ZZB": "Bonds"},
          "desk": dict.fromkeys(LAST_DAY, "core"),
          "segment": {"SPY": "Stocks / U.S. large-cap blend", "XLK": "Stocks / Technology"}}


def counts_for(ticker, through=AS_OF, bump=0):
    out, shares = [], SHARES
    for d in SESSIONS:
        shares += FLOWS[ticker][d] + (bump if d == PREV else 0)
        if d <= through:
            out.append(fs.Count(d, 1.0, shares, shares))
    return out


class Street:
    """State Street's source, without the network."""

    name, issuer, url = "State Street", "State Street", "https://www.ssga.com/"

    def __init__(self, through=AS_OF, bump=0, down=False):
        self.through, self.bump, self.down = through, bump, down
        self.fund_names = {t: f"{t} fund" for t in LAST_DAY}

    def counts(self, ticker):
        if self.down:
            raise fs.SourceUnavailable("HTTP 503")
        return counts_for(ticker, self.through, self.bump)


class Yahoo:
    name, url = "Yahoo Finance", "https://finance.yahoo.com/"

    def __init__(self, counts=None):
        self._counts = counts or {}

    def counts(self, ticker):
        if ticker not in self._counts:
            raise fs.SourceUnavailable(f"{ticker}: no dated share counts")
        return self._counts[ticker]


def _span(d, k):
    w = d["aggregates.json"]["windows"][k]
    return [x for x in SESSIONS if w["from"] <= x <= w["to"]]


def _shift(d, tickers, days, sign):
    """Add (1) or take away (-1) those funds' flows on those days in every ETFIQ total, by hand."""
    agg, allg, series = d["aggregates.json"], d["series.json"]["groups"]["all"]["all"], d["series.json"]
    for t in tickers:
        scopes = [agg["net"]] + [agg["groups"][k][GROUPS[k][t]] for k in GROUPS if t in GROUPS[k]]
        for wins in scopes:
            for k in ("1D", "1W", "1M"):
                add = sign * sum(FLOWS[t][x] for x in _span(d, k) if x in days)
                for key in ("flow", "flowWithRoundTrips", "pctFlow"):
                    wins[k][key] += add
                if k == "1D":
                    wins[k]["withFlow"] += sign
                    wins[k]["startAssets"] += sign * counts_for(t, PREV)[-1].assets
        for i, x in enumerate(series["days"]):
            allg["cum"][i] += sign * sum(v for y, v in FLOWS[t].items() if y in days and series["days"][0] <= y <= x)
        for dates, key in ((series["weeks"], "weekly"), (series["months"], "monthly")):
            for y in days:
                i = max((i for i, s in enumerate(dates) if s <= y), default=None)
                if i is not None:
                    allg[key][i] += sign * FLOWS[t][y]
                    allg[f"{key}WithRoundTrips"][i] += sign * FLOWS[t][y]
        for p in agg["timeline"]["days"]["points"]:
            if p[0] in days:
                p[1] += sign * FLOWS[t][p[0]]
                p[3] += sign


def _row(ticker, flow):
    return {"ticker": ticker, "name": f"{ticker} fund", "issuer": "State Street", "flowUsd": flow, "roundTripUsd": 0,
            "flowPctOfStartNetAssets": 0.0, "status": "ok", "why": None}


def _file(docs, ticker, through):
    f = copy.deepcopy(docs["funds/ibit.json"])
    f.update(ticker=ticker, asOf=through, name=f"{ticker} fund", streak=None,
             daily=[{"d": d, "flow": FLOWS[ticker][d]} for d in SESSIONS if d <= through])
    for k in ("1D", "1W", "1M"):
        span = [d for d in _span(docs, k) if d <= through]
        f["windows"][k] = {"flow": sum(FLOWS[ticker][d] for d in span), "heartbeat": 0, "days": len(span),
                           "of": len(span), "from": span[0] if span else None, "to": through, "flowPct": 0.0}
    return f


@pytest.fixture
def full(docs):  # noqa: F811
    """The fixture edition with State Street's group lists, two more of its funds, and their files."""
    d = copy.deepcopy(docs)
    agg, idx = d["aggregates.json"], d["index.json"]
    issuer = {k: {"order": {"inflows": list(LAST_DAY), "outflows": []}} for k in ("1D", "1W", "1M")}
    agg["groups"]["issuer"] = {"State Street": issuer}
    for kind, where in GROUPS.items():
        for t, name in where.items():
            agg["groups"][kind][name]["1W"].setdefault("order", {"inflows": [], "outflows": []})["inflows"].append(t)
    for t in LAST_DAY:
        idx["funds"][t] = {"coverage": "daily", "lastDaily": AS_OF}
    _shift(d, ["ZZA", "ZZB"], set(SESSIONS), 1)
    d["daily/latest.json"]["funds"] += [_row("ZZA", LAST_DAY["ZZA"]), _row("ZZB", 0)]
    total = d["daily/latest.json"]["total"]
    for k in ("flowUsd", "flowWithRoundTripsUsd", "inflowsUsd"):
        total[k] += LAST_DAY["ZZA"]
    total["funds"] += 2
    total["fundsIn"] += 1
    entry = {"t": "ZZA", "flow": LAST_DAY["ZZA"], "heartbeat": 0, "complete": True, "issuer": "State Street"}
    agg["top"]["1D"]["inflows"] = sorted([*agg["top"]["1D"]["inflows"], entry], key=lambda e: -e["flow"])
    for k in ("1W", "1M"):
        issuer[k]["flowWithRoundTrips"] = sum(FLOWS[t][x] for t in LAST_DAY for x in _span(d, k))
    # the fixture's asset figures are made up, so restate its percentages on them
    for g in [{"": agg["net"]}, *(agg["groups"][k] for k in GROUPS)]:
        for wins in g.values():
            for k in ("1D", "1W", "1M"):
                wins[k]["startAssets"] = 10**13
                wins[k]["flowPct"] = round(100 * wins[k]["pctFlow"] / 10**13, 2)
    assert agg["net"]["1D"]["flowPct"] and agg["net"]["1W"]["flowPct"]
    for t in ("SPY", "XLK"):
        d[f"funds/{t.lower()}.json"] = _file(d, t, AS_OF)
    return d


def late_edition(full):
    """full as ETFIQ would publish it before State Street's last session arrived."""
    d = copy.deepcopy(full)
    agg, latest = d["aggregates.json"], d["daily/latest.json"]
    _shift(d, LAST_DAY, {AS_OF}, -1)
    latest["funds"] = [f for f in latest["funds"] if f["ticker"] not in LAST_DAY]
    for t, flow in LAST_DAY.items():
        d["index.json"]["funds"][t]["lastDaily"] = PREV
        for k in ("flowUsd", "flowWithRoundTripsUsd", "inflowsUsd" if flow > 0 else "outflowsUsd"):
            latest["total"][k] -= flow
        latest["total"]["funds"] -= 1
        if flow:
            latest["total"]["fundsIn" if flow > 0 else "fundsOut"] -= 1
    for k in ("1W", "1M"):
        agg["groups"]["issuer"]["State Street"][k]["flowWithRoundTrips"] -= sum(LAST_DAY.values())
    for side in ("inflows", "outflows"):
        agg["top"]["1D"][side] = [e for e in agg["top"]["1D"][side] if e["t"] not in LAST_DAY]
    agg["net"]["1D"]["flowAssetsPct"] = 43.1
    for t in ("SPY", "XLK"):
        d[f"funds/{t.lower()}.json"] = _file(d, t, PREV)
    return d


@pytest.fixture
def tracked(cfg):  # noqa: F811
    cfg["barometer"] = [{"ticker": t, "group": "test"} for t in ("SPY", "XLK", "IBIT")]
    cfg["crypto"]["tickers"] = ["IBIT"]
    return cfg


def run(docs, cfg, out, sources, **kw):  # noqa: F811
    assert fff.collect(FakeClient(docs), cfg, None, out, sources=sources, **kw) == 0
    return (json.loads((out / "etf_flows_latest.json").read_text()),
            json.loads((out / "etf_flows_history.json").read_text()))


def test_state_street_brings_a_late_edition_up_to_the_complete_one(tmp_path, full, tracked):
    want, want_h = run(full, tracked, tmp_path / "full", [Street(), Yahoo()])
    got, got_h = run(late_edition(full), tracked, tmp_path / "late", [Street(), Yahoo()])

    assert want["meta"]["fallbacks"] == []
    assert got["meta"]["fallbacks"] == [{"source": "State Street", "url": "https://www.ssga.com/", "funds": 4,
                                         "sessions": [AS_OF]}]
    for k in ("1D", "1W", "1M"):
        for key in ("flow_usd", "round_trip_usd", "funds_with_flow", "flow_pct"):
            assert got["headline"]["windows"][k][key] == want["headline"]["windows"][k][key], (k, key)
    assert got["headline"]["day"] == want["headline"]["day"]
    assert got["headline"]["lead"] is None and want["headline"]["lead"]  # ETFIQ's sentence states its own total
    for part in ("categories", "desks"):
        for g, w in zip(got[part], want[part]):
            for k in ("1D", "1W", "1M"):
                for key in ("flow_usd", "funds_with_flow", "flow_pct"):
                    assert g["windows"][k][key] == w["windows"][k][key], (g["id"], k, key)
    assert got["rotation"]["regions"]["buckets"] == want["rotation"]["regions"]["buckets"]
    for side in ("inflows", "outflows"):
        assert [(m["ticker"], m["flow_usd"]) for m in got["top_movers"]["1D"][side]] == \
            [(m["ticker"], m["flow_usd"]) for m in want["top_movers"]["1D"][side]]
    for part in ("daily", "weekly", "monthly"):
        assert got_h[part] == want_h[part]
    assert got_h["barometer"] == want_h["barometer"]

    spy = {f["ticker"]: f for f in got["barometer"]["funds"]}["SPY"]
    full_spy = {f["ticker"]: f for f in want["barometer"]["funds"]}["SPY"]
    assert spy["data_source"] == "State Street" and full_spy["data_source"] == "ETFIQ"
    assert spy["day"]["flow_usd"] == LAST_DAY["SPY"] and spy["status"] == "ok"
    for k in ("1W", "1M"):
        assert spy["windows"][k]["flow_usd"] == full_spy["windows"][k]["flow_usd"]
        assert spy["windows"][k]["complete"] is True and spy["windows"][k]["to"] == AS_OF
    assert (spy["streak"]["side"], spy["streak"]["to"]) == ("out", AS_OF)
    assert spy["unusual"] is None  # a rank is ETFIQ's to give
    assert "State Street" in got["cite"]["derived_fields"]


def test_no_fallback_figures_leak_issuer_data(tmp_path, full, tracked):
    got, hist = run(late_edition(full), tracked, tmp_path / "late", [Street()])
    text = json.dumps([got, hist])
    assert not [c for t in LAST_DAY for c in counts_for(t) if str(int(c.shares)) in text]


@pytest.mark.parametrize("sources, needle", [
    ([], "SPY, XLK still behind"),
    ([Street(down=True), Yahoo()], "HTTP 503"),
    ([Street(through=PREV), Yahoo()], "no 2026-11-25 reading"),
    ([Street(bump=50_000_000_000), Yahoo()], "does not reproduce ETFIQ"),
    ([Yahoo()], "no dated share counts"),
], ids=["no-sources", "state-street-down", "state-street-stale", "state-street-disagrees", "yahoo-only"])
def test_a_fund_still_stale_after_every_source_fails_and_writes_nothing(tmp_path, full, tracked, capsys, sources, needle):
    out = tmp_path / "out"
    with pytest.raises(fff.SourceError, match=needle):
        fff.collect(FakeClient(late_edition(full)), tracked, None, out, sources=sources)
    assert "::error::" in capsys.readouterr().err
    assert not out.exists()


def test_a_refused_source_leaves_the_totals_alone(full):
    d = late_edition(full)
    parts = [d[k] for k in ("daily/latest.json", "aggregates.json", "index.json", "series.json")]
    before = copy.deepcopy(parts)
    with pytest.raises(fs.SourceUnavailable):
        fill_issuer(Street(bump=50_000_000_000), *parts, AS_OF, SESSIONS)
    assert parts == before


def test_nothing_is_fetched_when_no_state_street_fund_is_late(tmp_path, full, tracked):
    street = Street(down=True)  # would raise if it were asked
    got, _ = run(full, tracked, tmp_path / "out", [street, Yahoo()])
    assert got["meta"]["fallbacks"] == []


def test_yahoo_fills_a_fund_only_with_dated_counts_that_match_etfiq(tmp_path, full, tracked):
    late = copy.deepcopy(full)
    late["funds/xlk.json"] = _file(full, "XLK", PREV)
    late["daily/latest.json"]["funds"] = [f for f in late["daily/latest.json"]["funds"] if f["ticker"] != "XLK"]
    good = counts_for("XLK")
    got, _ = run(late, tracked, tmp_path / "ok", [Yahoo({"XLK": good})])
    xlk = {f["ticker"]: f for f in got["barometer"]["funds"]}["XLK"]
    assert xlk["data_source"] == "Yahoo Finance" and xlk["day"]["flow_usd"] == LAST_DAY["XLK"]
    assert got["meta"]["fallbacks"][0]["funds"] == 1

    # a count that never moves, like a month-end figure, does not reproduce ETFIQ's days
    frozen = [fs.Count(c.d, 1.0, SHARES * 1.5 if c.d >= PREV else c.shares) for c in good]
    with pytest.raises(fff.SourceError, match="XLK"):
        fff.collect(FakeClient(late), tracked, None, tmp_path / "bad", sources=[Yahoo({"XLK": frozen})])


def test_stale_allowance_and_day_coverage_are_configurable(tmp_path, full, tracked):
    late = copy.deepcopy(full)
    late["funds/xlk.json"] = _file(full, "XLK", PREV)
    tracked["fallback"]["max_stale_funds"] = 1
    got, _ = run(late, tracked, tmp_path / "ok", [])
    assert {f["ticker"]: f for f in got["barometer"]["funds"]}["XLK"]["windows"] == {"1W": None, "1M": None}
    late["aggregates.json"]["net"]["1D"]["flowAssetsPct"] = 43.1
    with pytest.raises(fff.SourceError, match="covers 43.1% of US ETF assets"):
        fff.collect(FakeClient(late), tracked, None, tmp_path / "thin", sources=[])


# --- share counts to flows ---------------------------------------------------------


def test_flows_need_two_consecutive_sessions_and_ignore_splits():
    c = fs.Count
    days = ["2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25"]
    assert fs.flows_from_counts([c(days[0], 10, 100), c(days[1], 11, 105)], days) == {days[1]: 50}
    # a gap: the next count covers two sessions, so neither day gets a flow
    assert fs.flows_from_counts([c(days[0], 10, 100), c(days[2], 11, 105)], days) == {}
    # 2-for-1 and 1-for-2 splits change the count with no money moving
    assert fs.flows_from_counts([c(days[0], 10, 100), c(days[1], 5, 200)], days) == {}
    assert fs.flows_from_counts([c(days[0], 10, 100), c(days[1], 20, 50)], days) == {}


# --- State Street's workbook ----------------------------------------------------------


def workbook(ticker="ZZA", header=fs.StateStreetSource.HEADER, rows=(("25-Nov-2026", 2, 50, 100), ("24-Nov-2026", 2, 40, 80))):
    from openpyxl import Workbook
    wb = Workbook()
    for r in [("Fund Name:", "State Street® ZZA ETF"), ("Ticker Symbol:", ticker), tuple(header), *rows, (None,), ("Notes",)]:
        wb.active.append(r)
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def street_source(**kw):
    return fs.StateStreetSource("https://www.ssga.com/x", "ua", sleep=lambda s: None, **kw)


def test_workbook_is_read_oldest_first_with_text_or_number_cells():
    s = street_source()
    want = [fs.Count("2026-11-24", 2, 40, 80), fs.Count("2026-11-25", 2, 50, 100)]
    assert s.parse(workbook(), "ZZA") == want
    assert s.fund_names["ZZA"] == "State Street ZZA ETF"
    assert s.parse(workbook(rows=(("25-Nov-2026", "2", "50", "1E2"), ("24-Nov-2026", "2", "40", "80"))), "ZZA") == want


@pytest.mark.parametrize("content, why", [
    (b"<html>blocked</html>", "not a workbook"),
    (b"PK broken", "unreadable"),
    (workbook(ticker="SPY"), "is for SPY"),
    (workbook(header=("Date", "NAV", "Net Assets", "Shares")), "columns"),
    (workbook(rows=(("25-Nov-2026", 2, 50, 999),)), "not net assets"),
    (workbook(rows=()), "no dated rows"),
], ids=["html", "damaged", "other-fund", "new-columns", "inconsistent", "empty"])
def test_an_unexpected_workbook_is_refused(content, why):
    with pytest.raises(fs.SourceUnavailable, match=why):
        street_source().parse(content, "ZZA")


def test_state_street_retries_a_server_error_once_but_not_a_missing_file(monkeypatch):
    calls = []

    class R:
        def __init__(self, code):
            self.status_code, self.content = code, workbook()
    codes = iter([503, 200, 404])
    monkeypatch.setattr(fs.requests, "get", lambda url, **k: calls.append(url) or R(next(codes)))
    s = street_source()
    assert s.counts("ZZA")[-1].d == "2026-11-25"
    with pytest.raises(fs.SourceUnavailable, match="404"):
        s.counts("ZZA")
    assert calls == ["https://www.ssga.com/x/navhist-us-en-zza.xlsx"] * 3


# --- Yahoo ----------------------------------------------------------------------------


class FakeTicker:
    def __init__(self, shares=None, closes=None, info=None):
        self.info, self._shares, self._closes = info or {}, shares, closes

    def get_shares_full(self, start=None):
        return self._shares

    def history(self, **k):
        return {"Close": self._closes}


def test_yahoo_without_dated_counts_is_unavailable_whatever_its_net_assets_say():
    s = fs.YahooSource(lambda t: FakeTicker(info={"totalAssets": 783.6e9, "navPrice": 738.69}))
    assert s.snapshot("SPY")["totalAssets"] == 783.6e9
    with pytest.raises(fs.SourceUnavailable, match="month-end only"):
        s.counts("SPY")


def test_yahoo_dated_counts_are_paired_with_that_days_close():
    import pandas as pd
    i = pd.to_datetime(["2026-11-24", "2026-11-25"])
    s = fs.YahooSource(lambda t: FakeTicker(pd.Series([10, 12], i), pd.Series([5.0, 6.0], i)))
    assert s.counts("QQQ") == [fs.Count("2026-11-24", 5.0, 10.0), fs.Count("2026-11-25", 6.0, 12.0)]


def test_sources_come_from_the_config_in_order_and_can_be_switched_off(cfg):  # noqa: F811
    assert [s.name for s in fff.build_sources(cfg)] == ["State Street", "Yahoo Finance"]
    assert [s.name for s in fff.build_sources(cfg, ["state_street"])] == ["Yahoo Finance"]
