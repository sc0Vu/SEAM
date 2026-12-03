"""The evaluator (seam_merge/coordinator/evaluate.py, doc §15.2): a plan judged on
the merged tree by its acceptance tests, with every gap and its evidence. Real pytest
on a throwaway tree, as in test_claims.py: the tests here are this suite's own code."""

import json
import os
import shutil
import sys
from pathlib import Path

from seam_merge import cli
from seam_merge.coordinator.evaluate import TaskProgress, evaluate, revision_goal
from seam_merge.coordinator.lead import plan_from_dict
from tests.gitfixture import make_repo
from tests.test_claims import LocalPytest

LAPS = "class LapCounter:\n    def __init__(self):\n        self.laps = 0\n" \
       "    def cross_line(self):\n        self.laps += 1\n"
LAPS_TEST = ("from laps import LapCounter\n\ndef test_lap():\n"
             "    c = LapCounter()\n    c.cross_line()\n    assert c.laps == 1\n")
TIMER_TEST = "from timer import best\n\ndef test_best():\n    assert best([3, 1, 2]) == 1\n"


def task(key, code=None, scenario="it works"):
    t = {"key": key, "type": "backend", "description": "d", "file_scope": [f"{key}.py"]}
    if code:
        t["acceptance"] = {"scenario": scenario, "code": code}
    return t


PLAN = plan_from_dict({"goal": "racer", "tasks": [
    task("laps", LAPS_TEST, "one crossing counts one lap"),
    task("timer", TIMER_TEST, "best() is the fastest lap"),
    task("menu", TIMER_TEST), task("hud"), task("sound", TIMER_TEST)]})


def test_gaps_name_what_is_missing_with_evidence(tmp_path):
    (tmp_path / "laps.py").write_text(LAPS)  # laps really works; timer was merged broken
    (tmp_path / "timer.py").write_text("def best(xs):\n    return max(xs)\n")
    progress = {"laps": TaskProgress("merged"),
                "timer": TaskProgress("merged", ("cache best laps on disk",)),
                "menu": TaskProgress("needs_human"),
                "hud": TaskProgress("merged")}  # sound: never loaded
    ev = evaluate(PLAN, progress, tmp_path, LocalPytest(), target="main@abc")
    assert ev.passed == ("laps",)
    kinds = {(g.task, g.kind) for g in ev.gaps}
    assert kinds == {("menu", "not done"), ("hud", "untested"), ("sound", "not done"),
                     ("timer", "broken"), ("timer", "proposal")}
    broken = next(g for g in ev.gaps if g.kind == "broken")
    assert "best() is the fastest lap" in broken.detail and "assert" in broken.detail
    assert not ev.complete
    goal = revision_goal(ev)
    assert "- timer (broken)" in goal and "- menu (not done): state: needs_human" in goal
    assert "unverified" in goal and "cache best laps on disk" in goal
    assert "laps" not in goal.split("Workers")[0].replace("laps (", "")  # passing work stays out
    data = ev.to_dict()
    assert data["complete"] is False and data["revision_goal"] == goal


def test_complete_when_everything_merged_passes(tmp_path):
    (tmp_path / "laps.py").write_text(LAPS)
    plan = plan_from_dict({"goal": "g", "tasks": [task("laps", LAPS_TEST), task("hud")]})
    ev = evaluate(plan, {"laps": TaskProgress("merged"), "hud": TaskProgress("merged")},
                  tmp_path, LocalPytest())
    assert ev.complete and ev.passed == ("laps",)  # untested `hud` does not block
    assert [g.kind for g in ev.gaps] == ["untested"] and revision_goal(ev) == ""


def test_an_acceptance_test_that_cannot_run_blocks_completion(tmp_path):
    from seam_merge.coordinator.lead import Plan
    plan = Plan("g", [task("laps", "def (")])  # plan_from_dict refuses it; a sandbox
    # that cannot run pytest gives the same "unchecked" outcome
    ev = evaluate(plan, {"laps": TaskProgress("merged")}, tmp_path, LocalPytest())
    assert [(g.kind, g.detail.split(":")[0]) for g in ev.gaps] == [
        ("unchecked", "acceptance invalid")]
    assert not ev.complete


