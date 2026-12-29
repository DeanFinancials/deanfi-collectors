"""ETF fund flows from ETFIQ: licence exclusions, status handling, skips and guards.

Fixtures in tests/fixtures/etfiq/ are trimmed cuts of real ETFIQ files (edition
2026-11-25); series.json's running total is rebased to start at the cut. Every
issuer-published value in them (net assets, assets) is synthetic: the field
names stay so the tests can show those fields never reach an output, but the
numbers are made up (9/8/7/6 followed by zeros and a counter). Flows are
ETFIQ's. The cut predates ETFIQ's schema change of 2026-12-24 (daily 2, the rest
4), so its totals are restated by ETFIQ's published rule: round trips leave
`flow` and are named in `roundTrips`; percentages and the lead are as first
published. No network: the client is faked.
"""
from __future__ import annotations

import copy
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "etfiq"
sys.path.insert(0, str(REPO_ROOT / "etffundflows"))

import fetch_etf_fund_flows as fff  # noqa: E402

AS_OF = "2026-11-25"
# A fixed clock for every run: Sat 2026-11-28, so the last completed NYSE
# session is Fri 11-27 and the fixture edition (11-25) is one session behind.
NOW = datetime(2026, 11, 28, 16, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(fff, "_now", lambda: NOW)
PATHS = {
    "daily/latest.json": "latest.json",
    "aggregates.json": "aggregates.json",
    "index.json": "index.json",
    "series.json": "series.json",
    "funds/ibit.json": "fund_ibit.json",
}


def load(name):
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def docs():
    return {path: load(name) for path, name in PATHS.items()}


@pytest.fixture
def cfg():
    c = yaml.safe_load((REPO_ROOT / "etffundflows" / "config.yml").read_text())
    c["barometer"] = [{"ticker": t, "group": "test"} for t in
                      ("SPY", "IVV", "AMYY", "DRAL", "VOO", "FBTC", "BITB", "IBIT")]
    return c


class FakeClient:
    """Serves the fixtures. A per-fund file with no fixture of its own is IBIT's file
    relabelled, so a run sees every wanted fund file unless fund_files=False."""

    def __init__(self, docs, fail=(), fund_files=True, relabel=True):
        self.docs, self.fail, self.calls = docs, set(fail), []
        self.fund_files, self.relabel = fund_files, relabel

    @property
    def requests(self):
        return len(self.calls)

    def get_json(self, path):
        self.calls.append(path)
        if path in self.fail:
            raise fff.SourceError(f"{path}: HTTP 404")
        if path not in self.docs:
            if not (self.fund_files and path.startswith("funds/") and "funds/ibit.json" in self.docs):
                raise fff.SourceError(f"{path}: HTTP 404")
            doc = copy.deepcopy(self.docs["funds/ibit.json"])
            if self.relabel:
                doc["ticker"] = path[len("funds/"):-len(".json")].upper()
            return doc
        return copy.deepcopy(self.docs[path])


def build(docs, cfg):
    return fff.build_latest(docs["daily/latest.json"], docs["aggregates.json"], docs["index.json"],
                            {"IBIT": docs["funds/ibit.json"]}, cfg, "2026-11-28T03:30:00Z", "2026-11-24")


def build_hist(docs, cfg):
    return fff.build_history(docs["series.json"], docs["aggregates.json"], docs["index.json"],
                             {"IBIT": docs["funds/ibit.json"]}, cfg, "2026-11-28T03:30:00Z",
                             ["IBIT", "ETHA"])


def snapshot(d: Path):
    return {p.relative_to(d).as_posix(): p.read_bytes() for p in sorted(d.rglob("*")) if p.is_file()}


# --- licence --------------------------------------------------------------------------


def _keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _keys(v)


def test_no_issuer_fields_anywhere_in_outputs(docs, cfg):
    latest = docs["daily/latest.json"]
    issuer_values = {str(f["startNetAssetsUsd"]) for f in latest["funds"] if f.get("startNetAssetsUsd")}
    issuer_values.add(str(latest["total"]["startNetAssetsUsd"]))
    issuer_values.add(str(docs["aggregates.json"]["universe"]["assets"]))
    assert issuer_values  # the fixtures do carry the fields we must drop

    for payload in (build(docs, cfg), build_hist(docs, cfg)):
        bad = [k for k in _keys(payload)
               if any(s in k.lower() for s in ("nav", "netassets", "net_assets", "startassets",
                                                "start_assets", "shares", "aum"))]
        assert bad == []
        text = json.dumps(payload)
        assert not [v for v in issuer_values if v in text]


def test_forbidden_key_check_skips_ticker_keys_only_where_told():
    fff.assert_no_forbidden_keys({"barometer": {"NAVY": [{"flow_usd": 1}]}}, ticker_maps=("$.barometer",))
    with pytest.raises(ValueError):
        fff.assert_no_forbidden_keys({"barometer": {"NAVY": [{"nav": 1}]}}, ticker_maps=("$.barometer",))
    with pytest.raises(ValueError):
        fff.assert_no_forbidden_keys({"other": {"NAVY": 1}}, ticker_maps=("$.barometer",))


def test_complete_is_null_when_sessions_with_data_is_unknown(docs, cfg):
    del docs["funds/ibit.json"]["windows"]["1W"]["days"]
    ibit = next(f for f in build(docs, cfg)["barometer"]["funds"] if f["ticker"] == "IBIT")
    assert ibit["windows"]["1W"]["complete"] is None


def test_forbidden_key_check_rejects_issuer_fields():
    for key in ("navDate", "startNetAssetsUsd", "start_assets", "shares_outstanding", "aum"):
        with pytest.raises(ValueError):
            fff.assert_no_forbidden_keys({"ok": [{key: 1}]})
    fff.assert_no_forbidden_keys({"flow_usd": 1, "coverage_assets_pct": 2, "top_share": 0.01})


def test_every_output_carries_attribution(docs, cfg):
    for payload in (build(docs, cfg), build_hist(docs, cfg)):
        src = payload["source"]
        assert src["publisher"] == "ETFIQ"
        assert src["license_url"] == "https://etfiq.com/license/"
        assert src["cite_as"].startswith("ETFIQ") and src["as_of"] == AS_OF
        assert src["url"].startswith("https://etfiq.com/")
        assert payload["_README"]


# --- status and nulls -----------------------------------------------------------------


def test_only_ok_rows_carry_a_one_day_flow(docs, cfg):
    funds = {f["ticker"]: f for f in build(docs, cfg)["barometer"]["funds"]}
    assert funds["SPY"]["status"] == "ok" and funds["SPY"]["day"]["flow_usd"] == -4814040718
    assert funds["AMYY"]["status"] == "spans-sessions"
    assert funds["AMYY"]["why"]
    assert funds["DRAL"]["status"] == "held"
    for t in ("AMYY", "DRAL"):
        assert funds[t]["day"] == {"flow_usd": None, "round_trip_usd": None, "flow_pct": None}


def test_spans_sessions_row_with_a_number_still_gets_no_flow(docs, cfg):
    row = next(f for f in docs["daily/latest.json"]["funds"] if f["ticker"] == "AMYY")
    row["flowUsd"] = 123456789  # a count covering several sessions is not a one-day flow
    amyy = next(f for f in build(docs, cfg)["barometer"]["funds"] if f["ticker"] == "AMYY")
    assert amyy["day"]["flow_usd"] is None


def test_missing_values_stay_null_never_zero(docs, cfg):
    stocks = docs["aggregates.json"]["groups"]["category"]["Stocks"]["1W"]
    del stocks["flowPct"]
    del stocks["flow"]
    out = build(docs, cfg)
    row = next(r for r in out["categories"] if r["id"] == "Stocks")
    assert row["windows"]["1W"]["flow_pct"] is None
    assert row["windows"]["1W"]["flow_usd"] is None
    # a segment the config names but ETFIQ did not publish: no window, not zeros
    sectors = {r["segment"]: r for r in out["rotation"]["sectors"]["rows"]}
    assert sectors["Stocks / Energy"]["windows"] == {"1W": None, "1M": None}


def test_region_bucket_sums_only_published_segments(docs, cfg):
    out = build(docs, cfg)
    buckets = {b["id"]: b for b in out["rotation"]["regions"]["buckets"]}
    seg = docs["aggregates.json"]["groups"]["segment"]
    # U.S. holds the size/style grid and the sector segments; two are in the fixture
    assert buckets["us"]["windows"]["1W"]["flow_usd"] == (
        seg["Stocks / U.S. large-cap blend"]["1W"]["flow"] + seg["Stocks / Technology"]["1W"]["flow"])
    assert buckets["us"]["windows"]["1W"]["segments_with_data"] == 2
    assert buckets["us"]["windows"]["1W"]["sessions"] == 5
    assert buckets["developed_international"]["windows"]["1W"]["flow_usd"] is None
    assert buckets["developed_international"]["windows"]["1W"]["segments_with_data"] == 0
    unbucketed = [r["segment"] for r in out["rotation"]["regions"]["unbucketed"]]
    assert "Stocks / Asia-Pacific excluding Japan" in unbucketed


def test_segment_with_null_flow_is_not_counted_as_data(docs, cfg):
    docs["aggregates.json"]["groups"]["segment"]["Stocks / Technology"]["1W"]["flow"] = None
    us = {b["id"]: b for b in build(docs, cfg)["rotation"]["regions"]["buckets"]}["us"]
    assert us["windows"]["1W"]["segments_with_data"] == 1


# --- headline, coverage, order date --------------------------------------------------


def test_headline_windows_and_coverage(docs, cfg):
    out = build(docs, cfg)
    h = out["headline"]
    assert h["as_of"] == AS_OF and h["order_date"] == "2026-11-24"
    assert h["windows"]["1D"]["flow_usd"] == docs["daily/latest.json"]["total"]["flowUsd"]
    assert h["windows"]["1W"]["sessions"] == 5
    assert set(h["windows"]) == {"1D", "1W", "1M"}
    cov = out["coverage"]
    assert cov["daily_assets_pct"] == 57.5
    excluded = [e["issuer"] for e in cov["excluded_issuers"]]
    assert "Vanguard" in excluded and "Fidelity" in excluded
    assert "iShares" not in excluded
    assert "about 58%" in cov["statement"] and "Vanguard" in cov["statement"]


def test_totals_leave_round_trips_out_and_show_them(docs, cfg):
    """ETFIQ schemaVersion 4: a total's flow excludes round trips; roundTrips names them."""
    out, hist = build(docs, cfg), build_hist(docs, cfg)
    assert out["meta"]["schema_version"] == hist["meta"]["schema_version"] == 3
    agg, allg = docs["aggregates.json"], docs["series.json"]["groups"]["all"]["all"]
    stocks = next(r for r in out["categories"] if r["id"] == "Stocks")
    checked = 0
    for got, src in [(out["headline"]["windows"], agg["net"]),
                     (stocks["windows"], agg["groups"]["category"]["Stocks"])]:
        for k in ("1D", "1W", "1M"):
            assert got[k]["flow_usd"] == src[k]["flow"]
            assert got[k]["round_trip_usd"] == src[k]["roundTrips"]
            assert got[k]["flow_usd"] + got[k]["round_trip_usd"] == src[k]["flowWithRoundTrips"]
            checked += bool(src[k]["roundTrips"])
    assert checked  # some fixture windows do carry round trips
    for rows, key in ((hist["weekly"], "weekly"), (hist["monthly"], "monthly")):
        assert [r["flow_usd"] for r in rows] == allg[key]
        assert [r["round_trip_usd"] for r in rows] == allg[f"{key}RoundTrips"]


@pytest.mark.parametrize("as_of, order", [
    ("2026-11-25", "2026-11-24"),
    ("2026-11-27", "2026-11-25"),  # Thanksgiving (Nov 26) is not a session
    ("2026-11-30", "2026-11-27"),  # Monday's flows: Friday's half-day orders
    ("2026-01-05", "2026-01-02"),  # across New Year's Day and a weekend
])
def test_order_date_is_previous_nyse_session(as_of, order):
    assert fff.order_date_for(as_of) == order


# --- top movers ---------------------------------------------------------------------


def test_top_movers_leave_out_round_trips_and_non_ok_rows(docs, cfg):
    top = docs["aggregates.json"]["top"]
    top["1D"]["outflows"].insert(0, {"t": "SOXS", "flow": -333158500, "heartbeat": -333158500,
                                     "complete": True, "flowPct": -23.32, "startAssets": 1, "desk": "leverage"})
    top["1D"]["inflows"].insert(0, {"t": "AMYY", "flow": 9, "heartbeat": 0, "complete": True})
    top["1W"]["inflows"].insert(1, {"t": "RTX1", "flow": 5, "heartbeat": 107852000, "complete": True})
    # a big flow with a small round trip stays, in ETFIQ's order, with its round trip shown
    top["1W"]["outflows"].insert(1, {"t": "TCAF", "flow": -3149914000, "heartbeat": 107852000,
                                     "complete": True, "flowPct": -27.9})
    cfg["top_movers"]["count"] = 3
    movers = build(docs, cfg)["top_movers"]

    out_1d = [r["ticker"] for r in movers["1D"]["outflows"]]
    # SOXX and XLV are not rows in the trimmed edition, so they are left out as well
    assert out_1d == ["SPY", "IWM"]
    assert "AMYY" not in [r["ticker"] for r in movers["1D"]["inflows"]]
    reasons = {(e["ticker"], e["reason"]) for e in movers["1D"]["excluded"]}
    assert ("SOXS", "round_trip") in reasons
    assert ("AMYY", "status spans-sessions") in reasons
    assert ("SOXX", "status not in edition") in reasons
    assert "RTX1" not in [r["ticker"] for r in movers["1W"]["inflows"]]
    out_1w = movers["1W"]["outflows"]
    assert [r["ticker"] for r in out_1w][:2] == ["SPY", "TCAF"]
    assert out_1w[1]["round_trip_usd"] == 107852000
    assert movers["1W"]["sessions"] == 5 and movers["1D"]["sessions"] == 1
    assert [r["rank"] for r in movers["1W"]["inflows"]] == [1, 2, 3]
    assert "startAssets" not in json.dumps(movers)


# --- barometer and crypto -----------------------------------------------------------


def test_barometer_drops_funds_without_daily_coverage(docs, cfg):
    b = build(docs, cfg)["barometer"]
    kept = [f["ticker"] for f in b["funds"]]
    assert kept == ["SPY", "IVV", "AMYY", "DRAL", "BITB", "IBIT"]
    assert {d["ticker"]: d["coverage"] for d in b["dropped"]} == {"VOO": "monthly", "FBTC": "not covered"}
    assert any(p["for"] == "VOO" and p["use"] == ["IVV", "SPY"] for p in b["proxies"])


def test_daily_covered_fund_missing_from_edition_is_shown_without_a_flow(docs, cfg):
    bitb = next(f for f in build(docs, cfg)["barometer"]["funds"] if f["ticker"] == "BITB")
    assert bitb["status"] == "not_in_edition"
    assert bitb["day"]["flow_usd"] is None
    assert bitb["fund_file"] is False and bitb["windows"] == {"1W": None, "1M": None}


def test_fund_file_supplies_windows_streak_and_unusual(docs, cfg):
    ibit = next(f for f in build(docs, cfg)["barometer"]["funds"] if f["ticker"] == "IBIT")
    assert ibit["windows"]["1W"]["flow_usd"] == docs["funds/ibit.json"]["windows"]["1W"]["flow"]
    assert ibit["windows"]["1W"]["complete"] is True
    assert ibit["windows"]["1W"]["sessions"] == 5
    assert ibit["streak"]["side"] == "out" and ibit["streak"]["days"] == 6
    assert ibit["unusual"]["week"]["rank"] == 2


def test_crypto_box_label_names_uncovered_peers(docs, cfg):
    c = build(docs, cfg)["crypto"]
    assert [f["ticker"] for f in c["funds"]] == ["IBIT", "ETHA", "BITB"]
    assert c["label"].startswith("Covers IBIT, ETHA, BITB only; excludes FBTC")
    assert c["desk_total"]["windows"]["1D"]["flow_usd"] == \
        docs["aggregates.json"]["groups"]["desk"]["crypto"]["1D"]["flow"]


# --- history ------------------------------------------------------------------------


def test_history_daily_totals_come_from_the_running_total(docs, cfg):
    h = build_hist(docs, cfg)
    s = docs["series.json"]
    cum = s["groups"]["all"]["all"]["cum"]
    assert [d["date"] for d in h["daily"]] == s["days"]
    assert h["daily"][-1]["flow_usd"] == cum[-1] - cum[-2]
    # the last three days match aggregates.timeline, which also gives funds and round trips
    for p in docs["aggregates.json"]["timeline"]["days"]["points"]:
        row = next(d for d in h["daily"] if d["date"] == p[0])
        assert (row["flow_usd"], row["round_trip_usd"], row["funds"]) == (p[1], p[2], p[3])
    assert h["daily"][0]["funds"] is None
    assert h["weekly"][-1]["week_start"] == s["weeks"][-1]
    assert h["coverage_change"]["capture_from"] == "2026-10-01"
    assert [r["date"] for r in h["barometer"]["IBIT"]][-1] == AS_OF


# --- run: skip, guards, writes ------------------------------------------------------


def _published(out: Path, as_of: str) -> Path:
    p = out / "published.json"
    out.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"meta": {"as_of": as_of}, "headline": {"windows": {"1D": {"flow_usd": 1}}}}))
    return p


