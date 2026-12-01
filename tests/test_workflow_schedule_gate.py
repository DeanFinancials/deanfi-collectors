"""Backup crons skip when a successful run already covered their session.

scripts/schedule_gate.py decides; each gated workflow runs it in a lock-free
schedule-gate job that its collect job waits for.
"""

import importlib.util
import json
import re
import urllib.parse
import shlex
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

spec = importlib.util.spec_from_file_location("schedule_gate", REPO_ROOT / "scripts" / "schedule_gate.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

UTC = timezone.utc
OWN_ID = 1000

# workflow -> (gated crons, --after, collect job). Other crons are not gated.
GATED = {
    "market-data-close.yml": (["20 21 * * 1-5", "45 3 * * 2-6"], "17:00", "fetch-and-publish"),
    "options-whales.yml": (["15 21 * * 1-5"], "17:00", "fetch-options-whales"),
    "etf-fund-flows.yml": (["0 1 * * 2-6"], "19:55", "fetch-and-publish"),
    "earnings-calendar.yml": (["45 3 * * 2-6"], "19:55", "fetch-and-publish"),
    "earnings-surprises.yml": (["5 4 * * 2-6"], "19:55", "fetch-and-publish"),
    "daily-news.yml": (["35 4 * * 2-6"], "20:55", "fetch-and-publish"),
    "sp-growth.yml": (["40 21 * * 1-5"], "17:00", "fetch-and-publish"),
    "analyst-trends.yml": (["0 2 * * 2-6", "0 3 * * 2-6"], "17:00", "fetch-and-publish"),
    "support-resistence.yml": (["0 9 * * 1-5", "0 10 * * 1-5"], "17:00", "fetch-support-resistence"),
}


def _run(run_id, created, status="completed", conclusion="success", event="workflow_dispatch"):
    return {"id": run_id, "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": status, "conclusion": conclusion, "event": event}


def _decide(runs, now, schedule="20 21 * * 1-5", after="17:00", event="schedule", **kw):
    calls = []

    def list_runs(boundary):
        calls.append(boundary)
        return runs(len(calls)) if callable(runs) else runs

    decision = gate.decide(event, schedule, ["20 21 * * 1-5", "0 1 * * 2-6", "5 4 * * 2-6", "45 3 * * 2-6"], after,
                           OWN_ID, list_runs, now=kw.pop("clock", lambda: now),
                           sleep=kw.pop("sleep", lambda s: None), **kw)
    return decision, calls


# Tue 2026-11-24, standard time: close 21:00 UTC, 17:00 ET = 22:00 UTC.
LATE_CLOSE_CRON = datetime(2026, 11, 25, 2, 10, tzinfo=UTC)  # 21:20 UTC cron started ~5h late
WORKER_CLOSE_RUN = datetime(2026, 11, 24, 22, 5, 3, tzinfo=UTC)  # 17:05 ET dispatch


def test_worker_run_already_succeeded_skips():
    decision, calls = _decide([_run(999, WORKER_CLOSE_RUN)], LATE_CLOSE_CRON)
    assert decision.run is False
    assert calls == [datetime(2026, 11, 24, 22, 0, tzinfo=UTC)]


def test_no_run_runs():
    assert _decide([], LATE_CLOSE_CRON)[0].run is True


@pytest.mark.parametrize("runs", [
    [_run(999, WORKER_CLOSE_RUN, conclusion="failure")],
    [_run(999, WORKER_CLOSE_RUN, conclusion="cancelled")],
    [_run(998, datetime(2026, 11, 24, 21, 55, tzinfo=UTC))],  # before 17:00 ET
    [_run(997, datetime(2026, 11, 23, 22, 5, tzinfo=UTC))],   # previous session
], ids=["failed", "cancelled", "before-boundary", "older-session"])
def test_failed_or_older_session_run_runs(runs):
    assert _decide(runs, LATE_CLOSE_CRON)[0].run is True


@pytest.mark.parametrize("event", ["workflow_dispatch", "push"])
def test_non_schedule_event_runs_without_reading_runs(event):
    decision, calls = _decide([_run(999, WORKER_CLOSE_RUN)], LATE_CLOSE_CRON, event=event)
    assert decision.run is True and calls == []


def test_cron_that_is_not_gated_runs():
    decision, calls = _decide([_run(999, WORKER_CLOSE_RUN)], LATE_CLOSE_CRON, schedule="30 3 * * *")
    assert decision.run is True and calls == []


def test_unreadable_run_list_fails_open():
    def broken(_):
        raise OSError("HTTP 502")
    decision = gate.decide("schedule", "20 21 * * 1-5", ["20 21 * * 1-5"], "17:00", OWN_ID,
                           broken, now=lambda: LATE_CLOSE_CRON)
    assert decision.run is True and "could not read runs" in decision.reason


def test_daylight_time_boundary_is_17_00_edt():
    # Tue 2026-07-14: 17:00 EDT = 21:00 UTC; the 21:20 UTC cron is 17:20 EDT.
    now = datetime(2026, 7, 15, 3, 0, tzinfo=UTC)
    decision, calls = _decide([_run(999, datetime(2026, 7, 14, 21, 5, tzinfo=UTC))], now)
    assert decision.run is False
    assert calls == [datetime(2026, 7, 14, 21, 0, tzinfo=UTC)]


def test_cron_due_after_midnight_et_maps_to_the_evening_session():
    # 04:05 UTC Wed 2026-07-15 is 00:05 EDT: it backs up Tuesday's 20:00 ET slot.
    now = datetime(2026, 7, 15, 13, 30, tzinfo=UTC)  # started ~9h late
    decision, calls = _decide([_run(999, datetime(2026, 7, 15, 0, 0, 4, tzinfo=UTC))], now,
                              schedule="5 4 * * 2-6", after="19:55")
    assert calls == [datetime(2026, 7, 14, 23, 55, tzinfo=UTC)]
    assert decision.run is False


def test_dst_change_week_uses_each_days_offset():
    # Mon 2026-03-09 is the first EDT session: 17:00 EDT = 21:00 UTC (not 22:00).
    now = datetime(2026, 3, 10, 2, 0, tzinfo=UTC)
    assert _decide([], now)[1] == [datetime(2026, 3, 9, 21, 0, tzinfo=UTC)]
    # Mon 2026-11-02 is the first EST session after the fall change: 17:00 EST = 22:00 UTC.
    now = datetime(2026, 11, 3, 2, 0, tzinfo=UTC)
    assert _decide([], now)[1] == [datetime(2026, 11, 2, 22, 0, tzinfo=UTC)]


def test_holiday_cron_runs_as_before():
    # Thanksgiving Thu 2026-11-26: the 21:20 UTC cron follows no new session.
    now = datetime(2026, 11, 27, 2, 0, tzinfo=UTC)
    decision, calls = _decide([_run(999, datetime(2026, 11, 26, 22, 5, tzinfo=UTC))], now)
    assert decision.run is True and calls == []
    assert "follows no new NYSE session" in decision.reason


def test_early_close_day_is_still_gated():
    # Fri 2026-11-27 closes at 13:00 ET; Sat 01:00 UTC cron backs up Friday's 20:00 ET slot.
    now = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)
    decision, calls = _decide([_run(999, datetime(2026, 11, 28, 1, 0, 2, tzinfo=UTC))], now,
                              schedule="0 1 * * 2-6", after="19:55")
    assert calls == [datetime(2026, 11, 28, 0, 55, tzinfo=UTC)]
    assert decision.run is False


