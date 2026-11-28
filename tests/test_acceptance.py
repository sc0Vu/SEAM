"""Acceptance tests in a plan (doc §15.1, stage 2): validated with the plan, run on
today's code before any work, where each must FAIL (it checks what the task adds),
and never shown to the worker. Real pytest on a throwaway snapshot, as in
test_claims.py: the tests here are this suite's own code."""

import json

import pytest

from seam_merge.coordinator.claims import CLAIMS_DIR, check_acceptance, check_claims
from seam_merge.coordinator.lead import Budget, Lead, PlanError, plan_from_dict
from seam_merge.coordinator.planner import PlanDraft
from seam_merge.planners.claude_code import PLAN_SCHEMA, ClaudeCodePlanner, plan_to_json
from seam_merge.store import TaskStore
from seam_merge.workers.claude_code import ClaudeCodeWorker
from tests.test_claims import R3_TRUE, ROTATE, LocalPytest, task
from tests.test_planner import FakeSandbox, result

# A lap counter that does not exist yet: the acceptance test fails today, as it should.
NEW_LAPS = ("from laps import LapCounter\n\n"
            "def test_one_lap_counts():\n"
            "    c = LapCounter()\n    c.cross_line()\n    assert c.laps == 1\n")
# A test that passes on today's code checks nothing the task adds.
ALREADY = ("from rot import rotate\n\n"
           "def test_x(tmp_path):\n    assert rotate(tmp_path / 'n') is None\n")


def plan_task(key, code=NEW_LAPS, **extra):
    return {"key": key, "type": "backend", "description": "d", "spec_ref": "s",
            "file_scope": [f"{key}.py"], "test_cmd": "t",
            "acceptance": {"scenario": "crossing the line once counts one lap", "code": code},
            **extra}


@pytest.fixture
def snapshot(tmp_path):
    (tmp_path / "rot.py").write_text(ROTATE)
    return tmp_path


def test_acceptance_fails_today_or_is_flagged(snapshot):
    got = check_acceptance([plan_task("laps"), plan_task("vacuous", ALREADY),
                            plan_task("broken", "def ("), {"key": "none"}],
                           snapshot, LocalPytest())
    assert [(r.task, r.outcome) for r in got] == [
        ("laps", "fails today"), ("vacuous", "passes already"), ("broken", "invalid")]


def test_acceptance_and_claims_run_in_separate_directories(snapshot):
    sandbox = LocalPytest()
    check_claims([task("fix", ("ignored", R3_TRUE))], snapshot, sandbox)
    got = check_acceptance([plan_task("laps")], snapshot, sandbox)
    assert [r.outcome for r in got] == ["fails today"]
    assert sandbox.calls[-1].endswith("seam_acceptance") and CLAIMS_DIR in sandbox.calls[0]


@pytest.mark.parametrize("bad", [
    {"scenario": "", "code": "x"}, {"scenario": "s"}, {"scenario": "s", "code": " "}, "text",
])
def test_malformed_acceptance_is_refused(bad):
    with pytest.raises(PlanError, match="acceptance"):
        plan_from_dict({"goal": "g", "tasks": [plan_task("a", acceptance=bad)]})


def test_spec_is_validated_and_kept():
    assert plan_from_dict({"goal": "g", "spec": "# Racer", "tasks": [plan_task("a")]}).spec \
        == "# Racer"
    assert plan_from_dict({"goal": "g", "tasks": [plan_task("a")]}).spec == ""
    with pytest.raises(PlanError, match="spec"):
        plan_from_dict({"goal": "g", "spec": ["x"], "tasks": [plan_task("a")]})


def test_planner_must_give_a_spec_and_acceptance_and_both_reach_the_plan_file(tmp_path):
    assert "spec" in PLAN_SCHEMA["required"]
    assert "acceptance" in PLAN_SCHEMA["properties"]["tasks"]["items"]["required"]
    draft_json = {"goal": "racer", "notes": "n", "spec": "# Racer\nLapCounter.laps",
                  "tasks": [{**plan_task("laps"), "blocked_by": [], "may_change_tests": [],
                             "claim_probes": []}]}
    draft = ClaudeCodePlanner(FakeSandbox(result(structured_output=draft_json))).plan(
        "make a racer", tmp_path)
    assert draft.plan.spec.startswith("# Racer")
    data = json.loads(plan_to_json(draft, "make a racer"))
    assert data["spec"].startswith("# Racer")
    assert data["tasks"][0]["acceptance"]["code"] == NEW_LAPS


def test_the_worker_never_sees_the_acceptance_test(tmp_path):
    """Hidden like a maintainer's test: a worker that saw it could write to it."""
    store = TaskStore(tmp_path / "s.sqlite")
    plan = plan_from_dict({"goal": "g", "tasks": [plan_task("laps")]})
    created = Lead(store, "g", Budget(0)).submit_plan(plan)
    prompt = ClaudeCodeWorker("w", "backend", FakeSandbox("")).prompt(created["laps"])
    assert "LapCounter()" not in prompt and "crossing the line" not in prompt


def test_the_plan_file_records_the_acceptance_check(snapshot):
    results = check_acceptance([plan_task("laps")], snapshot, LocalPytest())
    draft = PlanDraft(plan_from_dict({"goal": "g", "tasks": [plan_task("laps")]}))
    data = json.loads(plan_to_json(draft, "g", acceptance_check=results))
    assert data["acceptance_check"] == [{"task": "laps", "outcome": "fails today",
                                         "detail": data["acceptance_check"][0]["detail"]}]



def test_acceptance_code_must_parse_before_anything_is_spent():
    """A test that is not Python checks nothing; found at load, not after a run (the
    first real loop, 2026-11-29, ran a whole round on one)."""
    with pytest.raises(PlanError, match="not valid Python .line 2"):
        plan_from_dict({"goal": "g", "tasks": [plan_task("a", "def t():\n    x = 'oops\n")]})
