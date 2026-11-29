"""The analyst trends collector must not publish an empty payload over good data.

``analysttrends/fetch_recommendation_trends.py`` calls ``assert_enough_succeeded``
before writing. A 200 response with an empty list counts as a successful call;
an HTTP error, exception or malformed body counts as failed. The workflow must
stop before copying or refreshing data_freshness.json when the fetch fails.

The collector tests mock the ticker universe and the Finnhub session and run
``main()`` against a temporary script directory; no network.
"""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
TICKERS = ["AAA", "BBB", "CCC"]
OUT = "recommendation_trends.json"


def _load():
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    path = REPO_ROOT / "analysttrends" / "fetch_recommendation_trends.py"
    spec = importlib.util.spec_from_file_location("_guard_test_fetch_recommendation_trends", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rt = _load()


def _response(status: int, payload):
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {}
    resp.text = json.dumps(payload) if not isinstance(payload, Exception) else ""
    if isinstance(payload, Exception):
        resp.json.side_effect = payload
    else:
        resp.json.return_value = payload
    if status >= 400:
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError(f"HTTP {status}")
    else:
        resp.raise_for_status.return_value = None
    return resp


def _period(symbol: str) -> dict:
    return {"symbol": symbol, "period": "2026-11-01", "strongBuy": 5, "buy": 10,
            "hold": 3, "sell": 1, "strongSell": 0}


def _run(monkeypatch, tmp_path, responder):
    """Run main() with the script directory moved to tmp_path; return the output path."""
    shutil.copy(REPO_ROOT / "analysttrends" / "config.yml", tmp_path / "config.yml")
    monkeypatch.setattr(rt, "__file__", str(tmp_path / "fetch_recommendation_trends.py"))
    monkeypatch.setenv("FINNHUB_API_KEY", "test-key")
    monkeypatch.setattr(rt.time, "sleep", lambda s: None)
    monkeypatch.setattr(rt, "get_spx_tickers", lambda *a, **k: list(TICKERS))
    session = MagicMock()
    session.get.side_effect = lambda url, params=None, **k: responder(params["symbol"])
    monkeypatch.setattr(rt.requests, "Session", lambda: session)
    rt.main()
    return tmp_path / OUT


def test_all_calls_fail_exits_and_writes_nothing(monkeypatch, tmp_path):
    def responder(symbol):
        if symbol == "AAA":
            raise requests.exceptions.ConnectionError("boom")
        if symbol == "BBB":
            return _response(200, {"error": "not a list"})
        return _response(500, {})

    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, responder)
    assert exc.value.code == 1
    assert not (tmp_path / OUT).exists()


def test_bad_json_counts_as_failure(monkeypatch, tmp_path):
    with pytest.raises(SystemExit):
        _run(monkeypatch, tmp_path, lambda s: _response(200, ValueError("bad json")))
    assert not (tmp_path / OUT).exists()


def test_some_succeed_writes_and_counts_errors(monkeypatch, tmp_path):
    def responder(symbol):
        if symbol == "AAA":
            return _response(200, [_period("AAA")])
        if symbol == "BBB":
            return _response(200, [])
        return _response(500, {})

    out = _run(monkeypatch, tmp_path, responder)
    payload = json.loads(out.read_text())
    assert payload["metadata"]["statistics"] == {
        "total_tickers": 3, "tickers_with_data": 1, "tickers_without_data": 1, "errors": 1}
    assert payload["data"]["AAA"][0]["total_recommendations"] == 19
    note = {"note": "No recommendation data available for this ticker"}
    assert payload["data"]["BBB"] == note
    assert payload["data"]["CCC"] == note


def test_all_empty_responses_are_not_a_failure(monkeypatch, tmp_path):
    out = _run(monkeypatch, tmp_path, lambda s: _response(200, []))
    stats = json.loads(out.read_text())["metadata"]["statistics"]
    assert stats["tickers_without_data"] == 3
    assert stats["errors"] == 0


