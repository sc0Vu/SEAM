"""Merge-engine tests on real throwaway git repos.

The sandbox is a fake that *inspects* the exported tree instead of executing it, so
no fixture code runs on the host. Its "suite" is: every `from lib import NAME` in any
file must name something `lib.py` defines — enough to express a semantic conflict.
"""

import pytest

from seam_merge.engine.errors import TargetCheckedOut
from seam_merge.engine.git import GitRepo
from seam_merge.engine.merge import BaselineFailed, MergeEngine
from seam_merge.engine.states import Event, State
from seam_merge.engine.task import TaskSpec
from seam_merge.sandbox.base import RunResult
from seam_merge.store import TaskStore
from tests.fakes import ImportCheckSandbox
from tests.gitfixture import branch_with, commit_files, git, make_repo

LIB = "def greet():\n    return 'hi'\n"


@pytest.fixture
def env(tmp_path):
    repo = make_repo(tmp_path, {"lib.py": LIB, "app.py": "from lib import greet\n"})
    store = TaskStore(tmp_path / "seam.sqlite")
    sandbox = ImportCheckSandbox()
    engine = MergeEngine(store, GitRepo(repo), sandbox, suite_cmd="pytest", scratch=tmp_path)
    yield repo, store, sandbox, engine
    store.close()


def approved_task(store, repo, branch, scope, files, priority=0):
    """A task that went claim -> review -> approve, with its branch committed."""
    branch_with(repo, branch, files)
    t = store.create(TaskSpec(goal_id="g", type="backend", description=branch,
                              file_scope=tuple(scope), priority=priority))
    store.claim("w", "backend")
    store.transition(t.id, Event.START, branch=branch)
    for e in (Event.SUBMIT, Event.PICKUP, Event.APPROVE, Event.ENQUEUE):
        store.transition(t.id, e)
    return store.get(t.id)


def main_files(repo):
    return set(git(repo, "ls-tree", "--name-only", "main").splitlines())


def test_disjoint_tasks_both_merge_green(env):
    """Engine half of v1 case 1: two disjoint-scope tasks merge with zero human touch."""
    repo, store, sandbox, engine = env
    a = approved_task(store, repo, "seam/a", ["feature_a.py"], {"feature_a.py": "A = 1\n"})
    b = approved_task(store, repo, "seam/b", ["feature_b.py"], {"feature_b.py": "B = 1\n"})

    assert engine.merge_next().state is State.MERGED
    assert engine.merge_next().state is State.MERGED
    assert engine.merge_next() is None

    assert {"feature_a.py", "feature_b.py"} <= main_files(repo)
    head_parents = git(repo, "rev-list", "--parents", "-n1", "main").split()[1:]
    assert len(head_parents) == 2  # a real merge commit
    assert [store.get(t.id).state for t in (a, b)] == [State.MERGED, State.MERGED]
    # The suite ran once per merge, on an exported tree with no .git.
    assert [c[0] for c in sandbox.calls] == ["pytest", "pytest"]
    assert all(".git" not in c[2] for c in sandbox.calls)


def test_semantic_conflict_escalates_and_main_stays_green(env):
    """Engine half of v1 case 2: each branch is fine alone; merged they break."""
    repo, store, _, engine = env
    rename = approved_task(
        store, repo, "seam/rename", ["lib.py", "app.py"],
        {"lib.py": LIB.replace("greet", "hello"), "app.py": "from lib import hello\n"},
    )
    caller = approved_task(store, repo, "seam/caller", ["extra.py"],
                           {"extra.py": "from lib import greet\n"})

    assert engine.merge_next().state is State.MERGED
    main_after_rename = git(repo, "rev-parse", "main")

    escalated = engine.merge_next()
    assert escalated.id == caller.id
    assert escalated.state is State.NEEDS_HUMAN
    assert "semantic conflict between the task and main" in escalated.review_notes
    assert "main alone passes" in escalated.review_notes
    assert "cannot import name 'greet'" in escalated.review_notes
    assert git(repo, "rev-parse", "main") == main_after_rename  # break never merged
    assert store.get(rename.id).state is State.MERGED