def test_weekend_cron_runs_as_before():
    # A Sunday 01:00 UTC fire (Sat evening ET) follows no new session.
    now = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)
    assert _decide([], now, schedule="0 1 * * 2-6", after="19:55")[0].run is True


@pytest.mark.parametrize("now,session_boundary", [
    # Mon 2026-11-23 session (EST), cron due Tue 03:45 UTC, started ~6h late.
    (datetime(2026, 11, 24, 9, 50, tzinfo=UTC), datetime(2026, 11, 23, 22, 0, tzinfo=UTC)),
    # Mon 2026-07-13 session (EDT), cron due Tue 03:45 UTC = 23:45 EDT Monday.
    (datetime(2026, 7, 14, 11, 0, tzinfo=UTC), datetime(2026, 7, 13, 21, 0, tzinfo=UTC)),
    # Fri 2026-11-20 session (EST): the Saturday 03:45 UTC fire backs up Friday.
    (datetime(2026, 11, 21, 8, 0, tzinfo=UTC), datetime(2026, 11, 20, 22, 0, tzinfo=UTC)),
    # Fri 2026-07-17 session (EDT): Saturday 03:45 UTC = 23:45 EDT Friday.
    (datetime(2026, 7, 18, 8, 0, tzinfo=UTC), datetime(2026, 7, 17, 21, 0, tzinfo=UTC)),
    # Fri 2026-11-27 early close (13:00 EST): Saturday's fire still backs up Friday.
    (datetime(2026, 11, 28, 8, 0, tzinfo=UTC), datetime(2026, 11, 27, 22, 0, tzinfo=UTC)),
    # Started after Tuesday's open (10:00 EST) or just before its close: still Monday's.
    (datetime(2026, 11, 24, 15, 0, tzinfo=UTC), datetime(2026, 11, 23, 22, 0, tzinfo=UTC)),
    (datetime(2026, 11, 24, 20, 59, tzinfo=UTC), datetime(2026, 11, 23, 22, 0, tzinfo=UTC)),
], ids=["mon-est", "mon-edt", "fri-est", "fri-edt", "fri-early-close",
        "started-after-next-open", "started-before-next-close"])
