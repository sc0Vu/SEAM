"""The build loop (seam_merge/coordinator/loop.py, doc §15.2): its decisions, and the
driver over fake steps. No model calls and no real runs: the steps are scripted, so
what is tested is the order of steps, where it waits for the human, and every stop."""

import json

import pytest

from seam_merge import cli
from seam_merge.coordinator import loop as L

EXAMPLES_PLAN = "examples/greeter/case1.json"


def state(**kw):
    return L.LoopState(plan="p.json", goal="g", budget_usd=5.0, **kw)


def ev(blocking=0, complete=None, passed=(), goal="fix it"):
    gaps = [{"task": f"t{i}", "kind": "not done", "detail": "x"} for i in range(blocking)]
    return {"complete": blocking == 0 if complete is None else complete, "gaps": gaps,
            "passed": list(passed), "target": "main@abc", "revision_goal": goal}


# -- decisions ----------------------------------------------------------------------

def test_escalations_pause_and_a_limit_stops_after_a_run():
    s = state()
    L.after_run(s, escalated=[3], stopped="")
    assert s.phase == L.PAUSED and "[3]" in s.reason and "rule on them" in s.reason
    s = state()
    L.after_run(s, escalated=[], stopped="budget")
    assert s.phase == L.STOPPED and "budget" in s.reason
    s = state()
    L.after_run(s, [], "")
    assert s.phase == L.EVALUATE


def test_evaluation_decides_done_revise_or_stop():
    s = state()
    L.after_evaluate(s, ev(0))
    assert s.phase == L.DONE and s.history[-1]["complete"]
    s = state()
    L.after_evaluate(s, ev(3))
    assert s.phase == L.REVISE and s.history[-1]["revision_goal"] == "fix it"
    s.round = 2
    L.after_evaluate(s, ev(3))  # the revision did not reduce the gaps
    assert s.phase == L.STOPPED and s.reason.startswith("no progress: 3")
    s = state(max_rounds=1)
    s.round = 2
    L.after_evaluate(s, ev(2))
    assert s.phase == L.STOPPED and "round cap" in s.reason
    s = state(planning_usd=5.0)
    L.after_evaluate(s, ev(2))
    assert s.phase == L.STOPPED and "budget" in s.reason


def test_progress_lets_the_loop_go_on():
    s = state()
    L.after_evaluate(s, ev(3))
    s.round = 2
    L.after_evaluate(s, ev(1))
    assert s.phase == L.REVISE


def test_a_revised_plan_waits_for_approval_unless_auto():
    s = state()
    L.after_revise(s, "r2.json", 0.1)
    assert s.phase == L.APPROVE and s.pending == "r2.json" and s.planning_usd == 0.1
    with pytest.raises(L.LoopError, match="nothing to approve"):
        L.approve(state())
    L.approve(s)
    assert s.phase == L.AMEND
    a = state(auto=True)
    L.after_revise(a, "r2.json", 0.1)
    assert a.phase == L.AMEND
    broke = state(planning_usd=4.95)
    L.after_revise(broke, "r2.json", 0.1)
    assert broke.phase == L.STOPPED and "planning" in broke.reason


def test_amend_starts_the_next_round_on_the_new_plan():
    s = state(pending="r2.json", phase=L.AMEND)
    L.after_amend(s, "g-r2")
    assert (s.plan, s.goal, s.round, s.phase, s.pending) == ("r2.json", "g-r2", 2, L.RUN, None)


def test_merged_work_is_kept_and_rechecked_in_later_rounds():
    s = state()
    tasks = [{"key": "laps", "acceptance": {"scenario": "s", "code": "c"}},
             {"key": "hud"}, {"key": "menu", "acceptance": {"scenario": "s", "code": "m"}}]
    L.remember_merged(s, tasks, ["laps", "hud"])
    L.remember_merged(s, tasks, ["laps"])  # no duplicates
    assert s.accepted == [{"key": "laps", "goal": "g",
                           "acceptance": {"scenario": "s", "code": "c"}}]
    assert L.regression_tasks(s, set()) == []  # same goal: the plan evaluates it itself
    s.goal = "g-r2"
    (reg,) = L.regression_tasks(s, set())
    assert reg["key"] == "laps@g" and reg["acceptance"]["code"] == "c"
    assert L.regression_tasks(s, {"laps"}) == []  # the current plan still has it


def test_state_round_trips_and_a_missing_one_is_explained(tmp_path):
    s = state(settings={"name": "g"})
    s.history.append({"round": 1})
    s.save(tmp_path / "loop.json")
    assert L.LoopState.load(tmp_path / "loop.json") == s
    with pytest.raises(L.LoopError, match="no loop"):
        L.LoopState.load(tmp_path / "nope.json")


# -- the driver ---------------------------------------------------------------------

class Steps:
    """Scripted steps: evaluations come from `evals`, runs from `runs`."""

    def __init__(self, evals, runs=None):
        self.evals, self.runs, self.log = list(evals), list(runs or []), []

    def plan_tasks(self, s):
        return []

    def run(self, s):
        self.log.append(("run", s.goal))
        return self.runs.pop(0) if self.runs else ([], "")

    def evaluate(self, s):
        self.log.append(("evaluate", s.goal))
        return self.evals.pop(0)

    def revise(self, s, goal, fresh=False):
        self.log.append(("revise", goal))
        self.fresh = getattr(self, "fresh", []) + [fresh]
        return f"r{s.round + 1}.json", 0.05

    def amend(self, s):
        self.log.append(("amend", s.pending))
        return f"g-r{s.round + 1}"