@pytest.mark.parametrize("prev", [AS_OF, "2026-11-27"])
def test_edition_not_newer_than_published_writes_nothing(tmp_path, docs, cfg, prev):
    pub = _published(tmp_path / "pub", prev)
    before = snapshot(tmp_path)
    client = FakeClient(docs)
    assert fff.collect(client, cfg, pub, tmp_path / "out") == 0
    assert client.calls == ["daily/latest.json"]  # one request on a no-change run
    assert snapshot(tmp_path) == before


def test_new_edition_writes_latest_archive_and_history(tmp_path, docs, cfg):
    pub = _published(tmp_path / "pub", "2026-11-24")
    out = tmp_path / "out"
    client = FakeClient(docs)
    assert fff.collect(client, cfg, pub, out) == 0
    files = set(snapshot(out))
    assert files == {"etf_flows_latest.json", "etf_flows_history.json", f"daily/{AS_OF}.json"}
    assert (out / "etf_flows_latest.json").read_bytes() == (out / "daily" / f"{AS_OF}.json").read_bytes()
    assert client.calls[:4] == ["daily/latest.json", "aggregates.json", "index.json", "series.json"]
    # only daily-covered barometer and crypto funds are fetched one by one
    fetched = [c for c in client.calls if c.startswith("funds/")]
    assert "funds/voo.json" not in fetched and "funds/fbtc.json" not in fetched
    assert "funds/ibit.json" in fetched and "funds/etha.json" in fetched