def test_textual_conflict_escalates_without_running_suite(env):
    repo, store, sandbox, engine = env
    t = approved_task(store, repo, "seam/t", ["lib.py"], {"lib.py": "def greet(): return 1\n"})
    # Someone outside SEAM edits the same line on main.
    wt = repo.parent / "outside"
    git(repo, "worktree", "add", "-q", str(wt), "main")
    commit_files(wt, {"lib.py": "def greet(): return 2\n"})
    git(repo, "worktree", "remove", "--force", str(wt))
    main_before = git(repo, "rev-parse", "main")

    got = engine.merge_next()
    assert (got.id, got.state) == (t.id, State.NEEDS_HUMAN)
    assert "textual conflict" in got.review_notes and "lib.py" in got.review_notes
    assert git(repo, "rev-parse", "main") == main_before
    assert sandbox.calls == []


def test_queue_order_is_priority_then_id(env):
    repo, store, _, engine = env
    low = approved_task(store, repo, "seam/low", ["l.py"], {"l.py": ""}, priority=0)
    high = approved_task(store, repo, "seam/high", ["h.py"], {"h.py": ""}, priority=9)
    assert [engine.merge_next().id, engine.merge_next().id] == [high.id, low.id]


def test_target_moved_mid_suite_requeues_without_clobbering(env, tmp_path):
    repo, store, sandbox, engine = env
    t = approved_task(store, repo, "seam/t", ["t.py"], {"t.py": ""})
    outside = branch_with(repo, "outside", {"o.py": ""})
    sandbox.during = lambda: git(repo, "update-ref", "refs/heads/main", outside)

    got = engine.merge_next()
    assert (got.id, got.state) == (t.id, State.QUEUED_FOR_MERGE)
    assert git(repo, "rev-parse", "main") == outside  # the outside commit survives

    sandbox.during = None
    assert engine.merge_next().state is State.MERGED
    assert {"t.py", "o.py"} <= main_files(repo)


def test_unexpected_error_before_publish_requeues_and_reraises(env):
    repo, store, sandbox, engine = env
    t = approved_task(store, repo, "seam/t", ["t.py"], {"t.py": ""})
    main_before = git(repo, "rev-parse", "main")

    def boom():
        raise RuntimeError("sandbox died")

    sandbox.during = boom
    with pytest.raises(RuntimeError):
        engine.merge_next()
    assert store.get(t.id).state is State.QUEUED_FOR_MERGE  # slot released
    assert git(repo, "rev-parse", "main") == main_before


def _crash_on(monkeypatch, obj, method):
    def die(*a, **kw):
        raise KeyboardInterrupt("simulated crash")
    monkeypatch.setattr(obj, method, die)


def test_crash_after_publish_recovers_to_merged(env, tmp_path, monkeypatch):
    repo, store, sandbox, engine = env
    t = approved_task(store, repo, "seam/t", ["t.py"], {"t.py": ""})
    real = store.transition

    def transition(task_id, event, **kw):
        if event is Event.MERGE_CLEAN:
            raise KeyboardInterrupt("simulated crash")
        return real(task_id, event, **kw)

    monkeypatch.setattr(store, "transition", transition)
    with pytest.raises(KeyboardInterrupt):
        engine.merge_next()
    assert "t.py" in main_files(repo)  # published...
    assert store.get(t.id).state is State.MERGING  # ...but not marked

    restarted = TaskStore(tmp_path / "seam.sqlite")
    fresh = MergeEngine(restarted, GitRepo(repo), sandbox, suite_cmd="pytest")
    assert [(r.id, r.state) for r in fresh.recover()] == [(t.id, State.MERGED)]
    restarted.close()


def test_crash_before_publish_recovers_to_queued(env, tmp_path, monkeypatch):
    repo, store, sandbox, engine = env
    t = approved_task(store, repo, "seam/t", ["t.py"], {"t.py": ""})
    main_before = git(repo, "rev-parse", "main")
    _crash_on(monkeypatch, engine.repo, "update_branch")  # recorded, not yet published
    with pytest.raises(KeyboardInterrupt):
        engine.merge_next()
    assert store.get(t.id).state is State.MERGING

    restarted = TaskStore(tmp_path / "seam.sqlite")
    fresh = MergeEngine(restarted, GitRepo(repo), sandbox, suite_cmd="pytest")
    assert [(r.id, r.state) for r in fresh.recover()] == [(t.id, State.QUEUED_FOR_MERGE)]
    assert git(repo, "rev-parse", "main") == main_before
    restarted.close()


def test_refuses_when_target_checked_out(env):
    repo, store, _, engine = env
    t = approved_task(store, repo, "seam/t", ["t.py"], {"t.py": ""})
    git(repo, "checkout", "-q", "main")
    with pytest.raises(TargetCheckedOut):
        engine.merge_next()
    assert store.get(t.id).state is State.QUEUED_FOR_MERGE