def test_a_round_runs_evaluates_revises_then_waits_for_approval():
    saves = []
    steps = Steps([ev(2), ev(0)])
    s = L.drive(state(), steps, saves.append, log=lambda m: None)
    assert s.phase == L.APPROVE and steps.log == [("run", "g"), ("evaluate", "g"),
                                                  ("revise", "fix it")]
    assert len(saves) == 3  # after every step
    L.approve(s)
    L.drive(s, steps, saves.append, log=lambda m: None)
    assert s.phase == L.DONE and s.round == 2
    assert steps.log[3:] == [("amend", "r2.json"), ("run", "g-r2"), ("evaluate", "g-r2")]


def test_auto_goes_round_to_round_without_waiting():
    steps = Steps([ev(3), ev(1), ev(0)])
    s = L.drive(state(auto=True), steps, lambda s: None, log=lambda m: None)
    assert s.phase == L.DONE and s.round == 3
    assert [k for k, _ in steps.log].count("amend") == 2


def test_auto_still_pauses_on_an_escalation_and_stops_without_progress():
    steps = Steps([ev(2)], runs=[([7], "")])
    s = L.drive(state(auto=True), steps, lambda s: None, log=lambda m: None)
    assert s.phase == L.PAUSED and steps.log == [("run", "g")]
    L.resume(s)
    steps.evals = [ev(2), ev(2)]
    L.drive(s, steps, lambda s: None, log=lambda m: None)
    assert s.phase == L.STOPPED and s.reason.startswith("no progress")


def test_a_failing_step_leaves_the_phase_to_retry():
    class Broken(Steps):
        def evaluate(self, s):
            raise L.LoopError("sandbox down")
    s = state(phase=L.EVALUATE)
    with pytest.raises(L.LoopError):
        L.drive(s, Broken([]), lambda s: None, log=lambda m: None)
    assert s.phase == L.EVALUATE


# -- the CLI ------------------------------------------------------------------------

@pytest.fixture
def fake_steps(monkeypatch):
    made = []

    class FakeCliSteps(Steps):
        def __init__(self, repo, state_dir):
            super().__init__(FakeCliSteps.evals)
            made.append(self)

        def _goal_tasks(self, goal):
            return []

        def taken_goals(self):
            return set()

    FakeCliSteps.evals = []
    monkeypatch.setattr(cli, "CliSteps", FakeCliSteps)
    return FakeCliSteps


def test_seam_loop_start_wait_approve_finish(tmp_path, fake_steps, capsys):
    base = ["loop", "--repo", str(tmp_path), "--state-dir", str(tmp_path / "s")]
    fake_steps.evals = [ev(2)]
    assert cli.main([*base, "--plan", EXAMPLES_PLAN, "--budget-usd", "3"]) == 0
    out = capsys.readouterr().out
    assert "loop: round 1, approve: review the revised plan r2.json" in out
    saved = json.loads((tmp_path / "s" / "loop.json").read_text())
    assert saved["phase"] == "approve" and saved["settings"]["name"].startswith("v1-case-1")
    # a second loop cannot start while this one is open
    assert cli.main([*base, "--plan", EXAMPLES_PLAN]) == 1
    assert "in progress" in capsys.readouterr().err
    # continuing without approval just reports
    assert cli.main(base) == 0 and "approve" in capsys.readouterr().out
    fake_steps.evals = [ev(0)]
    assert cli.main([*base, "--approve"]) == 0
    assert "loop: round 2, done: complete" in capsys.readouterr().out
    assert cli.main([*base, "--status"]) == 0
    assert "round 1: 2 blocking gap(s)" in capsys.readouterr().out


def test_seam_loop_stop_and_sandbox_consistency(tmp_path, fake_steps, capsys):
    base = ["loop", "--repo", str(tmp_path), "--state-dir", str(tmp_path / "s")]
    fake_steps.evals = [ev(2)]
    assert cli.main([*base, "--plan", EXAMPLES_PLAN]) == 0
    assert cli.main([*base, "--unsafe-host"]) == 1  # started without it
    assert "the same way" in capsys.readouterr().err
    assert cli.main([*base, "--unsafe-host", "--status"]) == 0  # reading runs nothing
    assert cli.main([*base, "--stop"]) == 0
    assert "stopped: stopped by the human" in capsys.readouterr().out
    assert cli.main([*base, "--plan", EXAMPLES_PLAN]) == 0  # a stopped loop can be replaced


def test_auto_warns(tmp_path, fake_steps, capsys):
    fake_steps.evals = [ev(0)]
    assert cli.main(["loop", "--repo", str(tmp_path), "--state-dir", str(tmp_path / "s"),
                     "--plan", EXAMPLES_PLAN, "--auto"]) == 0
    assert "WITHOUT your approval" in capsys.readouterr().err


