"""The serialized merge engine: the second gate (doc/architecture.md §6).

For the one task in the `merging` slot: trial-merge its branch onto the current target
off to the side, run the FULL suite on the merged tree in the sandbox, and only if it
is green, publish by moving the target with a compare-and-swap. Any textual conflict
or red suite escalates to `needs_human`; nothing is ever auto-resolved (invariant 9).

Two styles publish the same checks: `merge` (a merge commit per task) and `rebase`
(the task's own commits replayed onto the target, so history stays linear).
"""

from __future__ import annotations

import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path

from seam_merge.engine.errors import SeamError, TargetCheckedOut
from seam_merge.engine.git import GitRepo
from seam_merge.engine.states import Event, State
from seam_merge.engine.task import Task
from seam_merge.sandbox.base import RunResult, Sandbox
from seam_merge.store.sqlite import TaskStore

_OUTPUT_TAIL = 4000
MERGE_STYLES = ("merge", "rebase")


_PYTEST_NO_TESTS = 5  # pytest's exit code when it collected no tests


def _is_pytest(cmd: str) -> bool:
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False
    return any(t == "pytest" or t.endswith("/pytest") for t in tokens)


class BaselineFailed(SeamError):
    """The full suite fails on the target before any task merged. Nothing can merge
    while that is true (every merge needs a green suite), so a run refuses to start
    rather than spend on work that cannot land."""

    def __init__(self, target: str, result: RunResult) -> None:
        if result.env_failure:
            why = (f"the suite command could not run in the sandbox (exit "
                   f"{result.exit_code}): the image lacks a tool; use an --image that "
                   "has the project's toolchain")
        elif result.timed_out:
            why = "the full suite timed out"
        else:
            why = (f"the full suite fails (exit {result.exit_code}); fix {target} first. "
                   "Note SEAM tests commits only: files that exist in your folder but "
                   "are untracked or gitignored are not there")
        super().__init__(f"{target} is not green before any agent ran ({why}).\n"
                         f"--- suite output (tail) ---\n{result.output[-_OUTPUT_TAIL:]}")
        self.result = result


@dataclass(frozen=True)
class _Ready:
    base: str
    merge_sha: str


@dataclass(frozen=True)
class _Escalate:
    notes: str