def test_second_close_cron_backs_up_the_session_that_just_closed(now, session_boundary):
    worker_run = _run(999, session_boundary + timedelta(minutes=5))
    decision, calls = _decide([worker_run], now, schedule="45 3 * * 2-6")
    assert calls == [session_boundary]
    assert decision.run is False


def test_second_close_cron_on_a_holiday_night_runs_as_before():
    # Thanksgiving Thu 2026-11-26: Fri 03:45 UTC follows no new session.
    now = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)
    decision, calls = _decide([_run(999, datetime(2026, 11, 25, 22, 5, tzinfo=UTC))], now,
                              schedule="45 3 * * 2-6")
    assert decision.run is True and calls == []
    assert "follows no new NYSE session" in decision.reason


def test_waits_for_an_earlier_active_run_then_skips_on_its_success():
    def runs(call):
        if call == 1:
            return [_run(999, WORKER_CLOSE_RUN, status="in_progress", conclusion=None)]
        return [_run(999, WORKER_CLOSE_RUN)]
    sleeps = []
    decision, calls = _decide(runs, LATE_CLOSE_CRON, sleep=sleeps.append)
    assert decision.run is False and len(calls) == 2 and sleeps == [gate.POLL_SECONDS]


def test_wait_is_bounded_then_runs():
    clock = iter([LATE_CLOSE_CRON, LATE_CLOSE_CRON + timedelta(minutes=5), LATE_CLOSE_CRON + timedelta(minutes=11)])
    active = [_run(999, WORKER_CLOSE_RUN, status="queued", conclusion=None)]
    decision, calls = _decide(active, LATE_CLOSE_CRON, clock=lambda: next(clock))
    assert decision.run is True and len(calls) == 2 and "after waiting" in decision.reason


def test_later_active_runs_are_not_waited_for():
    # Two late duplicates must not wait on each other: only lower run ids count.
    later = [_run(OWN_ID + 1, LATE_CLOSE_CRON, status="queued", conclusion=None, event="schedule")]
    decision, calls = _decide(later, LATE_CLOSE_CRON)
    assert decision.run is True and len(calls) == 1