def test_cli_steps_run_the_ordinary_commands(tmp_path, monkeypatch):
    """Each step is the command a human would type, with the loop's settings."""
    calls = []

    def fake_main(argv):
        calls.append(argv)
        if argv[0] == "plan":  # the revision writes its plan with its cost
            out = argv[argv.index("--out") + 1]
            open(out, "w").write(json.dumps({"goal": "g", "cost_usd": 0.07, "tasks": [
                {"key": "a", "type": "backend", "description": "d", "file_scope": ["a"]}]}))
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    steps = cli.CliSteps(tmp_path / "repo", tmp_path / "s")
    monkeypatch.setattr(steps, "_goal_tasks", lambda goal: [])
    s = L.LoopState(plan="/p/plan.json", goal="g", budget_usd=3.0, planning_usd=0.5,
                    settings={"name": "g", "workers": 2, "target": "main", "suite_cmd": "pytest",
                              "image": "img", "runtime": "podman", "unsafe_host": False,
                              "model": "m", "reviewer_model": "r", "plan_budget": 0.8})
    assert steps.run(s) == ([], "")
    run = calls[-1]
    assert run[run.index("--budget-usd") + 1] == "2.5000"  # the loop budget less planning
    assert run[run.index("--plan") + 1] == "/p/plan.json" and "--goal" in run  # first load
    assert run[run.index("--runtime") + 1] == "podman" and "--reviewer-model" in run
    path, cost = steps.revise(s, "close the gaps")
    rev = calls[-1]
    assert rev[rev.index("--base") + 1] == "/p/plan.json"
    assert rev[rev.index("--base-goal") + 1] == "g"
    assert rev[rev.index("--goal") + 1] == "close the gaps"
    assert rev[rev.index("--budget-usd") + 1] == "0.8000" and cost == 0.07
    assert "--fresh-goal" not in rev  # a fix revision extends the goal
    steps.revise(s, "next milestone", fresh=True)
    assert "--fresh-goal" in calls[-1]
    assert path == str(tmp_path / "s" / "plans" / "g-r2.json")
    s.pending = path
    assert steps.amend(s) == "g-r2"
    assert calls[-1][:6] == ["amend", "--state-dir", str(tmp_path / "s"), "--from-goal", "g",
                             "--plan"]
    monkeypatch.setattr(cli, "main", lambda argv: 1)
    with pytest.raises(L.LoopError, match="the run failed"):
        steps.run(s)


def test_cli_steps_evaluate_includes_earlier_rounds(tmp_path, monkeypatch):
    seen = {}

    def fake_eval(args, plan, progress):
        seen["keys"] = [t["key"] for t in plan.tasks]
        seen["progress"] = progress
        from seam_merge.coordinator.evaluate import Evaluation
        return Evaluation(plan.goal, "main@x", tuple(seen["keys"]))

    monkeypatch.setattr(cli, "evaluate_on_target", fake_eval)
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"goal": "g-r2", "tasks": [
        {"key": "hud", "type": "backend", "description": "d", "file_scope": ["h"]}]}))
    s = L.LoopState(plan=str(plan), goal="g-r2", budget_usd=1, settings={
        "target": "main", "image": "img"},
        accepted=[{"key": "laps", "goal": "g", "acceptance": {"scenario": "s", "code": "c"}}])
    out = cli.CliSteps(tmp_path, tmp_path / "s").evaluate(s)
    assert seen["keys"] == ["hud", "laps@g"] and seen["progress"]["laps@g"].state == "merged"
    assert out["complete"] and (tmp_path / "s" / "evaluations" / "g-r2.json").exists()



def test_an_acceptance_test_that_cannot_run_pauses_instead_of_replanning():
    """Nothing showed code missing: re-planning would invent work (the first real loop
    did exactly that). The human fixes the test, and the loop evaluates again."""
    s = state()
    unchecked = {"complete": False, "passed": ["shout"], "target": "t", "revision_goal": "x",
                 "gaps": [{"task": "count", "kind": "unchecked", "detail": "invalid"}]}
    L.after_evaluate(s, unchecked)
    assert s.phase == L.PAUSED and "count" in s.reason and "fix them in p.json" in s.reason
    L.resume(s)
    assert s.phase == L.EVALUATE and s.history == []  # re-evaluated, not re-run
    L.after_evaluate(s, ev(0))
    assert s.phase == L.DONE


def test_resume_after_an_escalation_runs_again():
    s = state()
    L.after_run(s, [4], "")
    L.resume(s)
    assert s.phase == L.RUN



def test_work_that_merged_broken_stays_checked_until_fixed():
    """The first real loop (2026-11-29): `count` merged broken, round 2 fixed it with a
    new task whose test covered only part of `count`'s; `count`'s own test must still
    run in round 2."""
    class Remember(Steps):
        def plan_tasks(self, s):
            return [{"key": "count", "acceptance": {"scenario": "s", "code": "c"}},
                    {"key": "shout", "acceptance": {"scenario": "s", "code": "x"}}]
    broken = {"complete": False, "passed": ["shout"], "target": "t", "revision_goal": "fix",
              "gaps": [{"task": "count", "kind": "broken", "detail": "AttributeError"}]}
    s = L.drive(state(), Remember([broken]), lambda s: None, log=lambda m: None)
    assert {a["key"] for a in s.accepted} == {"count", "shout"}
    s.goal = "g-r2"
    assert {r["key"] for r in L.regression_tasks(s, {"count_none_fix"})} == {"count@g", "shout@g"}