def test_companion_from_another_night_writes_nothing_while_published_is_recent(tmp_path, docs, cfg):
    docs["aggregates.json"]["asOf"] = "2026-11-24"
    out = tmp_path / "out"
    pub = _published(tmp_path / "pub", "2026-11-23")  # 2 sessions behind 11-25
    assert fff.collect(FakeClient(docs), cfg, pub, out) == 0
    assert not out.exists() or snapshot(out) == {}


@pytest.mark.parametrize("prev", ["2026-11-20", None], ids=["3-sessions-behind", "nothing-published"])
def test_persistent_companion_mismatch_fails_once_published_is_stale(tmp_path, docs, cfg, capsys, prev):
    docs["series.json"]["asOf"] = "2026-11-24"
    pub = _published(tmp_path / "pub", prev) if prev else None
    with pytest.raises(fff.SourceError):
        fff.collect(FakeClient(docs), cfg, pub, tmp_path / "out")
    assert "::error::" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_sessions_after_counts_nyse_sessions():
    assert fff.sessions_after("2026-11-24", "2026-11-25") == 1
    assert fff.sessions_after("2026-11-24", "2026-11-30") == 3  # 11-25, 11-27, 11-30 (Thanksgiving closed)


def _run_main(monkeypatch, tmp_path, client):
    monkeypatch.setattr(fff, "EtfiqClient", lambda *a, **k: client)
    out = tmp_path / "out"
    out.mkdir()
    good = out / "etf_flows_latest.json"
    good.write_text('{"meta": {"as_of": "2026-11-24"}, "good": true}')
    before = snapshot(out)
    try:
        code = fff.main(["--output-dir", str(out), "--published", str(good)])
    except SystemExit as e:
        code = e.code
    return code, snapshot(out) == before