class MergeEngine:
    """Merges approved tasks into `target`, one at a time.

    Upholds:
    - invariant 4: a task enters merging only via the store's single slot;
    - invariant 5: `merged` only after review (the state machine) AND a green full
      suite on the merged tree, run here, distinct from the reviewer's branch run;
    - invariant 9: textual or semantic conflict -> `needs_human`, never auto-resolved;
    - invariant 10: the suite runs in the sandbox on an exported copy of the tree;
    - invariant 12: the target moves only after both gates, as one CAS, with the merge
      commit recorded first, so `recover` can always settle an interrupted merge.

    `merge_style` "rebase" publishes the task's commits replayed onto the target
    instead of a merge commit; the suite then runs on the replayed tip, which is what
    lands, and its sha is what is recorded first. A commit that does not replay
    escalates like a textual conflict.
    """

    def __init__(
        self,
        store: TaskStore,
        repo: GitRepo,
        sandbox: Sandbox,
        suite_cmd: str,
        target: str = "main",
        suite_timeout: float = 1800,
        scratch: Path | None = None,
        merge_style: str = "merge",
    ) -> None:
        if merge_style not in MERGE_STYLES:
            raise ValueError(f"merge_style must be one of {MERGE_STYLES}, not {merge_style!r}")
        self.merge_style = merge_style
        self.store = store
        self.repo = repo
        self.sandbox = sandbox
        self.suite_cmd = suite_cmd
        self.target = target
        self.suite_timeout = suite_timeout
        self.scratch = scratch

    def run_suite(self, rev: str) -> RunResult:
        """The full suite on `rev`'s committed tree, exported, in the sandbox."""
        if self.scratch is not None:
            Path(self.scratch).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="seam-suite-", dir=self.scratch) as d:
            self.repo.export(self.repo.rev_parse(rev), Path(d))
            return self.sandbox.run(self.suite_cmd, Path(d), self.suite_timeout)

    def require_green_baseline(self) -> RunResult:
        """Raise `BaselineFailed` unless the full suite passes on the target as it is.
        Run it before any agent: a red target means nothing could ever merge.

        A pytest suite that collects no tests (exit 5, a project with no tests yet)
        passes here, and only here: there is nothing on the target to break. The merge
        gate stays strict. Returns the run, so the caller can say which it was."""
        result = self.run_suite(self.target)
        no_tests_yet = (result.exit_code == _PYTEST_NO_TESTS and not result.timed_out
                        and _is_pytest(self.suite_cmd))
        if not result.ok and not no_tests_yet:
            raise BaselineFailed(self.target, result)
        return result

    def recover(self) -> list[Task]:
        """Settle tasks left in `merging` by a crash: `merged` if their merge commit
        landed on the target, else requeued. Call once at startup, before merging."""
        return self.store.recover_merging(
            landed=lambda sha: self.repo.is_ancestor(sha, self.target)
        )

    def merge_next(self) -> Task | None:
        """Merge the next queued task (priority desc, id asc). Returns it in its
        resulting state, or None if nothing is queued.

        If preparing the merge fails unexpectedly, the task is requeued (the target was
        never touched) and the error re-raised.
        """
        if self.repo.checked_out_in(self.target):
            raise TargetCheckedOut(self.target)
        queued = self.store.list(State.QUEUED_FOR_MERGE)
        if not queued:
            return None
        nxt = min(queued, key=lambda t: (-t.spec.priority, t.id))
        task = self.store.transition(nxt.id, Event.TAKE)

        try:
            outcome = self._prepare(task)
        except BaseException:
            self.store.transition(task.id, Event.RECOVER)
            raise
        if isinstance(outcome, _Escalate):
            return self.store.transition(task.id, Event.MERGE_CONFLICT, review_notes=outcome.notes)

        # Both gates passed. Record, then publish, then mark: a crash between any two
        # of these steps is settled by `recover` (doc §6 crash-safety).
        self.store.record_merge_commit(task.id, outcome.base, outcome.merge_sha)
        if not self.repo.update_branch(self.target, outcome.merge_sha, expected=outcome.base):
            # The target moved underneath us (outside SEAM). Nothing was published;
            # requeue so the next attempt merges against the new target.
            return self.store.transition(task.id, Event.RECOVER)
        return self.store.transition(task.id, Event.MERGE_CLEAN)

    def _prepare(self, task: Task) -> _Ready | _Escalate:
        base = self.repo.rev_parse(self.target)
        branch = self.repo.rev_parse(task.branch or "")
        trial = self.repo.merge_tree(base, branch)
        if trial.conflicts:
            return _Escalate(
                "textual conflict with "
                f"{self.target} in: {', '.join(trial.conflicts)}. Scopes are disjoint, so "
                f"{self.target} changed outside SEAM; a human must reconcile."
            )
        if self.merge_style == "rebase":
            replay = self.repo.replay(base, branch, self.scratch)
            if replay.tip is None:
                if not replay.conflicts:
                    return _Escalate(
                        "the branch has a merge commit, which a rebase cannot replay; a "
                        "human must reconcile it (or merge it with --merge-style merge)")
                return _Escalate(
                    f"a commit of the task does not replay onto {self.target} in: "
                    f"{', '.join(replay.conflicts)}. Scopes are disjoint, so "
                    f"{self.target} changed outside SEAM; a human must reconcile.")
            merge_sha = replay.tip
        else:
            merge_sha = self.repo.commit_tree(
                trial.tree,
                [base, branch],
                f"Merge task {task.id}: {task.spec.description}\n\nSEAM-Task: {task.id}\n"
                f"SEAM-Worker: {task.owner}",
            )
        with tempfile.TemporaryDirectory(prefix="seam-merge-", dir=self.scratch) as d:
            self.repo.export(merge_sha, Path(d))
            result = self.sandbox.run(self.suite_cmd, Path(d), self.suite_timeout)
        if not result.ok:
            why = "timed out" if result.timed_out else f"failed (exit {result.exit_code})"
            # Is the target itself broken? Then this is not a conflict with the task.
            if not self.run_suite(base).ok:
                cause = (f"{self.target} ITSELF fails the suite at {base[:10]}, so this is "
                         "not a conflict with the task. Fix the target, then `resolve` "
                         "the task (its approved branch needs no change)")
            else:
                cause = (f"{self.target} alone passes, so this is a semantic conflict "
                         f"between the task and {self.target}")
            return _Escalate(
                f"full suite {why} on the merged tree with no textual conflict: {cause}.\n"
                f"--- suite output (tail) ---\n{result.output[-_OUTPUT_TAIL:]}"
            )
        return _Ready(base=base, merge_sha=merge_sha)