# -- growing past a complete plan: roadmap milestones, then lead-chosen ones ----------

ROADMAP = """Animals race karts on 3D tracks.

## Track
One oval track with laps.

## Animals
Three animal racers with different speeds.
"""


class GrowSteps(Steps):
    """Scripted steps that also serve a roadmap the test can edit mid-loop."""

    def __init__(self, evals, roadmap=ROADMAP):
        super().__init__(evals)
        self.text = roadmap

    def roadmap(self, s):
        return self.text


def test_parse_roadmap_reads_vision_and_ordered_milestones():
    vision, ms = L.parse_roadmap(ROADMAP)
    assert vision == "Animals race karts on 3D tracks."
    assert ms == [("Track", "One oval track with laps."),
                  ("Animals", "Three animal racers with different speeds.")]
    with pytest.raises(L.LoopError, match="no milestone"):
        L.parse_roadmap("just prose")
    with pytest.raises(L.LoopError, match="distinct"):
        L.parse_roadmap("## A\n## A\n")


def test_without_a_roadmap_or_grow_a_complete_plan_is_done():
    s = state()
    L.after_evaluate(s, ev(0))
    assert s.phase == L.DONE


def test_roadmap_milestones_are_planned_in_order_and_each_waits_for_approval():
    steps = GrowSteps([ev(0), ev(0), ev(0)])
    s = L.drive(state(roadmap="road.md"), steps, lambda s: None, log=lambda m: None)
    assert s.phase == L.APPROVE and "milestone 'Track'" in s.reason
    goal = steps.log[-1][1]
    assert "NEXT MILESTONE (from the human's roadmap): Track" in goal
    assert "Animals race karts" in goal and "Animals\n" not in goal  # one milestone only
    L.approve(s)
    L.drive(s, steps, lambda s: None, log=lambda m: None)
    assert s.milestone == "Track" and s.milestones_done == ["Track"] and s.round == 2
    assert s.phase == L.APPROVE and "milestone 'Animals'" in s.reason
    L.approve(s)
    L.drive(s, steps, lambda s: None, log=lambda m: None)
    assert s.phase == L.DONE and "roadmap finished" in s.reason
    assert s.milestones_done == ["Track", "Animals"] and s.grown == 0
    assert steps.fresh == [True, True]  # a milestone's goal does not chain the last one


def test_milestones_added_while_the_loop_runs_are_picked_up_and_reopen_a_done_loop():
    steps = GrowSteps([ev(0), ev(0)], roadmap="## Track\nlaps\n")
    s = L.drive(state(roadmap="road.md", auto=True), steps, lambda s: None, log=lambda m: None)
    assert s.phase == L.DONE and s.milestones_done == ["Track"]
    steps.text += "\n## Boost\nA speed pad.\n"  # the human adds a feature afterwards
    steps.evals = [ev(0)]
    assert L.reopen(s)
    L.drive(s, steps, lambda s: None, log=lambda m: None)
    assert s.phase == L.DONE and s.milestones_done == ["Track", "Boost"]
    assert not L.reopen(state())  # nothing to grow into: stays as it was


def test_the_lead_chooses_milestones_only_up_to_the_grow_cap():
    steps = GrowSteps([ev(0), ev(0), ev(0)])
    s = L.drive(state(grow=2, auto=True, vision="a kart game"), steps, lambda s: None,
                log=lambda m: None)
    revises = [g for k, g in steps.log if k == "revise"]
    assert len(revises) == 2 and all("choose it" in g and "a kart game" in g for g in revises)
    assert s.phase == L.DONE and s.grown == 2 and "its cap" in s.reason
    assert s.milestones_done == ["lead-1", "lead-2"]
    assert not L.reopen(s)  # the cap is reached: nothing left to grow


def test_roadmap_first_then_the_lead_and_approval_names_who_chose():
    steps = GrowSteps([ev(0), ev(0)], roadmap="Vision here.\n## Track\nlaps\n")
    s = L.drive(state(roadmap="r.md", grow=1), steps, lambda s: None, log=lambda m: None)
    assert s.pending_milestone == "Track" and "lead chose" not in s.reason
    L.approve(s)
    L.drive(s, steps, lambda s: None, log=lambda m: None)
    assert s.pending_milestone == "lead-1" and "(the lead chose it)" in s.reason
    assert "Vision here." in steps.log[-1][1]  # the roadmap's preamble is the vision


def test_a_milestone_gets_its_own_round_cap_and_progress_check():
    """Fix revisions are counted per milestone: earlier milestones' rounds and gaps
    do not stop a new one."""
    s = state(roadmap="r.md", max_rounds=1)
    L.after_evaluate(s, ev(3))  # starting plan, round 1: 3 gaps
    s.round, s.milestone, s.milestone_round = 4, "Track", 4
    L.after_evaluate(s, ev(5))  # a new milestone with more gaps is not "no progress"
    assert s.phase == L.REVISE
    s.round = 5
    L.after_evaluate(s, ev(2))
    assert s.phase == L.STOPPED and "round cap: 1 revision(s) in milestone 'Track'" in s.reason