@pytest.mark.parametrize("fail", ["daily/latest.json", "aggregates.json", "index.json", "series.json"])
def test_failed_fetch_exits_nonzero_and_keeps_good_file(monkeypatch, tmp_path, docs, fail):
    code, unchanged = _run_main(monkeypatch, tmp_path, FakeClient(docs, fail={fail}))
    assert code == 1 and unchanged


@pytest.mark.parametrize("mutate", [
    lambda d: d["daily/latest.json"].update(funds=[]),
    lambda d: d["daily/latest.json"].update(asOf=None),
    lambda d: [f.update(status="held", flowUsd=None) for f in d["daily/latest.json"]["funds"]],
    lambda d: d["series.json"]["groups"]["all"]["all"].update(cum=[1]),
    lambda d: d["aggregates.json"].pop("net"),
    lambda d: d["aggregates.json"].update(net={}),
    lambda d: d["aggregates.json"]["net"]["1M"].update(flow=None),
    lambda d: d["aggregates.json"]["net"].update({"5D": d["aggregates.json"]["net"].pop("1W")}),
    lambda d: d["aggregates.json"]["windows"].pop("1W"),
    lambda d: d["aggregates.json"].update(groups={}),
    lambda d: d["aggregates.json"].update(groups=[]),
    lambda d: d["aggregates.json"]["groups"].update(segment={}),
    lambda d: d["aggregates.json"].update(top={}),
    lambda d: d["aggregates.json"]["top"]["1W"].update(outflows=[]),
    lambda d: d["index.json"].update(funds={}),
    lambda d: d["index.json"].update(coverage={}),
    lambda d: d["daily/latest.json"].update(total={}),
    lambda d: d["series.json"]["groups"]["all"]["all"]["cum"].__setitem__(-1, None),
    lambda d: d["aggregates.json"].update(schemaVersion=5),
    lambda d: d["daily/latest.json"].update(schemaVersion=1),
    lambda d: d["funds/ibit.json"].update(schemaVersion=5),
    # under half the daily-covered funds have an ok row
    lambda d: [f.update(status="held", flowUsd=None) for f in d["daily/latest.json"]["funds"]
               if f["ticker"] not in ("SPY", "QQQ", "IVV")],
    # many ok rows, but one distinct fund with a real number; the rest carry a string flow
    lambda d: d["daily/latest.json"].update(funds=[dict(d["daily/latest.json"]["funds"][0])] * 40 + [
        dict(f, flowUsd="123") for f in d["daily/latest.json"]["funds"][1:]]),
    lambda d: d["series.json"]["groups"]["all"]["all"].pop("weekly"),
    lambda d: d["series.json"].pop("months"),
    lambda d: d["series.json"]["groups"]["all"]["all"]["monthlyFunds"].pop(),
    lambda d: d["aggregates.json"]["net"]["1D"].update(flow=float("nan")),
    # not checked by validation; the strict serializer refuses it before anything is written
    lambda d: d["aggregates.json"]["groups"]["category"]["Stocks"]["1D"].update(flow=float("inf")),
    # the field names before schemaVersion 4: a renamed round trip must not publish as null
    lambda d: d["aggregates.json"]["net"]["1W"].update(heartbeat=d["aggregates.json"]["net"]["1W"].pop("roundTrips")),
    lambda d: d["aggregates.json"]["groups"]["category"]["Stocks"]["1W"].pop("roundTrips"),
    lambda d: d["series.json"]["groups"]["all"]["all"].pop("weeklyRoundTrips"),
], ids=["no-funds", "no-asof", "no-ok-rows", "series-mismatch", "aggregates-missing-key",
        "net-empty", "net-window-null-flow", "net-window-renamed", "windows-missing-1W", "groups-empty",
        "groups-list", "segments-empty", "top-empty", "top-side-empty", "index-funds-empty",
        "coverage-empty", "total-empty", "series-null", "aggregates-schema", "latest-schema",
        "fund-file-schema", "few-ok-rows", "repeated-ok-rows-string-flow", "weekly-missing",
        "months-missing", "monthly-misaligned", "nan-headline", "inf-category",
        "net-round-trips-renamed", "group-round-trips-missing", "weekly-round-trips-missing"])