class _Response:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    def read(self):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_github_runs_requests_runs_created_since_the_boundary(monkeypatch):
    seen = []

    def fake_urlopen(request, timeout):
        seen.append((request, timeout))
        return _Response({"workflow_runs": [{"id": 1}]})
    monkeypatch.setattr(gate.urllib.request, "urlopen", fake_urlopen)
    fetch = gate.github_runs("https://api.github.com", "owner/repo", "options-whales.yml", "tok")
    assert fetch(datetime(2026, 11, 24, 22, 0, tzinfo=UTC)) == [{"id": 1}]
    request, timeout = seen[0]
    url = urllib.parse.urlsplit(request.full_url)
    assert url.path == "/repos/owner/repo/actions/workflows/options-whales.yml/runs"
    query = urllib.parse.parse_qs(url.query)
    assert query == {"created": [">=2026-11-24T22:00:00Z"], "per_page": ["100"], "exclude_pull_requests": ["true"]}
    assert request.get_header("Authorization") == "Bearer tok"
    assert request.get_header("Accept") == "application/vnd.github+json"
    assert timeout == 30


@pytest.mark.parametrize("conclusion,expected", [("success", "run=false\n"), ("failure", "run=true\n")])
def test_main_on_a_schedule_event_reads_the_api(tmp_path, monkeypatch, conclusion, expected):
    out = tmp_path / "out"
    for key, value in {"GITHUB_OUTPUT": str(out), "GITHUB_EVENT_NAME": "schedule",
                       "EVENT_SCHEDULE": "20 21 * * 1-5", "GITHUB_REPOSITORY": "owner/repo",
                       "GITHUB_RUN_ID": str(OWN_ID), "GH_TOKEN": "tok"}.items():
        monkeypatch.setenv(key, value)
    run = _run(999, WORKER_CLOSE_RUN, conclusion=conclusion)
    monkeypatch.setattr(gate.urllib.request, "urlopen", lambda request, timeout: _Response({"workflow_runs": [run]}))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return LATE_CLOSE_CRON
    monkeypatch.setattr(gate, "datetime", Clock)
    assert gate.main(["--workflow", "market-data-close.yml", "--cron", "20 21 * * 1-5", "--after", "17:00"]) == 0
    assert out.read_text() == expected


def test_main_writes_step_output(tmp_path, monkeypatch):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    assert gate.main(["--workflow", "x.yml", "--cron", "20 21 * * 1-5", "--after", "17:00"]) == 0
    assert out.read_text() == "run=true\n"


# --- workflow wiring ------------------------------------------------------

def _doc(name):
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _needs(job):
    needs = job.get("needs")
    return [needs] if isinstance(needs, str) else needs or []


@pytest.mark.parametrize("name", sorted(GATED))
def test_gate_job_lists_exactly_the_gated_crons(name):
    crons, after, _ = GATED[name]
    doc = _doc(name)
    job = doc["jobs"]["schedule-gate"]
    step = next(s for s in job["steps"] if s.get("id") == "gate")
    words = shlex.split(step["run"])
    assert words[:2] == ["python3", "scripts/schedule_gate.py"]
    assert words[words.index("--workflow") + 1] == name
    assert [words[i + 1] for i, w in enumerate(words) if w == "--cron"] == crons
    assert words[words.index("--after") + 1] == after
    scheduled = [entry["cron"] for entry in doc[True]["schedule"]]  # PyYAML reads `on` as True
    assert set(crons) <= set(scheduled)
    assert step["env"] == {"EVENT_SCHEDULE": "${{ github.event.schedule }}", "GH_TOKEN": "${{ github.token }}"}