def test_growth_stops_when_the_budget_is_spent():
    s = state(roadmap="r.md", planning_usd=5.0, phase=L.GROW)
    assert L.next_milestone(s, ROADMAP) is None
    assert s.phase == L.STOPPED and "budget" in s.reason


def test_proposals_ride_along_unverified_into_the_next_milestone():
    complete = {**ev(0), "revision_goal": "Workers also proposed this separate work "
                "(their own words, unverified; ...):\n- t1: add drifting"}
    steps = GrowSteps([complete])
    L.drive(state(roadmap="r.md"), steps, lambda s: None, log=lambda m: None)
    assert "add drifting" in steps.log[-1][1] and "unverified" in steps.log[-1][1]


def test_seam_loop_roadmap_and_grow_flags(tmp_path, fake_steps, capsys):
    road = tmp_path / "road.md"
    road.write_text(ROADMAP)
    base = ["loop", "--repo", str(tmp_path), "--state-dir", str(tmp_path / "s")]
    fake_steps.roadmap = lambda self, s: road.read_text()
    fake_steps.evals = [ev(0)] * 4  # the plan, two milestones, one lead milestone
    assert cli.main([*base, "--plan", EXAMPLES_PLAN, "--roadmap", str(road), "--grow", "1",
                     "--auto"]) == 0
    err = capsys.readouterr().err
    assert "WITHOUT your approval" in err and "CHOOSE new features" in err
    saved = json.loads((tmp_path / "s" / "loop.json").read_text())
    assert saved["roadmap"] == str(road) and saved["grow"] == 1 and saved["vision"]
    bad = tmp_path / "bad.md"
    bad.write_text("no headings")
    assert cli.main([*base, "--roadmap", str(bad)]) == 1
    assert "no milestone" in capsys.readouterr().err
    assert cli.main([*base, "--auto"]) == 1  # auto is fixed at start
    assert cli.main([*base, "--status"]) == 0
    assert "milestone" in capsys.readouterr().out


def test_a_roadmap_given_while_escalations_are_open_is_kept(tmp_path, fake_steps,
                                                            monkeypatch, capsys):
    from seam_merge.engine.states import State

    class Open:
        id, state = 9, State.NEEDS_HUMAN

    road = tmp_path / "road.md"
    road.write_text(ROADMAP)
    base = ["loop", "--repo", str(tmp_path), "--state-dir", str(tmp_path / "s")]
    fake_steps.evals = []
    monkeypatch.setattr(fake_steps, "run", lambda self, s: ([9], ""))
    assert cli.main([*base, "--plan", EXAMPLES_PLAN]) == 0
    assert "paused" in capsys.readouterr().out
    monkeypatch.setattr(fake_steps, "_goal_tasks", lambda self, goal: [Open()])
    assert cli.main([*base, "--roadmap", str(road)]) == 0
    saved = json.loads((tmp_path / "s" / "loop.json").read_text())
    assert saved["phase"] == "paused" and saved["roadmap"] == str(road)


def test_a_goal_with_nothing_left_to_run_goes_to_evaluation(tmp_path, monkeypatch):
    """A human cancelled the last unfinished tasks of a paused loop (the racing run,
    2026-12-03): continuing must not call `seam run`, which refuses with "no
    unfinished tasks", but evaluate, so the revision re-plans the cancelled work."""
    from seam_merge.engine.states import State

    class T:
        def __init__(self, state):
            self.id, self.state = 1, state

    calls = []
    monkeypatch.setattr(cli, "main", lambda argv: calls.append(argv) or 0)
    steps = cli.CliSteps(tmp_path / "repo", tmp_path / "s")
    s = L.LoopState(plan="/p/plan.json", goal="g", budget_usd=3.0, settings={
        "name": "g", "workers": 2, "target": "main", "suite_cmd": "pytest", "image": "img"})
    monkeypatch.setattr(steps, "_goal_tasks",
                        lambda goal: [T(State.MERGED), T(State.CANCELLED)])
    assert steps.run(s) == ([], "") and calls == []
    L.after_run(s, [], "")
    assert s.phase == L.EVALUATE
    # an unfinished task still runs
    monkeypatch.setattr(steps, "_goal_tasks", lambda goal: [T(State.OPEN)])
    steps.run(s)
    assert calls and calls[-1][0] == "run"


# -- a test that may itself be wrong --------------------------------------------------

def broken(*names):
    return {"complete": False, "passed": [], "target": "t", "revision_goal": "fix",
            "gaps": [{"task": n, "kind": "broken", "detail": "TimeoutError"} for n in names]}


def test_a_test_that_never_passed_after_a_fix_pauses_instead_of_stopping():
    """The racing loop (2026-12-03): round 9's acceptance test registered a 2-letter
    name, which the code rightly refuses, so it timed out in every round; the fix
    task's own test passed, yet the loop stopped "no progress". The test may be what
    is wrong, so the loop pauses for a human to say."""
    s = state()
    s.history.append({"round": 1, "goal": "g9", "passed": ["engine"], "complete": False,
                      "blocking": 1})
    L.after_evaluate(s, broken("server@g9"))
    assert s.phase == L.PAUSED and "['server@g9'] never passed" in s.reason
    assert "--drop-test" in s.reason and s.history[-1]["resume"] == L.EVALUATE
    L.resume(s)
    assert s.phase == L.EVALUATE  # re-checks, it does not re-plan


