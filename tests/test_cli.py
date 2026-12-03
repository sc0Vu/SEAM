import json
from pathlib import Path

import pytest

from seam_merge import cli
from seam_merge.coordinator.lead import load_plan
from seam_merge.engine.scope import scopes_overlap
from tests.gitfixture import git, make_repo

EXAMPLES = Path(__file__).parent.parent / "examples" / "greeter"


@pytest.mark.parametrize("plan", ["case1.json", "case2.json"])
def test_example_plans_are_valid_and_disjoint(plan):
    a, b = load_plan(EXAMPLES / plan).tasks
    # Disjoint scopes are what let both run in parallel (case 2's conflict is semantic).
    assert not scopes_overlap(a["file_scope"], b["file_scope"])


def test_add_goal_then_status_and_inspect(tmp_path, capsys):
    state = str(tmp_path / "state")
    assert cli.main(["add-goal", "--state-dir", state, "--plan", str(EXAMPLES / "case1.json")]) == 0
    assert "shout" in capsys.readouterr().out

    assert cli.main(["status", "--state-dir", state]) == 0
    out = capsys.readouterr().out
    assert "open=2" in out and "merge slot: free" in out

    assert cli.main(["inspect", "--state-dir", state, "--task", "1"]) == 0
    assert "shout.py" in capsys.readouterr().out


def test_inspect_unknown_task_is_a_clean_error(tmp_path, capsys):
    assert cli.main(["inspect", "--state-dir", str(tmp_path), "--task", "99"]) == 1
    assert "TaskNotFound" in capsys.readouterr().err


def test_run_refuses_without_auth_before_spending(tmp_path, monkeypatch, capsys):
    for k in cli.AUTH_ENV:
        monkeypatch.delenv(k, raising=False)
    repo = make_repo(tmp_path, {"a.py": ""})
    assert cli.main(["run", "--repo", str(repo), "--state-dir", str(tmp_path / "s")]) == 1
    assert "CLAUDE_CODE_OAUTH_TOKEN" in capsys.readouterr().err


def test_run_refuses_checked_out_target(tmp_path, monkeypatch, capsys):
    for k in cli.AUTH_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-not-used")
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/true")
    repo = make_repo(tmp_path, {"a.py": ""})
    git(repo, "checkout", "-q", "main")
    assert cli.main(["run", "--repo", str(repo), "--state-dir", str(tmp_path / "s")]) == 1
    assert "dedicated clone" in capsys.readouterr().err


def test_add_goal_twice_is_a_clean_error(tmp_path, capsys):
    args = ["add-goal", "--state-dir", str(tmp_path), "--plan", str(EXAMPLES / "case1.json")]
    assert cli.main(args) == 0
    assert cli.main(args) == 1
    assert "GoalAlreadyLoaded" in capsys.readouterr().err


def test_exactly_one_credential_must_be_set(monkeypatch):
    for k in cli.AUTH_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "x")
    assert cli.select_credential() == "CLAUDE_CODE_OAUTH_TOKEN"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "y")
    with pytest.raises(cli.PreflightError, match="unset one"):
        cli.select_credential()


def test_plan_refuses_an_existing_out_file_before_anything_else(tmp_path, capsys):
    repo = make_repo(tmp_path, {"a.py": ""})
    out = tmp_path / "plan.json"
    out.write_text("{}")
    assert cli.main(["plan", "--repo", str(repo), "--goal", "g", "--out", str(out),
                     "--state-dir", str(tmp_path / "s")]) == 1
    assert "exists" in capsys.readouterr().err


def test_plan_base_must_be_a_valid_plan_before_anything_starts(tmp_path, capsys):
    repo = make_repo(tmp_path, {"a.py": ""})
    bad = tmp_path / "base.json"
    bad.write_text('{"goal": "g", "tasks": []}')
    assert cli.main(["plan", "--repo", str(repo), "--goal", "g", "--base", str(bad),
                     "--out", str(tmp_path / "new.json"),
                     "--state-dir", str(tmp_path / "s")]) == 1
    assert "non-empty 'tasks'" in capsys.readouterr().err


def test_a_revision_records_the_whole_goal_not_just_the_last_change(tmp_path):
    drafted = tmp_path / "drafted.json"
    drafted.write_text(json.dumps({**json.loads((EXAMPLES / "case1.json").read_text()),
                                   "goal_text": "Build a snow game."}))
    plan, text = cli.base_plan(drafted, "Add a README.")
    assert plan.tasks == load_plan(EXAMPLES / "case1.json").tasks
    assert text == "Build a snow game.\n\nRevision: Add a README."
    # A hand-written plan has no goal text: the revision is the whole goal given.
    assert cli.base_plan(EXAMPLES / "case1.json", "Add a README.")[1] == "Add a README."
    # A loop milestone stands alone: earlier goal text is not chained onto it.
    assert cli.base_plan(drafted, "Next milestone.", fresh=True)[1] == "Next milestone."


