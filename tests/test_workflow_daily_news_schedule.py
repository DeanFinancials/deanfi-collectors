"""daily-news.yml: a late fallback cron, a resolved market date, and no duplicate combine.

The deanfi-actions-backstop Worker dispatches the run from 21:00 ET with
dispatch_combine and market_date; a cron that fired earlier would start the
Market Pulse chain before the evening collectors finish.
"""

import importlib.util
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from shared.market_sessions import main as resolve_main

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_TEXT = (REPO_ROOT / ".github" / "workflows" / "daily-news.yml").read_text()
WORKFLOW = yaml.safe_load(WORKFLOW_TEXT)
NEW_YORK = ZoneInfo("America/New_York")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


built = _load("market_pulse_built", REPO_ROOT / "scripts" / "market_pulse_built.py")
lookback = _load("update_news_lookback", REPO_ROOT / "dailynews" / "update_news_lookback.py")


def _steps(job):
    return {step.get("name"): step for step in WORKFLOW["jobs"][job]["steps"]}


def test_run_name_lets_the_worker_find_tonights_run():
    assert WORKFLOW["run-name"] == (
        "Daily News ${{ inputs.market_date || 'auto' }}${{ inputs.dispatch_combine && ' (combine)' || '' }}"
    )
    market_date = WORKFLOW[True]["workflow_dispatch"]["inputs"]["market_date"]  # PyYAML reads `on:` as True
    assert market_date["type"] == "string" and market_date["required"] is False


@pytest.mark.parametrize("utc", [datetime(2026, 1, 14, 4, 35, tzinfo=timezone.utc), datetime(2026, 7, 15, 4, 35, tzinfo=timezone.utc)])
def test_fallback_cron_starts_after_earnings_surprises(utc):
    assert [entry["cron"] for entry in WORKFLOW[True]["schedule"]] == ["35 4 * * 2-6"]
    earnings = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "earnings-surprises.yml").read_text())
    assert [entry["cron"] for entry in earnings[True]["schedule"]] == ["5 4 * * 2-6"]
    local = utc.astimezone(NEW_YORK)
    assert (local.hour, local.minute) in {(23, 35), (0, 35)}  # EST / EDT


def test_market_date_is_resolved_outside_the_data_queue_and_gates_collection():
    resolve = WORKFLOW["jobs"]["resolve-market-date"]
    assert "concurrency" not in resolve
    step = _steps("resolve-market-date")["Resolve market date (ET)"]
    assert step["env"]["REQUESTED_MARKET_DATE"] == "${{ inputs.market_date }}"
    assert 'python3 -m shared.market_sessions --event "$GITHUB_EVENT_NAME"' in step["run"]
    assert '--requested "$REQUESTED_MARKET_DATE" --output "$GITHUB_OUTPUT"' in step["run"]

    publish = WORKFLOW["jobs"]["fetch-and-publish"]
    assert publish["needs"] == ["resolve-market-date", "schedule-gate"]
    assert publish["if"] == (
        "${{ !cancelled() && needs.resolve-market-date.result == 'success'"
        " && needs.resolve-market-date.outputs.skip != 'true' && needs.schedule-gate.outputs.run != 'false' }}"
    )
    assert publish["env"]["MARKET_DATE"] == "${{ needs.resolve-market-date.outputs.market_date }}"


def test_lookback_and_catalysts_use_the_resolved_market_date():
    steps = _steps("fetch-and-publish")
    assert '--market-date "$MARKET_DATE"' in steps["Update daily-news lookback files"]["run"]
    assert '--market-date "$MARKET_DATE"' in steps["Build market_catalysts.json"]["run"]


def test_scheduled_fallback_checks_for_a_built_input_before_dispatching_combine():
    run = _steps("fetch-and-publish")["Trigger combine-daily-snapshots"]["run"]
    check = run.index('python3 scripts/market_pulse_built.py --data-repo data-cache --market-date "$MARKET_DATE"')
    assert run.index('if [ "$GITHUB_EVENT_NAME" = "schedule" ]; then') < check < run.index("gh workflow run")


def _write_input(repo, market_date, is_valid=True):
    path = repo / "dailycombined" / "market_pulse_input.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"metadata": {"market_date": market_date}, "validation": {"is_valid": is_valid}}))


@pytest.mark.parametrize("stored,is_valid,expected", [
    ("2026-11-27", True, True),
    ("2026-11-25", True, False),   # an older session
    ("2026-11-27", False, False),  # built but failed validation: rebuild
])
def test_market_pulse_built(tmp_path, stored, is_valid, expected):
    _write_input(tmp_path, stored, is_valid)
    assert built.is_built(tmp_path, "2026-11-27") is expected
    assert built.main(["--data-repo", str(tmp_path), "--market-date", "2026-11-27"]) == (0 if expected else 1)


def test_market_pulse_built_without_a_file(tmp_path):
    assert built.is_built(tmp_path, "2026-11-27") is False


def test_worker_run_crossing_midnight_files_both_lookbacks_under_the_session(tmp_path, monkeypatch):
    # The Worker dispatched Tuesday's run (market_date=2026-07-14); it resolves at 00:10 EDT Wednesday.
    output = tmp_path / "github_output"
    now = datetime(2026, 7, 15, 4, 10, tzinfo=timezone.utc)
    assert resolve_main(["--event", "workflow_dispatch", "--requested", "2026-07-14", "--output", str(output)], now_utc=now) == 0
    market_date = dict(line.split("=", 1) for line in output.read_text().splitlines())["value"]
    assert market_date == "2026-07-14"

    monkeypatch.setattr(sys, "argv", [
        "update_news_lookback.py", "--data-repo-path", str(tmp_path), "--lookback-days", "7", "--market-date", market_date,
    ])
    lookback.main()  # wall clock is irrelevant: the date comes from --market-date
    for name in ("top_news_lookback.json", "sector_news_lookback.json"):
        rows = json.loads((tmp_path / "daily-news" / name).read_text())["data"]
        assert [row["market_date"] for row in rows] == ["2026-07-14"]


def test_lookback_rejects_a_malformed_market_date(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["update_news_lookback.py", "--data-repo-path", str(tmp_path), "--market-date", "2026-7-14x"])
    with pytest.raises(SystemExit):
        lookback.main()