@pytest.mark.parametrize("name", sorted(GATED))
def test_gate_job_is_light_lock_free_and_fails_open(name):
    job = _doc(name)["jobs"]["schedule-gate"]
    assert "concurrency" not in job
    assert job["permissions"] == {"contents": "read", "actions": "read"}
    assert job["timeout-minutes"] <= 15
    assert job["outputs"]["run"] == "${{ steps.gate.outputs.run == 'false' && 'false' || 'true' }}"
    # Every step is schedule-only; etf-fund-flows also skips them for its ungated 03:30 cron.
    condition = "github.event_name == 'schedule'"
    if name == "etf-fund-flows.yml":
        condition += " && github.event.schedule != '30 3 * * *'"
    for step in job["steps"]:
        assert step["if"] == condition, step["name"]
        assert step["continue-on-error"] is True, step["name"]
    install = next(s for s in job["steps"] if s["name"] == "Install gate dependencies")
    assert install["run"] == "pip install $(grep -E '^(pandas|requests|pandas_market_calendars)>=' requirements.txt)"


def test_gate_install_pattern_matches_the_pinned_requirements():
    lines = (REPO_ROOT / "requirements.txt").read_text().splitlines()
    picked = sorted(re.match(r"^(pandas|requests|pandas_market_calendars)>=", line).group(1)
                    for line in lines if re.match(r"^(pandas|requests|pandas_market_calendars)>=", line))
    assert picked == ["pandas", "pandas_market_calendars", "requests"]


def test_close_has_a_gated_backup_due_after_the_no_close_window():
    # From about 20:00 to 21:30 ET Yahoo's daily bar has no close, so the breadth guard
    # fails a close run that starts then; a late-started 21:20 UTC backup often does.
    # Pinned: every close cron is gated, and one is due 03:00-09:59 UTC (22:00 EST /
    # 23:00 EDT or later), after that window even when it starts on time.
    doc = _doc("market-data-close.yml")
    scheduled = [e["cron"] for e in doc[True]["schedule"]]
    step = next(s for s in doc["jobs"]["schedule-gate"]["steps"] if s.get("id") == "gate")
    words = shlex.split(step["run"])
    assert sorted(words[i + 1] for i, w in enumerate(words) if w == "--cron") == sorted(scheduled)
    assert [c for c in scheduled if 3 <= int(c.split()[1]) <= 9], scheduled


def test_stock_whales_is_not_gated():
    # A budget-cut stock-whales run succeeds without covering its session; later runs finish it.
    doc = _doc("stock-whales.yml")
    assert "schedule-gate" not in doc["jobs"]
    assert "schedule_gate.py" not in (WORKFLOWS / "stock-whales.yml").read_text()


def test_options_whales_test_runs_do_not_publish():
    publish = _doc("options-whales.yml")["jobs"]["publish-options-whales"]
    assert publish["if"] == (
        "${{ !cancelled() && needs.fetch-options-whales.result == 'success' && inputs.test_mode != true }}"
    )


def test_docs_table_matches_the_gated_workflows():
    text = (REPO_ROOT / "docs" / "workflows.md").read_text()
    table = text[text.index("| Workflow | Gated cron |"):].split("\n\n")[0].splitlines()[2:]
    rows = {}
    for row in table:
        cells = [c.strip().strip("`") for c in row.strip("|").split("|")]
        rows[cells[0]] = ([c.strip().strip("`") for c in cells[1].split(",")], cells[2].split()[0])
    assert rows == {name: (crons, after) for name, (crons, after, _) in GATED.items()}


@pytest.mark.parametrize("name", sorted(GATED))
def test_collect_job_fails_open_on_a_failed_gate_job_and_later_jobs_follow_it(name):
    _, _, collect = GATED[name]
    jobs = _doc(name)["jobs"]
    assert "schedule-gate" in _needs(jobs[collect])
    condition = str(jobs[collect]["if"])
    # Not "== 'true'": a failed, timed-out or cancelled gate job leaves the output empty.
    assert "!cancelled()" in condition
    assert re.search(r"needs\.schedule-gate\.outputs\.run\s*!=\s*'false'", condition)
    for job_name, job in jobs.items():
        condition = str(job.get("if", ""))
        assert "always()" not in condition, f"{name}: {job_name} would run after a workflow cancel"
        # dst-gate (test_workflow_dst_gate.py) runs before the collect job and publishes nothing.
        if job_name in {"schedule-gate", "resolve-market-date", "dst-gate"}:
            continue
        needs = _needs(job)
        assert job_name == collect or collect in needs, f"{name}: {job_name} must run after the collect job"
        # With !cancelled() the implicit success() check is gone, so every other
        # needed job's result must be checked explicitly.
        if "!cancelled()" in condition:
            for needed in needs:
                if needed != "schedule-gate":
                    assert f"needs.{needed}.result == 'success'" in condition, f"{name}: {job_name} / {needed}"
        else:
            # The implicit success() also covers the gate (an ancestor), so a failed
            # gate job would skip this job even though the collect job ran.
            pytest.fail(f"{name}: {job_name} needs an explicit !cancelled() result check")