def _escalated_store(state):
    """A state dir with task 1 escalated after review rejections."""
    from seam_merge.engine.states import Event, State
    from seam_merge.store import TaskStore

    assert cli.main(["add-goal", "--state-dir", state, "--plan", str(EXAMPLES / "case1.json")]) == 0
    s = TaskStore(Path(state) / "seam.sqlite")
    s.claim("w1", "backend")
    s.transition(1, Event.START)
    while s.get(1).state is not State.NEEDS_HUMAN:
        s.transition(1, Event.SUBMIT)
        s.transition(1, Event.PICKUP)
        s.transition(1, Event.REQUEST_CHANGES, review_notes="still wrong")
    s.close()


def test_status_shows_the_rulings_that_apply(tmp_path, capsys):
    state = str(tmp_path / "s")
    _escalated_store(state)
    capsys.readouterr()
    assert cli.main(["status", "--state-dir", state]) == 0
    out = capsys.readouterr().out
    assert "ESCALATED task 1" in out
    assert "rework --task 1" in out and "cancel --task 1" in out
    assert "resolve --task 1" not in out  # it failed review: resolve does not apply


def test_rework_and_cancel_from_the_cli(tmp_path, capsys):
    state = str(tmp_path / "s")
    _escalated_store(state)
    assert cli.main(["resolve", "--state-dir", state, "--task", "1"]) == 1
    assert "no approving review" in capsys.readouterr().err
    with pytest.raises(SystemExit):  # --notes is required for rework
        cli.main(["rework", "--state-dir", state, "--task", "1"])
    assert cli.main(["rework", "--state-dir", state, "--task", "1", "--notes", "hint"]) == 0
    assert "in_progress" in capsys.readouterr().out
    assert cli.main(["cancel", "--state-dir", state, "--task", "2"]) == 0
    assert "cancelled: task 2" in capsys.readouterr().out


def test_writers_are_refused_while_another_holds_the_state_dir(tmp_path, capsys):
    from seam_merge.store.lock import writer_lock

    state = tmp_path / "s"
    _escalated_store(str(state))
    with writer_lock(state, "run"):
        assert cli.main(["cancel", "--state-dir", str(state), "--task", "1"]) == 1
        assert "StoreBusy" in capsys.readouterr().err
        assert cli.main(["add-goal", "--state-dir", str(state), "--goal", "g2",
                         "--plan", str(EXAMPLES / "case2.json")]) == 1
        assert cli.main(["status", "--state-dir", str(state)]) == 0  # readers are fine
        assert "writing now: run, pid" in capsys.readouterr().out


def test_amend_from_the_cli_and_status_shows_the_link(tmp_path, capsys):
    state = str(tmp_path / "s")
    assert cli.main(["add-goal", "--state-dir", state, "--plan", str(EXAMPLES / "case1.json")]) == 0
    old = load_plan(EXAMPLES / "case1.json").goal
    capsys.readouterr()
    args = ["amend", "--state-dir", state, "--from-goal", old, "--goal", "v2",
            "--plan", str(EXAMPLES / "case2.json")]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert f"amends {old!r}" in out and "cancelled: task 1, task 2" in out
    assert cli.main(["status", "--state-dir", state]) == 0
    assert f"goal 'v2' amends {old!r}" in capsys.readouterr().out
    assert cli.main(args) == 1  # v2 is loaded now: a clean error, nothing changes


def test_run_refuses_a_red_target_before_loading_or_spending(tmp_path, monkeypatch, capsys):
    """The baseline suite runs first: a target that can't pass (here: the image lacks
    the tool) stops the run before the plan is loaded or the proxy starts."""
    from seam_merge.sandbox.base import RunResult

    class NoToolSandbox:
        def __init__(self, *a, **kw):
            pass

        def run(self, cmd, workdir, timeout):
            return RunResult(127, "sh: 1: go: not found")

    def no_proxy(*a, **kw):
        raise AssertionError("the proxy must not start for a red target")

    monkeypatch.setattr(cli, "preflight", lambda args, repo, box: "ANTHROPIC_API_KEY")
    monkeypatch.setattr(cli, "DockerSandbox", NoToolSandbox)
    monkeypatch.setattr(cli, "CredentialProxyContainer", no_proxy)
    repo = make_repo(tmp_path, {"a.py": ""})
    state = tmp_path / "s"
    code = cli.main(["run", "--repo", str(repo), "--state-dir", str(state),
                     "--plan", str(EXAMPLES / "case1.json"), "--suite-cmd", "go test ./..."])
    assert code == 1
    err = capsys.readouterr().err
    assert "BaselineFailed" in err and "could not run in the sandbox" in err
    assert cli.main(["status", "--state-dir", str(state)]) == 0
    assert "no tasks" in capsys.readouterr().out  # the plan was never loaded


