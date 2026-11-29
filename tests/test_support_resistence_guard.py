"""Support/resistence must not publish an empty payload when the Alpaca fetch failed.

``supportresistence/fetch_support_resistence.py`` fetches every ticker in one
paginated bars request. A failed page (HTTP error, exception or malformed body)
fails every ticker, so ``assert_enough_succeeded`` exits 1 before writing. A
successful response with ``"bars": {}`` (Alpaca's empty result) is not a
failure; a page without a ``bars`` object is. The workflow
must stop before copying or refreshing data_freshness.json when the fetch fails.

``requests.get`` is mocked; no network.
"""
from __future__ import annotations

import importlib
import json
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent


def _import_collector():
    # `from utils import ...` is a name several collector directories share.
    saved_utils = sys.modules.pop("utils", None)
    sys.path.insert(0, str(REPO_ROOT / "supportresistence"))
    try:
        return importlib.import_module("supportresistence.fetch_support_resistence")
    finally:
        sys.path.remove(str(REPO_ROOT / "supportresistence"))
        sys.modules.pop("utils", None)
        if saved_utils is not None:
            sys.modules["utils"] = saved_utils


collector = _import_collector()
TICKERS = ["SPY", "QQQ"]


def _bars(n: int = 30) -> list:
    start = date(2026, 10, 1)
    return [{"t": f"{(start + timedelta(days=i)).isoformat()}T04:00:00Z",
             "o": 100 + i, "h": 101 + i, "l": 99 + i, "c": 100.5 + i, "v": 1000}
            for i in range(n)]


def _response(status: int, payload=None, exc: Exception | None = None):
    resp = MagicMock()
    resp.status_code = status
    resp.text = "err"
    if exc is not None:
        resp.json.side_effect = exc
    else:
        resp.json.return_value = payload
    return resp


def _run(monkeypatch, tmp_path, pages):
    """pages: list of responses (or exceptions) returned in order."""
    config = tmp_path / "config.yml"
    config.write_text(yaml.safe_dump({"collector": {"tickers": TICKERS}}))
    output = tmp_path / "out.json"
    seq = iter(pages)

    def fake_get(url, headers=None, params=None, timeout=None):
        item = next(seq)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(collector, "get_alpaca_credentials", lambda: ("key", "secret"))
    monkeypatch.setattr(collector.requests, "get", fake_get)
    monkeypatch.setattr(collector.time, "sleep", lambda s: None)
    monkeypatch.setattr(sys, "argv", ["fetch_support_resistence.py", "--config", str(config),
                                      "--output", str(output)])
    return collector.main(), output


@pytest.mark.parametrize("pages", [
    [_response(500)],
    [requests.exceptions.ConnectionError("boom")],
    [_response(200, ["not", "a", "dict"])],
    [_response(200, exc=ValueError("bad json"))],
    [_response(200, {})],
    [_response(200, {"bars": None})],
    [_response(200, {"message": "forbidden"})],
    [_response(200, {"bars": ["not", "a", "dict"]})],
    # Page 2 fails: QQQ would be missing and SPY possibly truncated to stale bars.
    [_response(200, {"bars": {"SPY": _bars()}, "next_page_token": "p2"}), _response(503)],
], ids=["http-error", "exception", "malformed-body", "bad-json", "empty-object", "null-bars",
         "message-body", "malformed-bars", "second-page-fails"])
def test_failed_fetch_exits_and_writes_nothing(monkeypatch, tmp_path, pages):
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, pages)
    assert exc.value.code == 1
    assert not (tmp_path / "out.json").exists()


def test_some_tickers_with_bars_writes(monkeypatch, tmp_path):
    code, output = _run(monkeypatch, tmp_path, [_response(200, {"bars": {"SPY": _bars()}})])
    assert code == 0
    payload = json.loads(output.read_text())
    assert list(payload["data"]) == ["SPY"]
    assert payload["metadata"]["errors"] == {"QQQ": "No bars returned"}


def test_empty_bars_object_is_not_a_failure(monkeypatch, tmp_path):
    code, output = _run(monkeypatch, tmp_path, [_response(200, {"bars": {}, "next_page_token": None})])
    assert code == 0
    payload = json.loads(output.read_text())
    assert payload["data"] == {}
    assert payload["metadata"]["symbols_with_data"] == 0


def test_persistent_429_fails_after_bounded_retries(monkeypatch):
    calls, sleeps = [], []

    def fake_get(*a, **k):
        calls.append(1)
        return _response(429)

    monkeypatch.setattr(collector.requests, "get", fake_get)
    monkeypatch.setattr(collector.time, "sleep", sleeps.append)
    client = collector.AlpacaBarsClient("k", "s", collector.RateLimiter(10_000), 5)
    assert client._request("/v2/stocks/bars", {}) is None
    assert len(calls) == collector.AlpacaBarsClient.MAX_429_RETRIES + 1
    assert sleeps.count(5) == collector.AlpacaBarsClient.MAX_429_RETRIES


# --- workflow ----------------------------------------------------------------

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "support-resistence.yml"
FETCH = "Fetch support / resistence levels"
RUNS_AFTER_FAILURE = re.compile(r"\b(always|failure)\s*\(\)|!\s*cancelled\s*\(\)")


def _steps():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["fetch-support-resistence"]["steps"]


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


def _copy(tmp_path, outputs):
    """Run the copy step; return its exit code and the data-cache section's files."""
    step = {s.get("name"): s for s in _steps()}["Copy output to data repo"]
    section = tmp_path / "data-cache" / "supportresistence"
    section.mkdir(parents=True)
    (section / "support_resistence.json").write_text(PUBLISHED)
    (tmp_path / "supportresistence").mkdir()
    for name, text in outputs.items():
        (tmp_path / "supportresistence" / name).write_text(text)
    result = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, capture_output=True,
                            env={"PATH": "/usr/bin:/bin"})
    return result.returncode, {p.name: p.read_text() for p in section.iterdir()}


def test_copy_fails_when_output_is_missing(tmp_path):
    code, files = _copy(tmp_path, {})
    assert code != 0
    assert files == {"support_resistence.json": PUBLISHED}


def test_copy_publishes_new_output(tmp_path):
    code, files = _copy(tmp_path, {"support_resistence.json": "new"})
    assert code == 0
    assert files == {"support_resistence.json": "new"}


@pytest.mark.parametrize("outcome", ["failure", "cancelled", "skipped", ""])
def test_summary_reports_refused_fetch_instead_of_the_old_file(tmp_path, outcome):
    step = {s.get("name"): s for s in _steps()}["Summary"]
    assert step["env"]["FETCH_OUTCOME"] == "${{ steps.fetch.outcome }}"
    section = tmp_path / "data-cache" / "supportresistence"
    section.mkdir(parents=True)
    (section / "support_resistence.json").write_text('{"metadata": {"tickers_count": 4}}')
    summary = tmp_path / "summary.md"
    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, check=True, capture_output=True,
                   env={"PATH": "/usr/bin:/bin", "FETCH_OUTCOME": outcome, "GITHUB_STEP_SUMMARY": str(summary)})
    text = summary.read_text()
    assert "published file unchanged" in text
    assert "Generated" not in text