def test_empty_or_malformed_source_exits_nonzero_and_keeps_good_file(monkeypatch, tmp_path, docs, mutate):
    mutate(docs)
    code, unchanged = _run_main(monkeypatch, tmp_path, FakeClient(docs))
    assert code == 1 and unchanged


@pytest.mark.parametrize("break_file", [
    lambda d: d.update(ticker="SPY"),                       # answers for another fund
    lambda d: d.update(daily="rows"),
    lambda d: d["daily"].append({"d": "2026-11-25", "flow": "12"}),
    lambda d: d.update(windows=None),
    lambda d: d["windows"].update({"1W": "big"}),
], ids=["wrong-ticker", "daily-not-list", "daily-string-flow", "windows-null", "window-not-object"])
def test_malformed_fund_file_is_not_counted(docs, break_file):
    doc = copy.deepcopy(docs["funds/ibit.json"])
    assert fff.valid_fund_file(doc, "IBIT", AS_OF) is None
    break_file(doc)
    assert fff.valid_fund_file(doc, "IBIT", AS_OF) is not None


def test_fund_file_with_legitimate_nulls_is_counted(docs):
    doc = copy.deepcopy(docs["funds/ibit.json"])
    doc["windows"]["1M"] = None
    doc["streak"] = None
    doc["daily"][0]["flow"] = None
    assert fff.valid_fund_file(doc, "IBIT", AS_OF) is None