def test_rereview_from_the_cli_only_after_an_environment_failure(tmp_path, capsys):
    state = str(tmp_path / "s")
    _escalated_store(state)  # escalated by review rejections, not the environment
    assert cli.main(["rereview", "--state-dir", state, "--task", "1"]) == 1
    assert "nothing to re-review" in capsys.readouterr().err


def test_run_author_prefers_the_flag_then_git_config(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = cli.GitRepo(make_repo(tmp_path, {"a.py": ""}))
    args = cli.parser().parse_args(
        ["run", "--repo", str(repo.path), "--author", "Ada <ada@example.com>"])
    assert str(cli.run_author(args, repo)) == "Ada <ada@example.com>"
    args.author = None
    assert cli.run_author(args, repo) is None  # SEAM authors when nobody is configured
    git(repo.path, "config", "user.name", "Bo")
    git(repo.path, "config", "user.email", "bo@example.com")
    assert str(cli.run_author(args, repo)) == "Bo <bo@example.com>"


def test_run_rejects_a_malformed_author(capsys):
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["run", "--repo", ".", "--author", "no email"])
    assert "author" in capsys.readouterr().err


def test_version_is_the_installed_package_version(capsys):
    import tomllib

    with open(Path(__file__).parent.parent / "pyproject.toml", "rb") as f:
        expected = tomllib.load(f)["project"]["version"]
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["--version"])
    assert capsys.readouterr().out.strip() == f"seam-merge {expected}"


def test_status_and_inspect_show_what_a_worker_set_aside(tmp_path, capsys):
    import json as _json

    from seam_merge.engine.states import Event
    from seam_merge.store import TaskStore

    state = str(tmp_path / "s")
    assert cli.main(["add-goal", "--state-dir", state, "--plan", str(EXAMPLES / "case1.json")]) == 0
    s = TaskStore(Path(state) / "seam.sqlite")
    s.claim("w1", "backend")
    s.transition(1, Event.START)
    s.transition(1, Event.SUBMIT, proposals=_json.dumps(["Fix X in y.py\nbecause Z"]))
    s.close()
    capsys.readouterr()
    assert cli.main(["status", "--state-dir", state]) == 0
    assert "PROPOSED follow-ups" in (out := capsys.readouterr().out)
    assert "task 1: Fix X in y.py" in out
    assert cli.main(["inspect", "--state-dir", state, "--task", "1"]) == 0
    assert "1. Fix X in y.py\n   because Z" in capsys.readouterr().out


# -- empty repositories ---------------------------------------------------------------

def _empty_repo(tmp_path):
    repo = tmp_path / "empty"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    return repo


def test_run_on_an_empty_repo_says_exactly_what_to_do(tmp_path, monkeypatch, capsys):
    """Before: the target-checked-out advice (clone and detach) is impossible for a
    branch with no commits, and `rev-parse main^{commit}` failed further on."""
    for k in cli.AUTH_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-not-used")
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/true")
    repo = _empty_repo(tmp_path)
    assert cli.main(["run", "--repo", str(repo), "--state-dir", str(tmp_path / "s")]) == 1
    err = capsys.readouterr().err
    assert "'main' has no commits yet" in err
    assert f"git -C {repo} commit --allow-empty -m 'initial commit' && " \
           f"git -C {repo} checkout --detach" in err


def test_planning_snapshot_of_an_empty_repo_is_an_empty_tree(tmp_path):
    repo = cli.GitRepo(_empty_repo(tmp_path))
    dest = tmp_path / "snap"
    dest.mkdir()
    assert cli.snapshot(repo, "main", dest) is False and list(dest.iterdir()) == []
    git(repo.path, "commit", "-q", "--allow-empty", "-m", "init")
    assert cli.snapshot(repo, "main", dest) is True and list(dest.iterdir()) == []


