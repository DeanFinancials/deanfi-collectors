"""Implied-volatility freshness moves only when an IV script wrote output this run.

The IV scripts run with `|| true` and write nothing when they refuse, so the
market workflows must not bump implied-volatility's last_updated without a file.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ["market-data-intraday.yml", "market-data-close.yml"]
OLD = "2026-01-01T00:00:00Z"


def _freshness_script(name):
    doc = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / name).read_text())
    for job in doc["jobs"].values():
        for step in job.get("steps", []):
            if step.get("name") == "Update data freshness":
                return re.search(r"<< 'PY'\n(.*?)\nPY", step["run"], re.DOTALL).group(1)
    raise AssertionError(f"{name}: no Update data freshness step")


def _run(tmp_path, name, iv_files):
    (tmp_path / "data-cache").mkdir()
    sections = {s: {"last_updated": OLD} for s in
                ("advance-decline", "major-indexes", "meanreversion", "implied-volatility")}
    (tmp_path / "data-cache" / "data_freshness.json").write_text(json.dumps({"sections": sections}))
    (tmp_path / "impliedvol").mkdir()
    for f in iv_files:
        (tmp_path / "impliedvol" / f).write_text("{}")
    subprocess.run([sys.executable, "-c", _freshness_script(name)], cwd=tmp_path, check=True)
    return json.loads((tmp_path / "data-cache" / "data_freshness.json").read_text())["sections"]


@pytest.mark.parametrize("name", WORKFLOWS)
def test_no_iv_output_keeps_iv_freshness(tmp_path, name):
    sections = _run(tmp_path, name, [])
    assert sections["implied-volatility"]["last_updated"] == OLD
    for section in ("advance-decline", "major-indexes", "meanreversion"):
        assert sections[section]["last_updated"] != OLD


@pytest.mark.parametrize("name", WORKFLOWS)
def test_any_iv_output_bumps_iv_freshness(tmp_path, name):
    sections = _run(tmp_path, name, ["vix_options_snapshot.json"])
    assert sections["implied-volatility"]["last_updated"] != OLD


def test_iv_outputs_are_gitignored_so_existence_means_produced_this_run():
    tracked = subprocess.run(["git", "ls-files", "impliedvol/*.json"], cwd=REPO_ROOT,
                             capture_output=True, text=True, check=True).stdout
    assert tracked == ""
    ignored = subprocess.run(["git", "check-ignore", "-q", "impliedvol/vix_options_snapshot.json"], cwd=REPO_ROOT)
    assert ignored.returncode == 0