def test_fund_files_answering_for_another_ticker_fail_the_run(monkeypatch, tmp_path, docs):
    code, unchanged = _run_main(monkeypatch, tmp_path, FakeClient(docs, relabel=False))
    assert code == 1 and unchanged


@pytest.mark.parametrize("now, ok", [
    (datetime(2026, 11, 30, 22, 0, tzinfo=timezone.utc), True),   # 11-27, 11-30: 2 behind
    (datetime(2026, 12, 1, 22, 0, tzinfo=timezone.utc), True),    # 3 behind: still inside the grace
    (datetime(2026, 12, 2, 14, 0, tzinfo=timezone.utc), True),    # 12-02 not closed yet: still 3
    (datetime(2026, 12, 2, 22, 0, tzinfo=timezone.utc), False),   # 4 behind: frozen
    (datetime(2026, 12, 9, 22, 0, tzinfo=timezone.utc), False),
], ids=["2-behind", "3-behind", "3-before-close", "4-behind", "2-weeks"])
@pytest.mark.parametrize("published", [None, AS_OF], ids=["new-edition", "same-as-published"])
def test_frozen_source_fails_against_an_advancing_clock(tmp_path, docs, cfg, capsys, now, ok, published):
    pub = _published(tmp_path / "pub", published) if published else None
    out = tmp_path / "out"
    if ok:
        assert fff.collect(FakeClient(docs), cfg, pub, out, now=now) == 0
    else:
        with pytest.raises(fff.SourceError):
            fff.collect(FakeClient(docs), cfg, pub, out, now=now)
        assert "::error::" in capsys.readouterr().err
        assert not out.exists()


def test_frozen_companion_fails_once_published_is_stale(tmp_path, docs, cfg):
    """latest.json advances but series.json stays behind: the published edition ages out."""
    docs["series.json"]["asOf"] = "2026-11-20"
    pub = _published(tmp_path / "pub", "2026-11-20")  # 3 sessions behind 11-25
    with pytest.raises(fff.SourceError):
        fff.collect(FakeClient(docs), cfg, pub, tmp_path / "out")


