"""The evaluator (doc §15.2): is the plan done, judged on the merged tree?

After a run, every merged task's acceptance test (§15.1, written by the planner
before any work and never shown to the worker) runs on the target as it now is, in
the sandbox. The result is a list of gaps, each with its evidence:

- `broken`: the task merged but its acceptance test fails on the merged tree;
- `not done`: the task never merged (open, in flight, escalated, cancelled, or never
  loaded); for an escalated or cancelled one, with why: the human's ruling notes and
  the escalation note, so the revision does not plan the same mistake again;
- `unchecked`: its acceptance test could not run (not Python, or pytest did not run),
  so nothing is known;
- `untested`: it merged with no acceptance test (listed, not blocking);
- `proposal`: work a worker set aside instead of doing out of scope (§2); the
  worker's own words, unverified (listed, not blocking).

The plan is complete when no gap is `broken`, `not done` or `unchecked`. Plain
Python with no model calls: what ran and failed is evidence, not judgment. A goal
for the planner's next revision (`revision_goal`) is written from the gaps, so the
build loop (§15.2) can re-plan only what is missing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from seam_merge.coordinator.claims import ACCEPTANCE_DIR, run_probes
from seam_merge.coordinator.lead import Plan
from seam_merge.sandbox.base import Sandbox

BLOCKING = ("broken", "not done", "unchecked")


@dataclass(frozen=True)
class TaskProgress:
    """What the task store says about one plan task: its state, any proposals, and for
    a task that did not merge, why (`why`: the human's latest ruling notes and the
    escalation's own note), so a revision does not repeat what failed."""

    state: str
    proposals: tuple[str, ...] = ()
    why: str = ""


@dataclass(frozen=True)
class Gap:
    task: str
    kind: str  # broken | not done | unchecked | untested | proposal
    detail: str


@dataclass(frozen=True)
class Evaluation:
    """The plan judged on one target commit: the tasks whose acceptance passed there,
    and every gap."""

    goal: str
    target: str
    passed: tuple[str, ...] = ()
    gaps: tuple[Gap, ...] = field(default_factory=tuple)

    @property
    def complete(self) -> bool:
        return not any(g.kind in BLOCKING for g in self.gaps)

    def to_dict(self) -> dict:
        return {"goal": self.goal, "target": self.target, "complete": self.complete,
                "passed": list(self.passed), "gaps": [vars(g) for g in self.gaps],
                "revision_goal": revision_goal(self)}


def evaluate(plan: Plan, progress: dict[str, TaskProgress], snapshot: Path,
             sandbox: Sandbox, target: str = "", timeout: float = 600) -> Evaluation:
    """Judge `plan` on `snapshot` (an export of the merged target): run each merged
    task's acceptance test there in `sandbox`, and list what is missing. `progress`
    maps plan keys to their state in the task store (absent: never loaded)."""
    gaps: list[Gap] = []
    merged = []
    for t in plan.tasks:
        p = progress.get(t["key"])
        if p is None:
            gaps.append(Gap(t["key"], "not done", "never loaded into the state dir"))
        elif p.state != "merged":
            gaps.append(Gap(t["key"], "not done", f"state: {p.state}"
                            + (f"; why: {p.why}" if p.why else "")))
        elif not t.get("acceptance"):
            gaps.append(Gap(t["key"], "untested", "merged; the plan gives no acceptance "
                                                  "test, so nothing checked it"))
        else:
            merged.append(t)
    results = run_probes([(t["key"], "acceptance", t["acceptance"]["code"]) for t in merged],
                         snapshot, sandbox, ACCEPTANCE_DIR, timeout)
    passed = []
    for t, r in zip(merged, results, strict=True):
        if r.outcome == "holds":
            passed.append(t["key"])
        elif r.outcome == "false":
            gaps.append(Gap(t["key"], "broken", f"acceptance fails on the merged tree: "
                                                f"{t['acceptance']['scenario']} -- {r.detail}"))
        else:
            gaps.append(Gap(t["key"], "unchecked", f"acceptance {r.outcome}: {r.detail}"))
    for t in plan.tasks:
        for text in progress.get(t["key"], TaskProgress("")).proposals:
            gaps.append(Gap(t["key"], "proposal", text))
    return Evaluation(plan.goal, target, tuple(passed), tuple(gaps))


def revision_goal(ev: Evaluation) -> str:
    """The instruction for the planner's next revision of the plan: fix what is
    broken, finish what is not done, and (as optional, unverified input) what workers
    proposed. Empty when there is nothing to do."""
    must = [g for g in ev.gaps if g.kind in BLOCKING]
    may = [g for g in ev.gaps if g.kind == "proposal"]
    if not must and not may:
        return ""
    parts = []
    if must:
        parts.append("The evaluation of the merged code found these gaps; plan the work "
                     "that closes them (keep merged, passing tasks out of the plan):\n"
                     + "\n".join(f"- {g.task} ({g.kind}): {g.detail}" for g in must))
    if may:
        parts.append("Workers also proposed this separate work (their own words, "
                     "unverified; plan it only if the goal needs it):\n"
                     + "\n".join(f"- {g.task}: {g.detail}" for g in may))
    return "\n\n".join(parts)