def test_baseline_is_checked_on_the_committed_target(env):
    repo, store, sandbox, engine = env
    engine.require_green_baseline()  # green: no error
    assert sandbox.calls[-1][0] == "pytest"
    git(repo, "update-ref", "refs/heads/main",  # main is now red
        branch_with(repo, "broken", {"app.py": "from lib import nope\n"}))
    with pytest.raises(BaselineFailed, match="main is not green before any agent ran") as e:
        engine.require_green_baseline()
    assert "cannot import name 'nope'" in str(e.value)
    assert "untracked or gitignored" in str(e.value)  # the funda-cli lesson


def test_baseline_names_a_missing_tool_as_an_image_problem(env):
    repo, store, _, engine = env
    engine.sandbox = type("NoTool", (), {
        "run": lambda self, cmd, wd, t: RunResult(127, "sh: 1: go: not found")})()
    with pytest.raises(BaselineFailed, match="could not run in the sandbox .*--image"):
        engine.require_green_baseline()


def test_a_red_target_is_not_blamed_on_the_task(env):
    """main breaks outside SEAM after a task was approved: the escalation must say the
    target is broken (and that `resolve` applies once it is fixed), not guess a
    semantic conflict."""
    repo, store, _, engine = env
    t = approved_task(store, repo, "seam/t", ["t.py"], {"t.py": ""})
    git(repo, "update-ref", "refs/heads/main",
        branch_with(repo, "broken", {"app.py": "from lib import nope\n"}))
    escalated = engine.merge_next()
    assert escalated.id == t.id and escalated.state is State.NEEDS_HUMAN
    assert "main ITSELF fails the suite" in escalated.review_notes
    assert "not a conflict with the task" in escalated.review_notes


@pytest.mark.parametrize("suite, exit_code, timed_out, passes", [
    ("python -m pytest -q", 5, False, True),   # pytest collected no tests: nothing to break
    ("pytest tests", 5, False, True),
    ("go test ./...", 5, False, False),       # exit 5 means "no tests" only for pytest
    ("python -m pytest -q", 5, True, False),  # a timeout is never a pass
    ("python -m pytest -q", 1, False, False),
])
def test_baseline_of_a_project_with_no_tests_yet(env, suite, exit_code, timed_out, passes):
    _, _, _, engine = env
    engine.suite_cmd = suite
    engine.sandbox = type("S", (), {"run": lambda self, cmd, wd, t: RunResult(
        exit_code, "no tests ran", timed_out)})()
    if passes:
        assert engine.require_green_baseline().exit_code == 5
    else:
        with pytest.raises(BaselineFailed):
            engine.require_green_baseline()


# -- merge style "rebase": the task's own commits replayed, linear history (doc §6) -------

@pytest.fixture
def rebase_env(tmp_path):
    repo = make_repo(tmp_path, {"lib.py": LIB, "app.py": "from lib import greet\n"})
    store = TaskStore(tmp_path / "seam.sqlite")
    engine = MergeEngine(store, GitRepo(repo), ImportCheckSandbox(), suite_cmd="pytest",
                         scratch=tmp_path, merge_style="rebase")
    yield repo, store, engine
    store.close()


def fmt(repo, rev, f):
    return git(repo, "log", "-1", f"--format={f}", rev)


def test_rebase_lands_the_tasks_commits_with_no_merge_commit(rebase_env):
    """Case 1 under rebase: both tasks land, main stays linear, each commit keeps its
    author and message, SEAM commits, and what was recorded is what main points at."""
    repo, store, engine = rebase_env
    before = git(repo, "rev-parse", "main")
    a = approved_task(store, repo, "seam/a", ["feature_a.py"], {"feature_a.py": "A = 1\n"})
    b = approved_task(store, repo, "seam/b", ["feature_b.py"], {"feature_b.py": "B = 1\n"})
    assert engine.merge_next().state is State.MERGED
    done = engine.merge_next()
    assert done.state is State.MERGED and done.id == b.id
    assert {"feature_a.py", "feature_b.py"} <= main_files(repo)
    assert git(repo, "rev-list", "--merges", "main") == ""
    assert git(repo, "rev-list", "--count", f"{before}..main") == "2"
    assert done.merge_sha == git(repo, "rev-parse", "main")  # recover() settles on this
    assert git(repo, "rev-parse", "main~1") == store.get(a.id).merge_sha
    assert fmt(repo, "main", "%s|%an|%cn") == "work on seam/b|t|SEAM merge engine"
    # b was branched before a landed: replayed onto it, so it is not b's own commit.
    assert git(repo, "rev-parse", "main") != git(repo, "rev-parse", "seam/b")