@pytest.mark.parametrize("mutate", [
    lambda d: d["daily/latest.json"]["cite"].pop("page"),
    lambda d: d["daily/latest.json"]["cite"].update(page="http://example.com/"),
    lambda d: d["daily/latest.json"]["cite"].update(as_of="2026-11-24"),
    lambda d: d["series.json"]["cite"].pop("page"),
], ids=["latest-no-url", "latest-foreign-url", "latest-wrong-as-of", "history-no-url"])
def test_missing_attribution_fails_before_writing(monkeypatch, tmp_path, docs, mutate):
    mutate(docs)
    code, unchanged = _run_main(monkeypatch, tmp_path, FakeClient(docs))
    assert code == 1 and unchanged


def test_history_barometer_carries_etfiq_page_links(docs, cfg):
    h = build_hist(docs, cfg)
    assert h["barometer_pages"] == {"IBIT": "https://etfiq.com/funds/ibit",
                                    "ETHA": "https://etfiq.com/funds/etha"}


def test_fixture_issuer_values_are_synthetic():
    """No real net-asset figure may be committed: every issuer value is a made-up marker."""
    markers = {"startNetAssetsUsd": 9 * 10**14, "startAssets": 8 * 10**14, "flowAssets": 7 * 10**14,
               "assets": 6 * 10**14}
    seen = 0
    for path in FIXTURES.glob("*.json"):
        stack = [json.loads(path.read_text())]
        while stack:
            o = stack.pop()
            if isinstance(o, dict):
                for k, v in o.items():
                    if k in markers and v is not None:
                        assert markers[k] < v < markers[k] + 10**6, f"{path.name}: {k}={v}"
                        seen += 1
                    elif k == "startNetAssetsDate" and v is not None:
                        assert v == "1999-12-31"
                    elif k == "netAssets":
                        assert "synthetic" in v
                    else:
                        stack.append(v)
            elif isinstance(o, list):
                stack.extend(o)
    assert seen > 50


def test_every_fund_file_failing_exits_nonzero(monkeypatch, tmp_path, docs):
    docs = {k: v for k, v in docs.items() if not k.startswith("funds/")}
    code, unchanged = _run_main(monkeypatch, tmp_path, FakeClient(docs))
    assert code == 1 and unchanged


def test_under_80_percent_of_fund_files_exits_nonzero(monkeypatch, tmp_path, docs):
    # the shipped config wants 12 files from the fixture index; 9 of 12 is 75%
    fail = {"funds/spy.json", "funds/ivv.json", "funds/qqq.json"}
    code, unchanged = _run_main(monkeypatch, tmp_path, FakeClient(docs, fail=fail))
    assert code == 1 and unchanged


def _lag_fund_files(docs, tickers, as_of="2026-11-24"):
    for t in tickers:
        doc = copy.deepcopy(docs.get(f"funds/{t}.json") or docs["funds/ibit.json"])
        doc.update(ticker=t.upper(), asOf=as_of)
        docs[f"funds/{t}.json"] = doc


def test_lagging_fund_files_write_nothing_while_published_is_recent(tmp_path, docs, cfg, capsys):
    _lag_fund_files(docs, ["spy", "ivv", "qqq"])  # 9 of 12 match: under 80%
    out = tmp_path / "out"
    pub = _published(tmp_path / "pub", "2026-11-23")  # 2 sessions behind 11-25
    assert fff.collect(FakeClient(docs), cfg, pub, out) == 0
    assert not out.exists() or snapshot(out) == {}
    assert "::warning::" in capsys.readouterr().out


@pytest.mark.parametrize("prev", ["2026-11-20", None], ids=["3-sessions-behind", "nothing-published"])
def test_lagging_fund_files_fail_once_published_is_stale(tmp_path, docs, cfg, capsys, prev):
    _lag_fund_files(docs, ["spy", "ivv", "qqq"])
    pub = _published(tmp_path / "pub", prev) if prev else None
    with pytest.raises(fff.SourceError):
        fff.collect(FakeClient(docs), cfg, pub, tmp_path / "out")
    assert "::error::" in capsys.readouterr().err


def test_allow_lagging_writes_test_output_but_never_a_published_run(tmp_path, docs, cfg, capsys):
    _lag_fund_files(docs, ["spy", "ivv", "qqq"])
    out = tmp_path / "out"
    assert fff.collect(FakeClient(docs), cfg, None, out, allow_lagging=True) == 0
    assert "::warning::" in capsys.readouterr().out
    funds = {f["ticker"]: f for f in json.loads((out / "etf_flows_latest.json").read_text())["barometer"]["funds"]}
    assert funds["SPY"]["fund_file"] is False and funds["IBIT"]["fund_file"] is True
    with pytest.raises(SystemExit):
        fff.main(["--published", str(tmp_path / "p.json"), "--allow-lagging"])
    # failed fetches are not a lag: still under 80%
    with pytest.raises(fff.SourceError, match="need 80%"):
        fff.collect(FakeClient(docs, fail={"funds/spy.json", "funds/ivv.json", "funds/qqq.json"}),
                    cfg, None, tmp_path / "out2", allow_lagging=True)