def test_a_test_that_passed_before_is_a_regression_and_still_stops():
    s = state()
    s.history.append({"round": 1, "goal": "g9", "passed": ["server"], "complete": False,
                      "blocking": 1})
    L.after_evaluate(s, broken("server@g9"))
    assert s.phase == L.STOPPED and s.reason.startswith("no progress")


def test_not_done_work_beside_a_suspect_test_still_stops():
    s = state()
    s.history.append({"round": 1, "goal": "g", "passed": [], "complete": False, "blocking": 2})
    ev = broken("server@g9")
    ev["gaps"].append({"task": "hud", "kind": "not done", "detail": "state: cancelled"})
    L.after_evaluate(s, ev)
    assert s.phase == L.STOPPED


def test_a_human_drops_an_earlier_rounds_test_and_the_loop_evaluates_again():
    s = state(phase=L.STOPPED, accepted=[
        {"key": "server", "goal": "g9", "acceptance": {"scenario": "s", "code": "c"}},
        {"key": "engine", "goal": "g9", "acceptance": {"scenario": "s", "code": "e"}}])
    L.drop_test(s, "server@g9", "registers a 2-letter name")
    assert [a["key"] for a in s.accepted] == ["engine"]
    assert s.dropped == [{"test": "server@g9", "why": "registers a 2-letter name", "round": 1}]
    assert s.phase == L.EVALUATE
    s.phase = L.PAUSED
    with pytest.raises(L.LoopError, match=r"engine@g9"):
        L.drop_test(s, "nope@g9")
    with pytest.raises(L.LoopError, match="fixed in p.json"):
        L.drop_test(s, "hud")  # the current plan's test: fix the plan instead
    with pytest.raises(L.LoopError, match="paused or stopped"):
        L.drop_test(state(phase=L.RUN), "engine@g9")


def test_seam_loop_drop_test_reopens_a_stopped_loop(tmp_path, fake_steps, capsys):
    base = ["loop", "--repo", str(tmp_path), "--state-dir", str(tmp_path / "s")]
    s = L.LoopState(plan=EXAMPLES_PLAN, goal="g", budget_usd=3, phase=L.STOPPED,
                    reason="no progress", settings={"name": "g"},
                    accepted=[{"key": "server", "goal": "g9",
                               "acceptance": {"scenario": "s", "code": "c"}}])
    (tmp_path / "s").mkdir()
    s.save(tmp_path / "s" / "loop.json")
    fake_steps.evals = [ev(0)]
    assert cli.main([*base, "--drop-test", "server@g9", "--why", "bad test"]) == 0
    out = capsys.readouterr().out
    assert "dropped acceptance test server@g9" in out and "done: complete" in out
    assert "dropped test server@g9 (round 1): bad test" in out


def test_a_new_loop_never_reuses_an_earlier_loops_goal_or_plan_names(tmp_path):
    """The racing state dir (2026-12-04): a second loop on a plan with the same goal
    named its revision `racing-game-polish-r2`, which the first loop had already
    loaded (GoalAlreadyLoaded), after overwriting that loop's plan file."""
    plans = tmp_path / "plans"
    plans.mkdir()
    assert cli._fresh_loop_name(tmp_path, "race", set()) == "race"
    (plans / "race-r2.json").write_text("{}")
    assert cli._fresh_loop_name(tmp_path, "race", set()) == "race-2"
    assert cli._fresh_loop_name(tmp_path, "race", {"race-2-r3"}) == "race-3"
    assert cli._fresh_loop_name(tmp_path, "racer", {"race-r2"}) == "racer"  # prefix only


def test_amend_skips_a_goal_id_another_loop_took(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "main", lambda argv: calls.append(argv) or 0)
    steps = cli.CliSteps(tmp_path, tmp_path / "s")
    monkeypatch.setattr(steps, "taken_goals", lambda: {"race-r2", "race-r2-b"})
    s = L.LoopState(plan="p.json", goal="race", budget_usd=1, pending="r2.json",
                    settings={"name": "race"})
    assert steps.amend(s) == "race-r2-c"
    assert calls[-1][calls[-1].index("--goal") + 1] == "race-r2-c"


def test_revise_never_overwrites_another_loops_plan_and_amend_follows_it(tmp_path, monkeypatch):
    calls = []

    def fake_main(argv):
        calls.append(argv)
        if argv[0] == "plan":
            open(argv[argv.index("--out") + 1], "w").write(json.dumps({"goal": "g", "tasks": []}))
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    steps = cli.CliSteps(tmp_path, tmp_path / "s")
    monkeypatch.setattr(steps, "taken_goals", lambda: {"race-r2"})
    other = tmp_path / "s" / "plans" / "race-r2.json"
    other.parent.mkdir(parents=True)
    other.write_text("the other loop's plan")
    s = L.LoopState(plan="p.json", goal="race", budget_usd=1, settings={
        "name": "race", "plan_budget": 0.5, "target": "main", "suite_cmd": "pytest",
        "image": "img"})
    path, _ = steps.revise(s, "next")
    assert path.endswith("race-r2-b.json") and other.read_text() == "the other loop's plan"
    s.pending = path
    assert steps.amend(s) == "race-r2-b"


# -- saying what failed, and telling the human ----------------------------------------

