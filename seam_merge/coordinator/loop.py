"""The build loop (doc §15.2): plan -> run -> evaluate -> revise -> approve -> repeat.

This module decides; it runs nothing. `LoopState` is the loop's whole memory (saved
as `<state-dir>/loop.json` between invocations), and `advance` says what to do next
from what just happened. The CLI (`seam loop`) performs each step with the ordinary
commands (`run`, `evaluate`, `plan --base`, `amend`), so every check, lock and
budget rule of those commands applies inside the loop too.

What keeps it safe and bounded (invariants 9 and 11, the budget cap):
- an escalated task PAUSES the loop for a human ruling; the loop never resolves one;
- by default every revised plan waits for the human's approval (`approve`); with
  `auto` it does not, which is opt-in and labelled unmeasured (CLAUDE.md milestone);
- it stops when the plan is complete, when the budget (runs + planning) is spent,
  after `max_rounds` revisions, or when a revision made no progress (the number of
  blocking gaps did not go down): then the human decides, rather than the loop
  spinning on the same failure.

Every merged task's acceptance test is kept (`accepted`), passing or not, and run
again in every later evaluation: a later round that breaks earlier work shows as
`broken`, and work that merged broken stays a gap until a later round fixes it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

from seam_merge.engine.errors import SeamError

# Phases: what the next `seam loop` invocation does.
RUN, EVALUATE, REVISE, APPROVE, AMEND = "run", "evaluate", "revise", "approve", "amend"
PAUSED, DONE, STOPPED = "paused", "done", "stopped"
WAITING = (APPROVE, PAUSED)  # needs the human before it can go on
FINAL = (DONE, STOPPED)


class LoopError(SeamError):
    """The loop cannot do what was asked (no loop, wrong phase, bad state file)."""


@dataclass
class LoopState:
    """Everything the loop knows. `plan` and `goal` are the current round's plan file
    and goal id; `pending` a revised plan waiting to be approved or amended in."""

    plan: str
    goal: str
    budget_usd: float
    settings: dict = field(default_factory=dict)  # run/plan options, fixed at start
    max_rounds: int = 5
    auto: bool = False
    round: int = 1
    phase: str = RUN
    planning_usd: float = 0.0
    pending: str | None = None
    reason: str = ""
    accepted: list[dict] = field(default_factory=list)  # {key, goal, acceptance}
    history: list[dict] = field(default_factory=list)  # one entry per evaluation

    def save(self, path: Path) -> None:
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2) + "\n")
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path) -> LoopState:
        try:
            return cls(**json.loads(path.read_text()))
        except FileNotFoundError:
            raise LoopError(f"no loop in this state dir ({path} is missing): start one "
                            "with `seam loop --plan ...`") from None
        except (ValueError, TypeError) as e:
            raise LoopError(f"{path} is not a valid loop state: {e}") from None

    def run_budget(self) -> float:
        """What the runs may spend: the loop budget less what planning has spent."""
        return max(self.budget_usd - self.planning_usd, 0.0)


def after_run(state: LoopState, escalated: list[int], stopped: str = "") -> None:
    """A run returned. Escalations pause the loop (a human rules on them; the loop
    never does); a run that stopped on a limit (budget, rate limits) stops it."""
    if escalated:
        state.phase, state.reason = PAUSED, (
            f"task(s) {escalated} escalated (needs_human): rule on them with resolve, "
            "rework or cancel, then continue the loop")
    elif stopped:
        state.phase, state.reason = STOPPED, f"the run stopped: {stopped}"
    else:
        state.phase, state.reason = EVALUATE, ""


def after_evaluate(state: LoopState, evaluation: dict) -> None:
    """Record the evaluation and decide: done, stop, or revise the plan."""
    blocking = [g for g in evaluation["gaps"] if g["kind"] in ("broken", "not done",
                                                                "unchecked")]
    state.history.append({"round": state.round, "goal": state.goal, "plan": state.plan,
                          "target": evaluation.get("target", ""),
                          "passed": evaluation.get("passed", []),
                          "blocking": len(blocking), "complete": evaluation["complete"],
                          "revision_goal": evaluation.get("revision_goal", "")})
    if evaluation["complete"]:
        state.phase, state.reason = DONE, "complete: every task merged and its " \
                                          "acceptance test passes on the merged tree"
        return
    unchecked = [g["task"] for g in evaluation["gaps"] if g["kind"] == "unchecked"]
    if unchecked:
        # Nothing is known about these tasks: the test (a plan defect) or the sandbox
        # failed, not the code. Re-planning would ask for code nobody showed missing.
        state.phase, state.reason = PAUSED, (
            f"acceptance test(s) of {unchecked} could not run: fix them in {state.plan} "
            "(or fix the sandbox), then continue the loop to evaluate again")
        state.history[-1]["resume"] = EVALUATE
        return
    previous = [h for h in state.history[:-1] if not h["complete"]]
    if previous and len(blocking) >= previous[-1]["blocking"]:
        state.phase, state.reason = STOPPED, (
            f"no progress: {len(blocking)} blocking gap(s), {previous[-1]['blocking']} "
            "before the last revision. Look at the evaluation, fix the plan or the "
            "code, then start a new loop")
    elif state.round > state.max_rounds:
        state.phase, state.reason = STOPPED, f"round cap: {state.max_rounds} revision(s)"
    elif state.run_budget() <= 0:
        state.phase, state.reason = STOPPED, "budget spent"
    else:
        state.phase, state.reason = REVISE, ""


def after_revise(state: LoopState, new_plan: str, cost_usd: float) -> None:
    """A revised plan was drafted: it waits for the human, or with `auto` goes in."""
    state.planning_usd += cost_usd
    state.pending = new_plan
    if state.run_budget() <= 0:
        state.phase, state.reason = STOPPED, "budget spent by planning"
    elif state.auto:
        state.phase, state.reason = AMEND, ""
    else:
        state.phase, state.reason = APPROVE, (
            f"review the revised plan {new_plan} (edit it if you like), then approve it")


def approve(state: LoopState) -> None:
    if state.phase != APPROVE or not state.pending:
        raise LoopError(f"nothing to approve: the loop is {state.phase!r}")
    state.phase, state.reason = AMEND, ""


def after_amend(state: LoopState, new_goal: str) -> None:
    """The revised plan replaced the goal: the next round runs it."""
    state.plan, state.goal, state.pending = state.pending, new_goal, None
    state.round += 1
    state.phase, state.reason = RUN, ""


def resume(state: LoopState) -> None:
    """Continue a paused loop: after rulings on escalations, run again; after the
    human fixed an acceptance test that could not run, evaluate again."""
    if state.phase != PAUSED:
        raise LoopError(f"the loop is not paused: it is {state.phase!r}")
    again = state.history[-1].get("resume") if state.history else None
    if again:
        state.history.pop()  # that evaluation is superseded by the next one
    state.phase, state.reason = again or RUN, ""


def stop(state: LoopState, why: str = "stopped by the human") -> None:
    state.phase, state.reason = STOPPED, why


def remember_merged(state: LoopState, plan_tasks: list[dict], merged: list[str]) -> None:
    """Keep the acceptance tests of tasks that merged (passing or broken), to check
    again in every later round."""
    known = {(a["goal"], a["key"]) for a in state.accepted}
    for t in plan_tasks:
        if t["key"] in merged and t.get("acceptance") and (state.goal, t["key"]) not in known:
            state.accepted.append({"key": t["key"], "goal": state.goal,
                                   "acceptance": t["acceptance"]})


def regression_tasks(state: LoopState, current_keys: set[str]) -> list[dict]:
    """Earlier rounds' merged tasks, as tasks to evaluate again (keyed `key@goal`),
    excluding any the current plan still has (it evaluates those itself)."""
    return [{"key": f"{a['key']}@{a['goal']}", "type": "backend", "description": "regression",
             "file_scope": ["-"], "acceptance": a["acceptance"]}
            for a in state.accepted
            if a["goal"] != state.goal and a["key"] not in current_keys]


class LoopSteps(Protocol):
    """How each step is carried out (the CLI's commands; fakes in tests)."""

    def plan_tasks(self, state: LoopState) -> list[dict]: ...

    def run(self, state: LoopState) -> tuple[list[int], str]:
        """Run the goal; return (escalated task ids, why the run stopped early or "")."""

    def evaluate(self, state: LoopState) -> dict:
        """`Evaluation.to_dict()` of the current plan plus `regression_tasks`."""

    def revise(self, state: LoopState, revision_goal: str) -> tuple[str, float]:
        """Draft the revised plan; return (its path, what planning cost)."""

    def amend(self, state: LoopState) -> str:
        """Replace the goal with `state.pending`; return the new goal id."""


def drive(state: LoopState, steps: LoopSteps, save: Callable[[LoopState], None],
          log: Callable[[str], None] = print) -> LoopState:
    """Advance until the loop needs the human (approve, paused) or ends (done,
    stopped). State is saved after every step, so an interrupted loop resumes where
    it was; a step that raises leaves the phase unchanged, to be retried."""
    while state.phase not in WAITING + FINAL:
        log(f"\n== loop round {state.round}: {state.phase} (goal {state.goal})")
        if state.phase == RUN:
            escalated, stopped = steps.run(state)
            after_run(state, escalated, stopped)
        elif state.phase == EVALUATE:
            evaluation = steps.evaluate(state)
            broken = [g["task"] for g in evaluation["gaps"] if g["kind"] == "broken"]
            remember_merged(state, steps.plan_tasks(state),
                            list(evaluation.get("passed", [])) + broken)
            after_evaluate(state, evaluation)
        elif state.phase == REVISE:
            path, cost = steps.revise(state, state.history[-1]["revision_goal"])
            after_revise(state, path, cost)
        elif state.phase == AMEND:
            after_amend(state, steps.amend(state))
        else:
            raise LoopError(f"unknown loop phase {state.phase!r}")
        save(state)
    log(f"\n== loop {state.phase}" + (f": {state.reason}" if state.reason else ""))
    return state