def _state_with_proposals(tmp_path, proposals):
    import json as _json

    from seam_merge.engine.states import Event
    from seam_merge.store import TaskStore

    state = str(tmp_path / "s")
    assert cli.main(["add-goal", "--state-dir", state, "--plan", str(EXAMPLES / "case1.json")]) == 0
    s = TaskStore(Path(state) / "seam.sqlite")
    s.claim("w1", "backend")
    s.transition(1, Event.START)
    s.transition(1, Event.SUBMIT, proposals=_json.dumps(proposals))
    s.close()
    return state


def test_proposals_become_a_draft_goal_labelled_as_agent_written(tmp_path, capsys):
    state = _state_with_proposals(tmp_path, ["_DeferredLine.__str__ returns None", "Second"])
    capsys.readouterr()
    assert cli.main(["proposals", "--state-dir", state]) == 0
    goal = capsys.readouterr().out
    assert goal.startswith("Fix the following problems, found by SEAM workers")
    assert "not verified: check it against the code" in goal
    assert "### From task 1 (submitted)" in goal
    assert "_DeferredLine.__str__ returns None" in goal and "Second" in goal


def test_proposals_written_to_a_file_never_overwrite(tmp_path, capsys):
    state = _state_with_proposals(tmp_path, ["X"])
    out = tmp_path / "goal.txt"
    assert cli.main(["proposals", "--state-dir", state, "--out", str(out)]) == 0
    assert "### From task 1" in out.read_text()
    assert "read and edit it" in capsys.readouterr().out
    assert cli.main(["proposals", "--state-dir", state, "--out", str(out)]) == 1
    assert "exists" in capsys.readouterr().err


def test_no_proposals_says_so(tmp_path, capsys):
    state = str(tmp_path / "s")
    assert cli.main(["add-goal", "--state-dir", state, "--plan", str(EXAMPLES / "case1.json")]) == 0
    capsys.readouterr()
    assert cli.main(["proposals", "--state-dir", state]) == 0
    assert capsys.readouterr().out.strip() == "no proposals recorded"


def test_plan_may_revise_its_base_in_place(tmp_path, capsys, monkeypatch):
    """--base and --out naming the same file is a revision in place, not a clash: it
    gets past the existing-file check (here it stops later, at the credential)."""
    for k in cli.AUTH_ENV:
        monkeypatch.delenv(k, raising=False)
    repo = make_repo(tmp_path, {"a.py": ""})
    plan = tmp_path / "p.json"
    plan.write_text((EXAMPLES / "case1.json").read_text())
    assert cli.main(["plan", "--repo", str(repo), "--goal", "g", "--base", str(plan),
                     "--out", str(plan), "--state-dir", str(tmp_path / "s")]) == 1
    err = capsys.readouterr().err
    assert "exists" not in err and "CLAUDE_CODE_OAUTH_TOKEN" in err


def test_write_plan_in_place_keeps_the_previous_version(tmp_path):
    out = tmp_path / "test3.json"
    out.write_text("old")
    kept = cli.write_plan(out, "new", in_place=True)
    assert kept == tmp_path / "test3.prev.json" and kept.read_text() == "old"
    assert out.read_text() == "new"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["test3.json", "test3.prev.json"]
    assert cli.write_plan(tmp_path / "fresh.json", "x") is None  # a new plan: no copy


def test_status_offers_and_the_cli_takes_allowed_tests(tmp_path, capsys):
    """The gate refused a rewritten test: status names `rereview --allow-test`, and the
    ruling sends the branch back to review with the test allowed."""
    from seam_merge.engine.usage import RunRecord, Usage
    from seam_merge.reviewer.gate import REWROTE_TESTS
    from seam_merge.store import TaskStore

    state = str(tmp_path / "s")
    _escalated_store(state)
    s = TaskStore(Path(state) / "seam.sqlite")
    scope = s.get(1).spec.file_scope[0]
    s.record_run(RunRecord(1, "gate", "gate", "reject", 0.0, Usage(), f"{REWROTE_TESTS}:"))
    s.close()
    capsys.readouterr()
    assert cli.main(["status", "--state-dir", state]) == 0
    assert "rereview --task 1 --allow-test" in capsys.readouterr().out
    test_id = f"{scope}::test_x"
    assert cli.main(["rereview", "--state-dir", state, "--task", "1",
                     "--allow-test", test_id]) == 0
    s = TaskStore(Path(state) / "seam.sqlite")
    assert s.get(1).state.value == "submitted" and test_id in s.get(1).spec.may_change_tests
    s.close()