def test_a_no_progress_stop_names_the_gaps_and_how_to_drop_an_obsolete_test():
    """The racing loop (2026-12-04) stopped "no progress: 1 blocking gap(s)" and its
    notice named nothing: the gap was a round-1 test a planned change made obsolete."""
    s = state()
    s.history.append({"round": 1, "goal": "g1", "passed": ["howto"], "complete": False,
                      "blocking": 1})  # it passed once: not a suspect test, an obsolete one
    L.after_evaluate(s, {"complete": False, "passed": [], "gaps": [
        {"task": "howto@g1", "kind": "broken",
         "detail": "acceptance fails on the merged tree: has #howto"
                   " -- assert 'id=\"howto\"' in page"}]})
    assert s.phase == L.STOPPED
    assert "howto@g1 (broken): assert 'id=\"howto\"' in page" in s.reason
    assert "If a change to ['howto@g1'] was on purpose" in s.reason and "--drop-test" in s.reason
    assert s.history[-1]["gaps"] == ["howto@g1 (broken): assert 'id=\"howto\"' in page"]


def test_a_stop_on_the_current_plans_own_work_does_not_offer_a_drop():
    s = state()
    s.history.append({"round": 1, "goal": "g", "passed": [], "complete": False, "blocking": 1})
    L.after_evaluate(s, ev(1))
    assert s.phase == L.STOPPED and "t0 (not done): x" in s.reason
    assert "--drop-test" not in s.reason


def test_status_lists_the_last_evaluations_blocking_gaps(tmp_path, fake_steps, capsys):
    base = ["loop", "--repo", str(tmp_path), "--state-dir", str(tmp_path / "s")]
    fake_steps.evals = [ev(2)]
    assert cli.main([*base, "--plan", EXAMPLES_PLAN]) == 0
    assert cli.main([*base, "--status"]) == 0
    out = capsys.readouterr().out
    assert "blocking gaps (last evaluation):\n    t0 (not done): x\n    t1 (not done): x" in out


def test_the_notify_command_hears_when_the_loop_waits_ends_or_fails(tmp_path, fake_steps,
                                                                     monkeypatch, capsys):
    heard = tmp_path / "heard"
    script = tmp_path / "note.sh"
    script.write_text(f'#!/bin/sh\necho "$SEAM_LOOP_PHASE|$1" >> {heard}\n')
    script.chmod(0o755)
    base = ["loop", "--repo", str(tmp_path), "--state-dir", str(tmp_path / "s")]
    fake_steps.evals = [ev(2)]
    assert cli.main([*base, "--plan", EXAMPLES_PLAN, "--notify", str(script)]) == 0
    assert heard.read_text().startswith("approve|SEAM loop approve: review the revised plan")
    assert cli.main([*base, "--status", "--notify", str(script)]) == 0  # nothing new: quiet
    assert len(heard.read_text().splitlines()) == 1
    monkeypatch.setenv("SEAM_LOOP_NOTIFY", str(script))  # the env var works the same
    fake_steps.evals = [ev(0)]
    assert cli.main([*base, "--approve"]) == 0
    assert heard.read_text().splitlines()[-1].startswith("done|SEAM loop done: complete")
    monkeypatch.setenv("SEAM_LOOP_NOTIFY", str(tmp_path / "missing"))
    assert cli.main([*base, "--plan", EXAMPLES_PLAN]) == 0  # a broken notifier only warns
    assert "the notify command failed" in capsys.readouterr().err


def test_a_failed_step_is_announced_too(tmp_path, fake_steps, monkeypatch):
    heard = tmp_path / "heard"
    script = tmp_path / "note.sh"
    script.write_text(f'#!/bin/sh\necho "$SEAM_LOOP_PHASE|$1" >> {heard}\n')
    script.chmod(0o755)

    def boom(self, state):
        raise L.LoopError("amending the goal failed")

    monkeypatch.setattr(fake_steps, "evaluate", boom)
    assert cli.main(["loop", "--repo", str(tmp_path), "--state-dir", str(tmp_path / "s"),
                     "--plan", EXAMPLES_PLAN, "--notify", str(script)]) == 1
    assert heard.read_text() == "failed|SEAM loop failed: amending the goal failed\n"


# -- research milestones (doc §16) ----------------------------------------------------

ROAD = "A racer.\n\n## research 3D engines\nWhich library?\n\n## track\nA 3D track.\n"


def test_a_research_milestone_runs_the_researcher_then_plans_the_next_with_its_report():
    s = state(phase=L.GROW, roadmap="road.md")
    calls = []

    class S(Steps):
        def roadmap(self, st):
            return ROAD

        def research(self, st, title, body):
            calls.append(("research", title, body))
            return "r.md", 0.25

        def revise(self, st, goal, fresh=False):
            calls.append(("revise", goal))
            return "next.json", 0.5

    L.drive(s, S([]), save=lambda st: None, log=lambda m: None)
    assert calls[0] == ("research", "research 3D engines", "Which library?")
    assert calls[1][0] == "revise"
    assert "NEXT MILESTONE (from the human's roadmap): track" in calls[1][1]
    assert s.research == [{"title": "research 3D engines", "path": "r.md"}]
    assert s.milestones_done == ["research 3D engines"] and s.planning_usd == 0.75
    assert s.phase == L.APPROVE  # the track plan waits for the human, as any milestone


