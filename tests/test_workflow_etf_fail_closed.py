"""A failed ETF fund flows generation publishes nothing and fails the job.

A crash part-way through writing can leave a partial file in
etffundflows/output/. Publishing after a failure would push that file (and a
fresh data_freshness timestamp) over the last good copy. A run whose ETFIQ
edition is not new writes nothing, so it must not refresh freshness either.
"""

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "etf-fund-flows.yml"
GENERATE = "Generate ETF fund flows"
# Status functions that let a step run after an earlier step failed.
RUNS_AFTER_FAILURE = re.compile(r"\b(always|failure)\s*\(\)|!\s*cancelled\s*\(\)")


def _steps():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["fetch-and-publish"]["steps"]


def _writes_to_data_repo(step):
    """Copies into the data-cache checkout, rewrites its freshness file, or pushes."""
    script = str(step.get("run", ""))
    return bool(re.search(r"\bcp\s+\S+\s+data-cache/", script)) or "git push" in script or (
        "data_freshness.json" in script and "write_text" in script)


def _steps_that_run_after(steps, failed_index):
    """GitHub step semantics: once a step fails (without continue-on-error),
    later steps run only if their `if:` uses always(), failure() or !cancelled()."""
    if steps[failed_index].get("continue-on-error"):
        return steps[failed_index + 1:]
    return [s for s in steps[failed_index + 1:] if RUNS_AFTER_FAILURE.search(str(s.get("if", "")))]


def test_failed_generation_skips_every_step_that_writes_deanfi_data():
    steps = _steps()
    names = [s.get("name") for s in steps]
    after = _steps_that_run_after(steps, names.index(GENERATE))
    leaking = [s.get("name") for s in after if _writes_to_data_repo(s)]
    assert leaking == [], "a failed generation must not publish partial output"


def test_publish_steps_exist_after_generation():
    # Guards the test above against passing because the publish steps moved or vanished.
    steps = _steps()
    names = [s.get("name") for s in steps]
    publish = [i for i, s in enumerate(steps) if _writes_to_data_repo(s)]
    assert publish and min(publish) > names.index(GENERATE)


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _freshness_after_copy(tmp_path, outputs):
    """Run the workflow's copy + freshness steps against a throwaway data repo.

    outputs maps paths under etffundflows/output/ to their text.
    """
    steps = {s.get("name"): s for s in _steps()}
    data = tmp_path / "data-cache"
    (data / "etf-fund-flows" / "daily").mkdir(parents=True)
    (data / "etf-fund-flows" / "etf_flows_latest.json").write_text(PUBLISHED)
    (data / "etf-fund-flows" / "daily" / "2026-11-24.json").write_text(PUBLISHED)
    (data / "data_freshness.json").write_text(
        json.dumps({"sections": {"etf-fund-flows": {"last_updated": "2026-11-25T03:30:00Z"}}}))
    _git(data, "init", "-q")
    _git(data, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".")
    _git(data, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "seed")

    out = tmp_path / "etffundflows" / "output"
    out.mkdir(parents=True)
    for rel, text in outputs.items():
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        (out / rel).write_text(text)

    for name in ("Copy to data repo", "Update data freshness"):
        subprocess.run(["bash", "-e", "-c", steps[name]["run"]], cwd=tmp_path, check=True,
                       capture_output=True)
    section = json.loads((data / "data_freshness.json").read_text())["sections"]["etf-fund-flows"]
    return section, data / "etf-fund-flows"


def _copy_result(tmp_path, outputs):
    """Run only the copy step; return its exit code and the data-cache section's files."""
    steps = {s.get("name"): s for s in _steps()}
    section = tmp_path / "data-cache" / "etf-fund-flows"
    (section / "daily").mkdir(parents=True)
    (section / "etf_flows_latest.json").write_text(PUBLISHED)
    out = tmp_path / "etffundflows" / "output"
    out.mkdir(parents=True)
    for rel, text in outputs.items():
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        (out / rel).write_text(text)
    result = subprocess.run(["bash", "-e", "-c", steps["Copy to data repo"]["run"]], cwd=tmp_path,
                            capture_output=True, text=True)
    files = {p.relative_to(section).as_posix(): p.read_text() for p in section.rglob("*") if p.is_file()}
    return result.returncode, files


PUBLISHED = '{"meta": {"as_of": "2026-11-24"}}'
NEW = '{"meta": {"as_of": "2026-11-25"}}'


def test_edition_not_new_copies_nothing_and_keeps_freshness(tmp_path):
    """The collector writes nothing when ETFIQ's edition is not newer."""
    section, published = _freshness_after_copy(tmp_path, {})
    assert section["last_updated"] == "2026-11-25T03:30:00Z"
    assert (published / "etf_flows_latest.json").read_text() == PUBLISHED


@pytest.mark.parametrize("missing", ["etf_flows_history.json", "daily/2026-11-25.json"])
def test_new_edition_missing_a_file_fails_the_copy_and_changes_nothing(tmp_path, missing):
    outputs = {"etf_flows_latest.json": NEW, "etf_flows_history.json": "{}", "daily/2026-11-25.json": NEW}
    del outputs[missing]
    code, files = _copy_result(tmp_path, outputs)
    assert code != 0
    assert files == {"etf_flows_latest.json": PUBLISHED}


def test_bad_as_of_in_latest_fails_the_copy(tmp_path):
    bad = '{"meta": {"as_of": "../../x"}}'
    code, files = _copy_result(tmp_path, {"etf_flows_latest.json": bad, "etf_flows_history.json": "{}"})
    assert code != 0
    assert files == {"etf_flows_latest.json": PUBLISHED}


def test_new_edition_is_copied_with_its_archive_and_refreshes_freshness(tmp_path):
    section, published = _freshness_after_copy(tmp_path, {
        "etf_flows_latest.json": NEW, "etf_flows_history.json": "{}", "daily/2026-11-25.json": NEW})
    assert section["last_updated"] != "2026-11-25T03:30:00Z"
    assert (published / "etf_flows_latest.json").read_text() == NEW
    assert (published / "daily" / "2026-11-25.json").read_text() == NEW
    assert (published / "daily" / "2026-11-24.json").read_text() == PUBLISHED