def test_dispatch_inputs_and_schedule_defaults_are_unchanged():
    etf = _doc("etf-fund-flows.yml")
    assert etf[True]["workflow_dispatch"]["inputs"]["mode"]["default"] == "test"
    assert [e["cron"] for e in etf[True]["schedule"]] == ["0 1 * * 2-6", "30 3 * * *"]
    options = _doc("options-whales.yml")[True]["workflow_dispatch"]["inputs"]
    assert options["lookback_days"]["default"] == "5" and options["test_mode"]["default"] is False
    assert [e["cron"] for e in _doc("stock-whales.yml")[True]["schedule"]] == ["20 13-22 * * 1-5", "30 1 * * 2-6"]


def test_sp_growth_failed_fetch_fails_the_run_after_publishing():
    # The gate treats a success as covering the session, so a failed fetch must fail the run.
    steps = _doc("sp-growth.yml")["jobs"]["fetch-and-publish"]["steps"]
    names = [s["name"] for s in steps]
    fetch = steps[names.index("Fetch S&P growth metrics")]
    assert fetch["id"] == "fetch" and fetch["continue-on-error"] is True
    final = steps[-1]
    assert names.index("Commit and push") < len(steps) - 1
    assert final["if"] == "steps.fetch.outcome == 'failure'"
    assert "exit 1" in final["run"] and "::error::" in final["run"]
    assert "continue-on-error" not in final


def _decide_for(name, schedule, runs, now):
    crons, after, _ = GATED[name]
    return gate.decide("schedule", schedule, crons, after, OWN_ID, lambda boundary: runs,
                       now=lambda: now, sleep=lambda s: None)


def test_analyst_trends_backup_skips_after_the_worker_22_00_run():
    # Mon 2026-11-30 session (EST). Worker dispatch at 22:00 ET = 03:00 UTC Tue;
    # the 03:00 UTC cron starts ~8 hours late.
    worker = _run(999, datetime(2026, 12, 1, 3, 0, 5, tzinfo=UTC))
    late_cron = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)
    assert _decide_for("analyst-trends.yml", "0 3 * * 2-6", [worker], late_cron).run is False
    assert _decide_for("analyst-trends.yml", "0 3 * * 2-6", [], late_cron).run is True


def test_support_resistance_backup_skips_after_the_worker_05_00_run():
    # Tue 2026-12-01 05:00 EST = 10:00 UTC, 13 hours after Monday's close: still mapped
    # to the Monday session, so the Worker's 05:00 run covers it.
    worker = _run(999, datetime(2026, 12, 1, 10, 0, 5, tzinfo=UTC))
    late_cron = datetime(2026, 12, 1, 22, 0, tzinfo=UTC)
    assert _decide_for("support-resistence.yml", "0 10 * * 1-5", [worker], late_cron).run is False
    # Monday's 05:00 cron follows Friday's session (61 hours earlier): never gated.
    monday = datetime(2026, 11, 30, 22, 0, tzinfo=UTC)
    monday_worker = _run(998, datetime(2026, 11, 30, 10, 0, 5, tzinfo=UTC))
    assert _decide_for("support-resistence.yml", "0 10 * * 1-5", [monday_worker], monday).run is True