def test_seam_evaluate_end_to_end(tmp_path, monkeypatch, capsys):
    """A real repo, a real state dir, host mode: one task merged and passing, one
    escalated. The tree is exported from `main`, not taken from the working copy."""
    plan = {"goal": "v1 case 1: two disjoint features (expect: both merge, zero human touch)",
            "tasks": [{**t, "acceptance": {"scenario": s, "code": c}} for t, s, c in zip(
                json.loads((Path("examples/greeter/case1.json")).read_text())["tasks"],
                ["shout upper-cases the greeting", "count_words counts words"],
                ["from shout import shout\n\ndef test_s():\n    assert shout('a').isupper()\n",
                 "from wordcount import count_words\n\ndef test_c():\n"
                 "    assert count_words('a b') == 2\n"], strict=True)]}
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan))
    repo = make_repo(tmp_path, {
        "lib.py": "def greet(name):\n    return f'Hello, {name}!'\n",
        "shout.py": "from lib import greet\n\ndef shout(n):\n    return greet(n).upper()\n"})
    state = tmp_path / "s"
    assert cli.main(["add-goal", "--state-dir", str(state), "--plan", str(plan_path)]) == 0
    from seam_merge.store import TaskStore
    # The states a run would leave (its transitions are tested elsewhere): shout
    # merged, count escalated.
    store = TaskStore(state / "seam.sqlite")
    store._db.execute("UPDATE tasks SET state='merged' WHERE plan_key='shout'")
    store._db.execute("UPDATE tasks SET state='needs_human' WHERE plan_key='count'")
    store._db.commit()
    store.close()
    which = shutil.which
    monkeypatch.setattr(cli.shutil, "which",
                        lambda name, **kw: "/bin/claude" if name == "claude" else which(name, **kw))
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    out = tmp_path / "eval.json"
    assert cli.main(["evaluate", "--unsafe-host", "--repo", str(repo), "--plan", str(plan_path),
                     "--state-dir", str(state), "--out", str(out)]) == 0
    text = capsys.readouterr().out
    assert "acceptance passes: shout" in text and "NOT DONE count: state: needs_human" in text
    assert "NOT COMPLETE: 1 gap(s)" in text
    assert json.loads(out.read_text())["complete"] is False


def test_a_cancelled_task_tells_the_revision_why(tmp_path):
    """The racing loop (2026-12-03): task 32's spec reused an id the page already had;
    the merge-time suite caught it and a human cancelled it. A gap saying only "state:
    cancelled" lets an unattended revision plan the same mistake again, so the
    human's ruling notes and the escalation note go into the gap."""
    from seam_merge.coordinator import escalation
    from seam_merge.engine.states import Event, State
    from seam_merge.engine.task import TaskSpec
    from seam_merge.store import TaskStore

    store = TaskStore(tmp_path / "seam.sqlite")
    t = store.create(TaskSpec(goal_id="racer", type="backend", description="d",
                              file_scope=("menu.py",), plan_key="menu"))
    store.create(TaskSpec(goal_id="racer", type="backend", description="d",
                                 file_scope=("hud.py",), plan_key="hud"))
    store.claim("w1", "backend")
    for e in (Event.START, Event.SUBMIT, Event.PICKUP, Event.APPROVE, Event.ENQUEUE,
              Event.TAKE):
        store.transition(t.id, e)
    store.transition(t.id, Event.MERGE_CONFLICT,
                     review_notes="full suite failed on the merged tree\n--- tail ---")
    assert store.get(t.id).state is State.NEEDS_HUMAN
    escalation.cancel(store, t.id, "spec reuses id=track; use id=track-select")
    store.close()
    progress = cli.plan_progress(tmp_path, "racer")
    assert progress["menu"].state == "cancelled"
    assert progress["menu"].why == ("human: spec reuses id=track; use id=track-select / "
                                    "escalated: full suite failed on the merged tree")
    assert progress["hud"].why == ""  # not escalated or cancelled: nothing to explain
    ev = evaluate(plan_from_dict({"goal": "racer", "tasks": [task("menu")]}), progress,
                  tmp_path, LocalPytest())
    assert "use id=track-select" in revision_goal(ev)