def test_offline_plans_a_research_milestone_as_ordinary_work():
    s = state(phase=L.GROW, roadmap="road.md", web=False)
    assert L.next_research(s, ROAD) is None
    assert "research 3D engines" in L.next_milestone(s, ROAD)
    on = state(phase=L.GROW, roadmap="road.md")
    on.milestones_done = ["research 3D engines"]
    assert L.next_research(on, ROAD) is None  # the next one is not research


def test_the_loop_passes_research_reports_to_every_later_plan(tmp_path, monkeypatch):
    calls = []

    def fake_main(argv):
        calls.append(argv)
        if argv[0] == "plan":
            open(argv[argv.index("--out") + 1], "w").write(json.dumps({"goal": "g", "tasks": []}))
        if argv[0] == "research":
            open(argv[argv.index("--out") + 1], "w").write(
                "# r\n<!-- seam-research cost_usd=0.3100 -->\n")
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    steps = cli.CliSteps(tmp_path, tmp_path / "s")
    monkeypatch.setattr(steps, "taken_goals", lambda: set())
    s = L.LoopState(plan="p.json", goal="race", budget_usd=5, vision="an animal racer",
                    settings={"name": "race", "plan_budget": 0.5, "target": "main",
                              "suite_cmd": "pytest", "image": "img"})
    path, cost = steps.research(s, "research engines", "which one?")
    assert cost == 0.31 and path.endswith("race-research-engines.md")
    r = calls[-1]
    assert r[r.index("--question") + 1] == "research engines\nwhich one?"
    assert r[r.index("--context") + 1] == "an animal racer"
    s.research.append({"title": "research engines", "path": path})
    steps.revise(s, "next")
    assert calls[-1][calls[-1].index("--research") + 1] == path
    assert "--offline" not in calls[-1]
    s.web = False
    steps.revise(s, "next")
    assert "--offline" in calls[-1]


def test_worker_network_is_set_at_loop_start(tmp_path, fake_steps, capsys):
    base = ["loop", "--repo", str(tmp_path), "--state-dir", str(tmp_path / "s")]
    fake_steps.evals = [ev(2)]
    assert cli.main([*base, "--plan", EXAMPLES_PLAN]) == 0  # started without it
    assert cli.main([*base, "--worker-network"]) == 1
    assert "set when a loop starts" in capsys.readouterr().err


def test_a_loop_with_worker_network_passes_it_to_every_run(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "main", lambda argv: calls.append(argv) or 0)
    steps = cli.CliSteps(tmp_path, tmp_path / "s")
    monkeypatch.setattr(steps, "_goal_tasks", lambda goal: [])
    s = L.LoopState(plan=EXAMPLES_PLAN, goal="g", budget_usd=5, settings={
        "name": "g", "workers": 1, "target": "main", "suite_cmd": "pytest", "image": "img",
        "worker_network": True})
    steps.run(s)
    assert "--worker-network" in calls[-1]
    s.settings["worker_network"] = False
    steps.run(s)
    assert "--worker-network" not in calls[-1]


def test_a_loop_on_a_revision_plan_uses_the_goal_it_was_loaded_as(capsys):
    """racing (2026-12-04): plans/racing-game-polish-r8-b.json says goal
    "racing-game-polish" inside, but was loaded as racing-game-polish-r8-b; a loop
    started on it without --goal re-planned merged work."""
    # The first plan's goal is loaded too, but holds other tasks (the real case).
    taken = {"racing-game-polish", "racing-game-polish-r8-b", "racing-game-polish-r2"}
    assert cli._loaded_goal_of("p/racing-game-polish-r8-b.json", "racing-game-polish",
                               taken, False) == "racing-game-polish-r8-b"
    assert "loaded as goal 'racing-game-polish-r8-b'" in capsys.readouterr().out
    assert cli._loaded_goal_of("p/x-r2.json", "x", {"x", "x-r2"}, True) is None  # its own
    assert cli._loaded_goal_of("p/plan.json", "x", set(), False) is None  # a new plan
    assert cli._loaded_goal_of("p/x.json", "x", {"x"}, False) is None


def test_the_loop_passes_its_merge_style_to_every_run_and_it_can_change(tmp_path,
                                                                        monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "main", lambda argv: calls.append(argv) or 0)
    steps = cli.CliSteps(tmp_path, tmp_path / "s")
    monkeypatch.setattr(steps, "_goal_tasks", lambda goal: [])
    s = L.LoopState(plan=EXAMPLES_PLAN, goal="g", budget_usd=5, settings={
        "name": "g", "workers": 1, "target": "main", "suite_cmd": "pytest", "image": "img"})
    steps.run(s)  # a loop started before the option existed merges as before
    assert calls[-1][calls[-1].index("--merge-style") + 1] == "merge"
    args = cli.parser().parse_args(["loop", "--repo", str(tmp_path), "--merge-style", "rebase"])
    cli._loop_growth(s, args)
    steps.run(s)
    assert calls[-1][calls[-1].index("--merge-style") + 1] == "rebase"
    cli._loop_growth(s, cli.parser().parse_args(["loop", "--repo", str(tmp_path)]))
    assert s.settings["merge_style"] == "rebase"  # continuing without it keeps it
