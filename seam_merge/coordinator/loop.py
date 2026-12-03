"""The build loop (doc §15.2): plan -> run -> evaluate -> revise -> approve -> repeat.

When a plan is complete the loop can grow the product (doc §15.2, "Grow"): the next
milestone of a human-written roadmap (`roadmap`), then, up to `grow` times, a
milestone the lead chooses itself toward the product vision. Each milestone is drafted
by the planner and goes in through the same approval gate (or `auto`) and `amend` as
a revision, so nothing about review, merge or escalation changes.

This module decides; it runs nothing. `LoopState` is the loop's whole memory (saved
as `<state-dir>/loop.json` between invocations), and `advance` says what to do next
from what just happened. The CLI (`seam loop`) performs each step with the ordinary
commands (`run`, `evaluate`, `plan --base`, `amend`), so every check, lock and
budget rule of those commands applies inside the loop too.

What keeps it safe and bounded (invariants 9 and 11, the budget cap):
- an escalated task PAUSES the loop for a human ruling; the loop never resolves one;
- by default every revised plan waits for the human's approval (`approve`); with
  `auto` it does not, which is opt-in and labelled unmeasured (CLAUDE.md milestone);
- an acceptance test that has never passed, even after a revision aimed at it merged,
  PAUSES the loop: the test may be the thing that is wrong, which only a human can
  tell (`drop_test` is that ruling);
- a roadmap milestone titled "research ..." is done by the web researcher (doc §16):
  no tasks, no code; its report goes to every later plan as data;
- it stops when the plan is complete (and no milestone is left to grow into), when
  the budget (runs + planning) is spent, after `max_rounds` fix revisions within one
  milestone, once the lead has chosen `grow` milestones, or when a revision made no
  progress (the number of blocking gaps did not go down): then the human decides,
  rather than the loop spinning on the same failure.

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
GROW = "grow"  # the plan is complete: draft the next milestone, if any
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
    # Growing past a complete plan (all optional; an older loop.json loads without them)
    roadmap: str | None = None  # path of the roadmap file, re-read at every milestone
    grow: int = 0  # most milestones the lead may choose itself, after the roadmap
    grown: int = 0  # milestones the lead has chosen so far
    vision: str = ""  # what the product is for: the lead grows toward it
    milestone: str = ""  # the current milestone's title ("" = the starting plan)
    milestone_round: int = 1  # the round the current milestone started in
    milestones_done: list[str] = field(default_factory=list)
    pending_milestone: str = ""  # the milestone `pending` was drafted for
    pending_grown: bool = False  # ... and whether the lead chose it
    dropped: list[dict] = field(default_factory=list)  # carried tests a human dropped
    # Web research reports ({"title", "path"}) from research milestones; every later
    # plan gets them as data. `web`: research milestones run the web researcher.
    research: list[dict] = field(default_factory=list)
    web: bool = True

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


def gap_line(gap: dict) -> str:
    """One line a human can act on: `task (kind): what failed`. For a failed test that
    is the error after the scenario (`... -- AssertionError: ...`), cut short."""
    detail = gap.get("detail", "")
    short = detail.split(" -- ", 1)[-1].strip().splitlines()
    return f"{gap['task']} ({gap['kind']}): {(short[0] if short else '')[:160]}"


def after_evaluate(state: LoopState, evaluation: dict) -> None:
    """Record the evaluation and decide: done, stop, or revise the plan."""
    blocking = [g for g in evaluation["gaps"] if g["kind"] in ("broken", "not done",
                                                                "unchecked")]
    state.history.append({"round": state.round, "goal": state.goal, "plan": state.plan,
                          "target": evaluation.get("target", ""),
                          "passed": evaluation.get("passed", []),
                          "blocking": len(blocking), "complete": evaluation["complete"],
                          "revision_goal": evaluation.get("revision_goal", ""),
                          "milestone": state.milestone,
                          "gaps": [gap_line(g) for g in blocking[:10]]})
    if evaluation["complete"]:
        if state.roadmap or state.grow:  # GROW closes the milestone, then decides
            state.phase, state.reason = GROW, ""
        else:
            state.phase, state.reason = DONE, COMPLETE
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
    previous = [h for h in state.history[:-1] if not h["complete"]
                and h.get("milestone", "") == state.milestone]
    suspect = [g["task"] for g in blocking
               if g["kind"] == "broken" and not ever_passed(state, g["task"])]
    if previous and len(blocking) >= previous[-1]["blocking"] and suspect \
            and len(suspect) == len(blocking):
        # Every gap left is a test that has never passed, even after a revision aimed
        # at it merged: the test may be what is wrong (the racing loop's r9 test
        # registered a 2-letter name the code rightly refuses). Only a human can tell.
        state.phase, state.reason = PAUSED, (
            f"acceptance test(s) {suspect} never passed, even after a revision aimed at "
            "them merged: the test itself may be wrong. Check it; if it is, drop it "
            "(`seam loop --drop-test <name>`, for an earlier round's test) or fix it in "
            f"{state.plan}; if the code is wrong, fix the code. Then continue the loop")
        state.history[-1]["resume"] = EVALUATE
    elif previous and len(blocking) >= previous[-1]["blocking"]:
        # Name the gaps, so the stop (and its notice) says what failed. An earlier
        # round's test that passed before may be one a planned change made obsolete
        # (racing: How to play moved off index.html on purpose): say how to drop it.
        carried = [g["task"] for g in blocking if g["kind"] == "broken" and "@" in g["task"]]
        state.phase, state.reason = STOPPED, (
            f"no progress: {len(blocking)} blocking gap(s), {previous[-1]['blocking']} "
            "before the last revision: " + "; ".join(gap_line(g) for g in blocking[:3])
            + (f" (+{len(blocking) - 3} more)" if len(blocking) > 3 else "") + ". "
            + (f"If a change to {carried} was on purpose, the earlier test is obsolete: "
               "drop it (`seam loop --drop-test <name>`); otherwise " if carried else "")
            + "fix the plan or the code, then start a new loop")
    elif state.round - state.milestone_round >= state.max_rounds:
        state.phase, state.reason = STOPPED, (
            f"round cap: {state.max_rounds} revision(s)"
            + (f" in milestone {state.milestone!r}" if state.milestone else ""))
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
        what = (f"the plan for milestone {state.pending_milestone!r}"
                + (" (the lead chose it)" if state.pending_grown else "")
                if state.pending_milestone else "the revised plan")
        state.phase, state.reason = APPROVE, (
            f"review {what} {new_plan} (edit it if you like), then approve it")


def approve(state: LoopState) -> None:
    if state.phase != APPROVE or not state.pending:
        raise LoopError(f"nothing to approve: the loop is {state.phase!r}")
    state.phase, state.reason = AMEND, ""


def after_amend(state: LoopState, new_goal: str) -> None:
    """The revised plan replaced the goal: the next round runs it."""
    state.plan, state.goal, state.pending = state.pending, new_goal, None
    state.round += 1
    if state.pending_milestone:
        state.milestone, state.milestone_round = state.pending_milestone, state.round
        state.grown += state.pending_grown
        state.pending_milestone, state.pending_grown = "", False
    state.phase, state.reason = RUN, ""


COMPLETE = "complete: every task merged and its acceptance test passes on the merged tree"


def parse_roadmap(text: str) -> tuple[str, list[tuple[str, str]]]:
    """A roadmap is Markdown: each `## ` heading starts one milestone (its title; the
    text under it is what the milestone asks for), in the order to build them. Text
    before the first heading is the product vision. Raises `LoopError` if there is no
    milestone or two share a title (titles are how finished milestones are tracked,
    so the human may add, edit or reorder the rest while the loop runs)."""
    preamble, sections = [], []
    for line in text.splitlines():
        if line.startswith("## "):
            sections.append([line[3:].strip(), []])
        elif sections:
            sections[-1][1].append(line)
        else:
            preamble.append(line)
    milestones = [(title, "\n".join(body).strip()) for title, body in sections]
    titles = [t for t, _ in milestones]
    if not milestones or not all(titles):
        raise LoopError("the roadmap has no milestone: start each one with a `## title` line")
    dupes = sorted({t for t in titles if titles.count(t) > 1})
    if dupes:
        raise LoopError(f"roadmap milestones must have distinct titles: {dupes}")
    return "\n".join(preamble).strip(), milestones


def is_research(title: str) -> bool:
    """A roadmap milestone whose title starts with "research" is done by the web
    researcher (doc §16), not by a plan of tasks."""
    return title.strip().lower().startswith("research")


def next_research(state: LoopState, roadmap_text: str | None) -> tuple[str, str] | None:
    """The next roadmap milestone, if it is a research one and the loop may use the
    web: (title, body). Order is kept: research runs when its turn comes."""
    if not state.web or roadmap_text is None or state.run_budget() <= 0:
        return None
    for title, body in parse_roadmap(roadmap_text)[1]:
        if title not in state.milestones_done:
            return (title, body) if is_research(title) else None
    return None


def after_research(state: LoopState, title: str, path: str, cost_usd: float) -> None:
    """A research milestone is done: keep its report for every later plan, count its
    cost as planning, and stay in GROW for the next milestone."""
    state.planning_usd += cost_usd
    state.research.append({"title": title, "path": path})
    state.milestones_done.append(title)


def next_milestone(state: LoopState, roadmap_text: str | None) -> str | None:
    """The plan is complete: choose what to build next and return the planner's goal
    for it (recording it as `pending_milestone`), or None after ending the loop.

    The roadmap's first milestone not yet done comes first; once the roadmap is
    finished, the lead chooses one itself while `grown < grow`. Its goal carries the
    vision and any worker proposals (unverified, as in a revision)."""
    if state.milestone and state.milestone not in state.milestones_done:
        state.milestones_done.append(state.milestone)
    if state.run_budget() <= 0:
        state.phase, state.reason = STOPPED, "budget spent"
        return None
    vision = state.vision
    milestones: list[tuple[str, str]] = []
    if roadmap_text is not None:
        preamble, milestones = parse_roadmap(roadmap_text)
        vision = preamble or vision
    proposals = state.history[-1].get("revision_goal", "") if state.history else ""
    head = ("Every task planned so far is merged and its acceptance test passes on the "
            "merged code. Do not plan that work again; build on it.\n\n"
            + (f"PRODUCT VISION:\n{vision}\n\n" if vision else ""))
    tail = f"\n\n{proposals}" if proposals else ""
    for title, body in milestones:
        if title not in state.milestones_done:
            state.pending_milestone, state.pending_grown = title, False
            return (f"{head}NEXT MILESTONE (from the human's roadmap): {title}\n{body}\n\n"
                    "Plan the work for this milestone only." + tail)
    if state.grown < state.grow:
        state.pending_milestone = f"lead-{state.grown + 1}"
        state.pending_grown = True
        return (f"{head}No milestone is written for what comes next: choose it. Pick the "
                "few features that most move the product toward the vision and fit one "
                "round, plan only those, and say in notes which features you chose and why. "
                "Plan nothing the vision does not call for." + tail)
    state.phase, state.reason = DONE, COMPLETE + (
        "; roadmap finished" if state.roadmap else "") + (
        f"; the lead chose {state.grown} milestone(s), its cap" if state.grow else "")
    return None


def reopen(state: LoopState) -> bool:
    """A finished loop that may still grow (a roadmap, perhaps with milestones added
    since, or lead milestones left) goes back to GROW. Returns whether it did."""
    if state.phase == DONE and (state.roadmap or state.grow > state.grown):
        state.phase, state.reason = GROW, ""
        return True
    return False


def resume(state: LoopState) -> None:
    """Continue a paused loop: after rulings on escalations, run again; after the
    human fixed an acceptance test that could not run, evaluate again."""
    if state.phase != PAUSED:
        raise LoopError(f"the loop is not paused: it is {state.phase!r}")
    again = state.history[-1].get("resume") if state.history else None
    if again:
        state.history.pop()  # that evaluation is superseded by the next one
    state.phase, state.reason = again or RUN, ""


def ever_passed(state: LoopState, task: str) -> bool:
    """Whether an acceptance test has passed in any evaluation: `key@goal` (an earlier
    round's test, carried) or `key` (the current plan's)."""
    key, _, goal = task.partition("@")
    goal = goal or state.goal
    return any(task in h.get("passed", []) or (h.get("goal") == goal and key in h.get("passed", []))
               for h in state.history)


def drop_test(state: LoopState, name: str, why: str = "") -> None:
    """A human rules that an earlier round's acceptance test (`key@goal`) is wrong: it
    is no longer run, it is recorded in `dropped`, and the loop evaluates again. The
    loop never drops a test by itself. The current plan's tests are fixed in the plan
    file instead."""
    if state.phase not in WAITING + (STOPPED,):
        raise LoopError(f"the loop is {state.phase!r}: drop a test while it is paused or "
                        "stopped")
    key, _, goal = name.partition("@")
    found = [a for a in state.accepted if a["key"] == key and a["goal"] == goal]
    if not goal or not found:
        carried = [f"{a['key']}@{a['goal']}" for a in state.accepted if a["goal"] != state.goal]
        raise LoopError(f"no earlier round's test {name!r}: name one of {carried} (a test "
                        f"of the current plan is fixed in {state.plan})")
    state.accepted = [a for a in state.accepted if a not in found]
    state.dropped.append({"test": name, "why": why, "round": state.round})
    if state.history and state.history[-1].get("resume"):
        state.history.pop()  # that evaluation counted the dropped test
    state.phase, state.reason = EVALUATE, ""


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

    def revise(self, state: LoopState, revision_goal: str,
               fresh: bool = False) -> tuple[str, float]:
        """Draft the revised plan; return (its path, what planning cost). `fresh`: the
        goal replaces the plan's goal text rather than extending it (a new milestone)."""

    def amend(self, state: LoopState) -> str:
        """Replace the goal with `state.pending`; return the new goal id."""

    def roadmap(self, state: LoopState) -> str:
        """The text of `state.roadmap`, read now (the human may have edited it)."""

    def research(self, state: LoopState, title: str, body: str) -> tuple[str, float]:
        """Research a milestone on the web; return (the report's path, its cost)."""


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
        elif state.phase == GROW:
            text = steps.roadmap(state) if state.roadmap else None
            research = next_research(state, text)
            if research is not None:
                path, cost = steps.research(state, *research)
                after_research(state, research[0], path, cost)
                save(state)
                continue
            goal = next_milestone(state, text)
            if goal is not None:
                path, cost = steps.revise(state, goal, fresh=True)
                after_revise(state, path, cost)
        elif state.phase == AMEND:
            after_amend(state, steps.amend(state))
        else:
            raise LoopError(f"unknown loop phase {state.phase!r}")
        save(state)
    log(f"\n== loop {state.phase}" + (f": {state.reason}" if state.reason else ""))
    return state