def test_fund_files_from_a_newer_edition_do_not_count_as_lagging(tmp_path, docs, cfg):
    _lag_fund_files(docs, ["spy", "ivv", "qqq"], as_of="2026-11-26")
    pub = _published(tmp_path / "pub", "2026-11-23")
    with pytest.raises(fff.SourceError, match="need 80%"):
        fff.collect(FakeClient(docs), cfg, pub, tmp_path / "out")


def test_one_fund_file_failing_still_publishes_with_null_history(tmp_path, docs, cfg):
    out = tmp_path / "out"
    client = FakeClient(docs, fail={"funds/ivv.json"})
    assert fff.collect(client, cfg, None, out) == 0
    hist = json.loads((out / "etf_flows_history.json").read_text())
    assert hist["barometer"]["IVV"] is None
    assert hist["barometer"]["SPY"]
    ivv = next(f for f in json.loads((out / "etf_flows_latest.json").read_text())["barometer"]["funds"]
               if f["ticker"] == "IVV")
    assert ivv["fund_file"] is False and ivv["windows"] == {"1W": None, "1M": None}


def test_missing_configured_segment_and_ticker_are_warned_in_meta(tmp_path, docs, cfg):
    out = tmp_path / "out"
    assert fff.collect(FakeClient(docs), cfg, None, out) == 0
    warnings = json.loads((out / "etf_flows_latest.json").read_text())["meta"]["warnings"]
    assert "segment not in aggregates.json: Stocks / Energy" in warnings
    assert "barometer ticker not in index.json: FBTC" in warnings
    assert "barometer ticker has no row in the edition: BITB" in warnings


def test_main_reports_unexpected_shapes_as_failure(monkeypatch, tmp_path, docs, capsys):
    docs["aggregates.json"]["top"]["1D"]["inflows"] = ["SPY"]  # rows that are not objects
    code, unchanged = _run_main(monkeypatch, tmp_path, FakeClient(docs))
    assert code == 1 and unchanged
    assert "unexpected ETFIQ data shape" in capsys.readouterr().err


# --- client -------------------------------------------------------------------------


class _Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


def test_client_sends_generic_user_agent_paces_and_retries(monkeypatch):
    calls, sleeps = [], []
    responses = iter([_Resp(503), _Resp(200, {"asOf": AS_OF}), _Resp(200, {})])

    def fake_get(url, headers, timeout):
        calls.append((url, headers))
        return next(responses)

    monkeypatch.setattr(fff.requests, "get", fake_get)
    c = fff.EtfiqClient("https://etfiq.com/data/flows/", "deanfi-collectors (+https://deanfi.com)",
                        min_interval=5, retry_wait=7, sleep=sleeps.append)
    assert c.get_json("daily/latest.json") == {"asOf": AS_OF}
    c.get_json("index.json")
    assert calls[0][0] == "https://etfiq.com/data/flows/daily/latest.json"
    assert all(h["User-Agent"] == "deanfi-collectors (+https://deanfi.com)" for _, h in calls)
    assert "@" not in calls[0][1]["User-Agent"]
    assert 7 in sleeps  # retry wait after the 503
    assert any(0 < s <= 5 for s in sleeps if s != 7)  # pacing between requests
    assert c.requests == 3


@pytest.mark.parametrize("resp", [_Resp(404), _Resp(200, None)], ids=["404", "not-json"])
def test_client_raises_on_missing_or_unparseable_file(monkeypatch, resp):
    monkeypatch.setattr(fff.requests, "get", lambda *a, **k: resp)
    c = fff.EtfiqClient("https://etfiq.com/data/flows", "ua", min_interval=0, sleep=lambda s: None)
    with pytest.raises(fff.SourceError):
        c.get_json("daily/2026-11-27.json")


def test_client_raises_after_repeated_connection_errors(monkeypatch):
    def boom(*a, **k):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(fff.requests, "get", boom)
    c = fff.EtfiqClient("https://etfiq.com/data/flows", "ua", min_interval=0, sleep=lambda s: None)
    with pytest.raises(fff.SourceError):
        c.get_json("daily/latest.json")
    assert c.requests == 2


def test_shipped_barometer_is_daily_covered_in_fixture_edition():
    """Every shipped barometer ticker in the fixture's coverage cut is daily-covered."""
    shipped = [b["ticker"] for b in yaml.safe_load(
        (REPO_ROOT / "etffundflows" / "config.yml").read_text())["barometer"]]
    funds = load("index.json")["funds"]
    in_cut = [t for t in shipped if t in funds]
    assert in_cut and all(funds[t]["coverage"] == "daily" for t in in_cut)
    assert 30 <= len(shipped) <= 40
