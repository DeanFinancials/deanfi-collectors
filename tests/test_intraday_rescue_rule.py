"""The rescue-handoff jq and handoffPlan apply the same newer-run rule."""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_rescue_and_timer_share_newer_run_rule():
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/market-data-intraday.yml").read_text())
    rescue = "\n".join(step.get("run", "") for step in workflow["jobs"]["rescue-handoff"]["steps"])
    timer = (REPO_ROOT / "scheduler/next-run.mjs").read_text()
    assert "select(.id > $RUN_ID)" in rescue and "per_page=100" in rescue
    assert "Number(run.id) > Number(current.id)" in timer and "per_page=100" in timer