def test_rebase_replays_every_commit_of_a_reworked_branch(rebase_env):
    repo, store, engine = rebase_env
    approved_task(store, repo, "seam/x", ["x.py"], {"x.py": "X = 1\n"})
    wt = repo.parent / "wt-x2"
    git(repo, "worktree", "add", "-q", str(wt), "seam/x")
    commit_files(wt, {"x.py": "X = 2\n"}, "rework x")
    git(repo, "worktree", "remove", "--force", str(wt))
    branch_with(repo, "other", {"other.py": "O = 1\n"})  # main moves first
    git(repo, "update-ref", "refs/heads/main", "other")
    assert engine.merge_next().state is State.MERGED
    assert git(repo, "log", "--format=%s", "-3", "main").splitlines() == [
        "rework x", "work on seam/x", "work on other"]
    assert git(repo, "show", "main:x.py") == "X = 2"


def test_rebase_escalates_a_semantic_conflict_and_leaves_main(rebase_env):
    """Case 2 under rebase: the suite runs on the replayed tip; red -> needs_human."""
    repo, store, engine = rebase_env
    approved_task(store, repo, "seam/rename", ["lib.py"],
                  {"lib.py": "def salute():\n    return 'hi'\n"})
    before = git(repo, "rev-parse", "main")
    task = engine.merge_next()
    assert task.state is State.NEEDS_HUMAN and "semantic conflict" in task.review_notes
    assert git(repo, "rev-parse", "main") == before


def test_rebase_escalates_a_commit_that_does_not_replay(rebase_env):
    """The branch's net change merges clean, but its first commit conflicts with a
    change made to main outside SEAM: never resolved by SEAM, so a human decides."""
    repo, store, engine = rebase_env
    approved_task(store, repo, "seam/y", ["lib.py"],
                  {"lib.py": "def greet():\n    return 'yo'\n"})
    wt = repo.parent / "wt-y2"
    git(repo, "worktree", "add", "-q", str(wt), "seam/y")
    commit_files(wt, {"lib.py": LIB}, "undo")  # net: lib.py unchanged
    git(repo, "worktree", "remove", "--force", str(wt))
    branch_with(repo, "outside", {"lib.py": "def greet():\n    return 'hey'\n"})
    git(repo, "update-ref", "refs/heads/main", "outside")
    before = git(repo, "rev-parse", "main")
    task = engine.merge_next()
    assert task.state is State.NEEDS_HUMAN
    assert "does not replay" in task.review_notes and "lib.py" in task.review_notes
    assert git(repo, "rev-parse", "main") == before


def test_rebase_refuses_a_branch_with_a_merge_commit(rebase_env):
    repo, store, engine = rebase_env
    approved_task(store, repo, "seam/m", ["m.py"], {"m.py": "M = 1\n"})
    branch_with(repo, "side", {"side.py": "S = 1\n"})
    wt = repo.parent / "wt-m2"
    git(repo, "worktree", "add", "-q", str(wt), "seam/m")
    git(wt, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    git(repo, "worktree", "remove", "--force", str(wt))
    task = engine.merge_next()
    assert task.state is State.NEEDS_HUMAN and "merge commit" in task.review_notes


def test_a_rebased_branch_is_deleted_once_its_copy_landed(rebase_env):
    repo, store, engine = rebase_env
    branch_with(repo, "other", {"other.py": "O = 1\n"})
    t = approved_task(store, repo, "seam/z", ["z.py"], {"z.py": "Z = 1\n"})
    git(repo, "update-ref", "refs/heads/main", "other")
    done = engine.merge_next()
    g = GitRepo(repo)
    assert not g.delete_merged_branch("seam/z", "main")  # its own commit is not on main
    assert g.delete_merged_branch("seam/z", "main", landed_as=done.merge_sha)
    assert not g.has_branch("seam/z") and t.id == done.id


def test_an_unknown_merge_style_is_refused(env):
    repo, store, sandbox, _ = env
    with pytest.raises(ValueError, match="merge_style"):
        MergeEngine(store, GitRepo(repo), sandbox, suite_cmd="pytest", merge_style="squash")