def test_persistent_429_fails_after_bounded_retries(monkeypatch, tmp_path):
    calls, sleeps = [], []

    def responder(symbol):
        calls.append(symbol)
        return _response(429, {})

    monkeypatch.setattr(rt.time, "sleep", sleeps.append)
    fetcher = rt.RecommendationTrendsFetcher(api_key="test-key")
    fetcher.session = MagicMock()
    fetcher.session.get.side_effect = lambda url, params=None, **k: responder(params["symbol"])
    assert fetcher.fetch_recommendation_trends("AAA") is None
    assert len(calls) == rt.RecommendationTrendsFetcher.MAX_429_RETRIES + 1
    assert sleeps.count(60) == rt.RecommendationTrendsFetcher.MAX_429_RETRIES


# --- workflow ----------------------------------------------------------------

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "analyst-trends.yml"
FETCH = "Fetch recommendation trends"
RUNS_AFTER_FAILURE = re.compile(r"\b(always|failure)\s*\(\)|!\s*cancelled\s*\(\)")


def _steps():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["fetch-and-publish"]["steps"]


def _writes_to_data_repo(step):
    script = str(step.get("run", ""))
    return bool(re.search(r"\bcp\s+\S+\s+data-cache/", script)) or "git push" in script or (
        "data_freshness.json" in script and "write_text" in script)


def _steps_that_run_after(steps, failed_index):
    if steps[failed_index].get("continue-on-error"):
        return steps[failed_index + 1:]
    return [s for s in steps[failed_index + 1:] if RUNS_AFTER_FAILURE.search(str(s.get("if", "")))]


def test_failed_fetch_skips_every_step_that_writes_deanfi_data():
    steps = _steps()
    names = [s.get("name") for s in steps]
    after = _steps_that_run_after(steps, names.index(FETCH))
    assert [s.get("name") for s in after if _writes_to_data_repo(s)] == []


def test_publish_steps_exist_after_fetch():
    steps = _steps()
    names = [s.get("name") for s in steps]
    publish = [i for i, s in enumerate(steps) if _writes_to_data_repo(s)]
    assert publish and min(publish) > names.index(FETCH)


PUBLISHED = '{"published": true}'


def _copy(tmp_path, outputs, aggregate_outcome):
    """Run the copy step; return its exit code and the data-cache section's files."""
    step = {s.get("name"): s for s in _steps()}["Copy to data repo"]
    assert step["env"]["AGGREGATE_OUTCOME"] == "${{ steps.aggregate.outcome }}"
    section = tmp_path / "data-cache" / "analyst-trends"
    section.mkdir(parents=True)
    for name in ("recommendation_trends.json", "sector_recommendation_trends.json"):
        (section / name).write_text(PUBLISHED)
    (tmp_path / "analysttrends").mkdir()
    for name, text in outputs.items():
        (tmp_path / "analysttrends" / name).write_text(text)
    result = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, capture_output=True,
                            env={"PATH": "/usr/bin:/bin", "AGGREGATE_OUTCOME": aggregate_outcome})
    return result.returncode, {p.name: p.read_text() for p in section.iterdir()}


def test_copy_publishes_both_files_after_successful_aggregation(tmp_path):
    code, files = _copy(tmp_path, {"recommendation_trends.json": "new",
                                   "sector_recommendation_trends.json": "new-sector"}, "success")
    assert code == 0
    assert files == {"recommendation_trends.json": "new", "sector_recommendation_trends.json": "new-sector"}


def test_failed_aggregation_keeps_published_sector_file(tmp_path):
    # A crash mid-write can leave a partial sector file; it must not be copied.
    code, files = _copy(tmp_path, {"recommendation_trends.json": "new",
                                   "sector_recommendation_trends.json": "{partial"}, "failure")
    assert code == 0
    assert files == {"recommendation_trends.json": "new", "sector_recommendation_trends.json": PUBLISHED}


def test_missing_trends_output_fails_the_copy(tmp_path):
    code, files = _copy(tmp_path, {}, "success")
    assert code != 0
    assert files["recommendation_trends.json"] == PUBLISHED
