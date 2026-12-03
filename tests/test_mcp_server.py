"""The MCP server (seam_merge/mcp_server.py): protocol, tools, and the limits fixed at launch.
No model calls: background jobs are started with a fake Popen."""

import io
import json
import os
from pathlib import Path

import pytest

from seam_merge import mcp_server as M
from seam_merge.store.lock import writer_lock
from tests.test_cli import _escalated_store

EXAMPLES = Path(__file__).parent.parent / "examples" / "greeter"


@pytest.fixture
def cfg(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    return M.Config(state_dir=tmp_path / "state", repos=(repo.resolve(),), max_budget_usd=3)


def call(cfg, _tool, **args):
    reply = M.handle(cfg, {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                           "params": {"name": _tool, "arguments": args}})
    result = reply["result"]
    return result["content"][0]["text"], result["isError"]


class FakePopen:
    started: list[list[str]] = []

    def __init__(self, argv, **kw):
        FakePopen.started.append(argv)
        self.kw = kw

    def wait(self):
        return 0


@pytest.fixture
def fake_jobs(monkeypatch):
    """The `seam_merge.cli ...` part of each job started (after the `run_job` wrapper)."""
    FakePopen.started = []
    monkeypatch.setattr(M.subprocess, "Popen", FakePopen)

    class Started(list):
        def __getitem__(self, i):
            argv = FakePopen.started[i]
            assert argv[1:5] == ["-I", "-m", "seam_merge.mcp_server", M.JOB_FLAG]  # the wrapper
            return argv[argv.index(M.CLI_MODULE):]

        def __eq__(self, other):
            return FakePopen.started == other

        def __len__(self):
            return len(FakePopen.started)

    return Started()


# -- protocol ----------------------------------------------------------------------

def test_initialize_negotiates_the_protocol_version(cfg):
    for asked, got in (("2025-03-26", "2025-03-26"), ("1999-01-01", M.PROTOCOL_VERSIONS[0])):
        r = M.handle(cfg, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                           "params": {"protocolVersion": asked}})["result"]
        assert r["protocolVersion"] == got
        assert r["capabilities"] == {"tools": {"listChanged": False}}
        assert r["serverInfo"]["name"] == "seam"


def test_notifications_get_no_reply_and_unknown_methods_an_error(cfg):
    assert M.handle(cfg, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    err = M.handle(cfg, {"jsonrpc": "2.0", "id": 2, "method": "resources/list"})["error"]
    assert err["code"] == -32601
    assert M.handle(cfg, {"id": 3, "method": "ping"})["error"]["code"] == -32600


def test_tools_are_listed_with_schemas_and_hints(cfg):
    tools = M.handle(cfg, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    by = {t["name"]: t for t in tools}
    assert set(by) == {"environment", "status", "inspect", "worker_log", "resolve", "rework",
                       "rereview",
                       "cancel", "amend",
                       "draft_plan", "list_plans", "list_jobs", "clarify",
                       "show_decisions", "answer_decisions", "evaluate", "loop_start", "loop",
                       "save_plan", "show_plan", "run", "job", "research", "show_research"}
    assert by["status"]["annotations"]["readOnlyHint"] is True
    assert by["list_plans"]["annotations"]["readOnlyHint"] is True
    assert by["cancel"]["annotations"]["destructiveHint"] is True
    assert "budget_usd" in by["run"]["inputSchema"]["required"]
    assert by["rework"]["inputSchema"]["required"] == ["task", "notes"]


def test_serve_speaks_newline_delimited_json_rpc(cfg):
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ]
    stdin = io.StringIO("\n".join(json.dumps(m) for m in lines) + "\n\nnot json\n")
    stdout = io.StringIO()
    M.serve(cfg, stdin, stdout)
    replies = [json.loads(x) for x in stdout.getvalue().splitlines()]
    assert [r.get("id") for r in replies] == [1, 2, None]
    assert replies[2]["error"]["code"] == -32700


def test_a_bug_in_a_tool_is_an_error_result_not_a_crash(cfg, monkeypatch):
    monkeypatch.setattr(M._BY_NAME["status"], "handler", lambda c, a: 1 / 0)
    text, failed = call(cfg, "status")
    assert failed and "ZeroDivisionError" in text


# -- reading and ruling --------------------------------------------------------------

def test_status_inspect_and_rulings_go_through_the_cli(cfg):
    _escalated_store(str(cfg.state_dir))
    text, failed = call(cfg, "status")
    assert not failed and "ESCALATED task 1" in text
    assert not call(cfg, "inspect", task=1)[1]

    text, failed = call(cfg, "resolve", task=1)  # it failed review
    assert failed and "no approving review" in text
    text, failed = call(cfg, "rework", task=1, notes="try the parser")
    assert not failed and "in_progress" in text
    text, failed = call(cfg, "cancel", task=2, notes="not needed")
    assert not failed and "cancelled: task 2" in text


def test_bad_task_ids_are_refused(cfg):
    for bad in (0, -1, "1", True, None):
        assert call(cfg, "inspect", task=bad)[1]


def test_rulings_wait_for_a_running_team(cfg):
    _escalated_store(str(cfg.state_dir))
    with writer_lock(cfg.state_dir, "run"):
        text, failed = call(cfg, "cancel", task=1)
    assert failed and "StoreBusy" in text


# -- plans -------------------------------------------------------------------------

def test_save_and_show_plan_validate_like_hand_written_plans(cfg):
    plan = json.loads((EXAMPLES / "case1.json").read_text())
    text, failed = call(cfg, "save_plan", name="p1", plan=plan)
    assert not failed and "2 task(s)" in text
    assert json.loads(call(cfg, "show_plan", name="p1")[0]) == plan
    assert not call(cfg, "save_plan", name="p2", plan=json.dumps(plan))[1]  # string too

    text, failed = call(cfg, "save_plan", name="bad", plan={"goal": "g", "tasks": []})
    assert failed and "PlanError" in text
    text, failed = call(cfg, "show_plan", name="nope")
    assert failed and "['p1', 'p2']" in text


@pytest.mark.parametrize("name", ["../escape", "a/b", "", ".hidden", "x" * 65])
def test_plan_names_cannot_escape_the_plans_dir(cfg, name):
    plan = json.loads((EXAMPLES / "case1.json").read_text())
    assert call(cfg, "save_plan", name=name, plan=plan)[1]
    assert not (cfg.state_dir / "escape.json").exists()


# -- spending: repos, budgets, and background jobs ---------------------------------

def test_spending_tools_need_an_allowed_repo_and_a_capped_budget(cfg, fake_jobs):
    repo = str(cfg.repos[0])
    cases = [
        ({"repo": "/etc", "budget_usd": 1}, "not allowed"),
        ({"repo": repo}, "budget_usd is required"),
        ({"repo": repo, "budget_usd": 0}, "budget_usd is required"),
        ({"repo": repo, "budget_usd": True}, "budget_usd is required"),
        ({"repo": repo, "budget_usd": 3.5}, "exceeds this server's cap"),
        ({"repo": repo, "budget_usd": 1, "workers": 50}, "workers must be"),
        ({"repo": repo, "budget_usd": 1, "target": "-x"}, "plain branch"),
        ({"repo": repo, "budget_usd": 1, "plan": "missing"}, "no saved plan"),
    ]
    for args, why in cases:
        text, failed = call(cfg, "run", **args)
        assert failed and why in text, (args, text)
    text, failed = call(cfg, "draft_plan", repo=repo, goal="g", name="n", budget_usd=9)
    assert failed and "cap" in text
    assert fake_jobs == []  # nothing was started


def test_run_starts_a_background_cli_run(cfg, fake_jobs):
    call(cfg, "save_plan", name="p1", plan=json.loads((EXAMPLES / "case1.json").read_text()))
    text, failed = call(cfg, "run", repo=str(cfg.repos[0]), budget_usd=2, plan="p1",
                        workers=1, suite_cmd="pytest -q")
    assert not failed and "started job run-" in text
    argv = fake_jobs[0]
    assert argv[0] == M.CLI_MODULE and argv[1] == "run"
    flags = dict(zip(argv[2::2], argv[3::2], strict=False))
    assert flags["--budget-usd"] == "2.0" and flags["--repo"] == str(cfg.repos[0])
    assert flags["--plan"] == str(cfg.plans / "p1.json")
    assert flags["--state-dir"] == str(cfg.state_dir) and flags["--workers"] == "1"


def test_run_is_refused_while_another_writer_holds_the_state_dir(cfg, fake_jobs):
    with writer_lock(cfg.state_dir, "run"):
        text, failed = call(cfg, "run", repo=str(cfg.repos[0]), budget_usd=1)
    assert failed and "busy" in text and fake_jobs == []


def test_draft_plan_starts_the_planner_into_the_plans_dir(cfg, fake_jobs):
    text, failed = call(cfg, "draft_plan", repo=str(cfg.repos[0]), goal="add x",
                        name="d1", budget_usd=0.5)
    assert not failed and "show_plan" in text
    flags = dict(zip(fake_jobs[0][2::2], fake_jobs[0][3::2], strict=False))
    assert fake_jobs[0][1] == "plan" and flags["--out"] == str(cfg.plans / "d1.json")
    assert flags["--goal"] == "add x" and flags["--budget-usd"] == "0.5"


def test_draft_plan_revises_a_saved_plan_by_name_only(cfg, fake_jobs):
    call(cfg, "save_plan", name="p1", plan=json.loads((EXAMPLES / "case1.json").read_text()))
    text, failed = call(cfg, "draft_plan", repo=str(cfg.repos[0]), goal="add docs",
                        name="p2", base="p1", budget_usd=0.5)
    assert not failed
    flags = dict(zip(fake_jobs[0][2::2], fake_jobs[0][3::2], strict=False))
    assert flags["--base"] == str(cfg.plans / "p1.json")
    for base, why in [("ghost", "no saved plan"), ("../p1", "must be")]:
        text, failed = call(cfg, "draft_plan", repo=str(cfg.repos[0]), goal="g",
                            name="p3", base=base, budget_usd=0.5)
        assert failed and why in text, (base, text)
    assert len(fake_jobs) == 1  # the refused ones started nothing


def test_job_reports_progress_and_exit(cfg):
    assert call(cfg, "job")[0].startswith("no jobs yet")
    cfg.jobs.mkdir(parents=True)
    (cfg.jobs / "run-1.log").write_text("running 2 worker(s)\n")
    assert "running" in call(cfg, "job", job="run-1")[0]
    (cfg.jobs / "run-1.log").write_text("spent $0.10\n\n[seam-mcp] exit 0\n")
    assert "finished, exit 0" in call(cfg, "job", job="run-1")[0]
    assert call(cfg, "job", job="../x")[1]


def test_a_real_background_job_logs_its_exit(cfg):
    """No fake: a real (instant) `seam status` process, to check the log plumbing."""
    import time

    job = M._start_job(cfg, "status", ["status", "--state-dir", str(cfg.state_dir)])
    deadline = time.time() + 30
    while time.time() < deadline:
        text = call(cfg, "job", job=job)[0]
        if "finished" in text:
            break
        time.sleep(0.1)
    assert "finished, exit 0" in text and "no tasks" in text


def test_amend_tool_uses_a_saved_plan(cfg):
    case1 = json.loads((EXAMPLES / "case1.json").read_text())
    case2 = json.loads((EXAMPLES / "case2.json").read_text())
    call(cfg, "save_plan", name="v1", plan=case1)
    call(cfg, "save_plan", name="v2", plan={**case2, "goal": "v2"})
    assert M.cli.main(["add-goal", "--state-dir", str(cfg.state_dir),
                       "--plan", str(cfg.plans / "v1.json")]) == 0
    text, failed = call(cfg, "amend", from_goal=case1["goal"], plan="missing")
    assert failed and "no saved plan" in text
    text, failed = call(cfg, "amend", from_goal=case1["goal"], plan="v2")
    assert not failed and "amends" in text and "cancelled: task 1, task 2" in text


def test_a_job_logs_its_exit_even_after_the_server_is_gone(cfg):
    """The exit line is written by the job's own process, not by the server: here
    the job is started by a process that exits at once (as a server does when a
    client starts one per call), and the log still records how the job ended."""
    import subprocess
    import sys
    import time

    starter = (f"from seam_merge import mcp_server as M; import pathlib; "
               f"cfg = M.Config(pathlib.Path({str(cfg.state_dir)!r}), (), 1.0); "
               f"print(M._start_job(cfg, 'status', "
               f"['status', '--state-dir', {str(cfg.state_dir)!r}]))")
    job = subprocess.run([sys.executable, "-c", starter], cwd=Path(M.__file__).parent,
                         capture_output=True, text=True, check=True).stdout.strip()
    log = cfg.jobs / f"{job}.log"
    deadline = time.time() + 30
    while time.time() < deadline and "[seam-mcp] exit" not in (
            log.read_text() if log.exists() else ""):
        time.sleep(0.1)
    assert log.read_text().rstrip().endswith("[seam-mcp] exit 0")


def test_run_job_appends_output_and_the_exit_code(tmp_path):
    log = tmp_path / "j.log"
    log.write_text("earlier\n")
    assert M.run_job(str(log), ["-c", "print('hi'); raise SystemExit(3)"]) == 3
    assert log.read_text() == "earlier\nhi\n\n[seam-mcp] exit 3\n"


def test_sandbox_mode_is_fixed_at_launch_not_by_the_client(cfg, fake_jobs):
    """A client (or a prompt injected into one) cannot downgrade the sandbox: an
    `unsafe_host` argument is ignored; only the server's launch flags count."""
    call(cfg, "run", repo=str(cfg.repos[0]), budget_usd=1, unsafe_host=True)
    assert "--unsafe-host" not in fake_jobs[0] and "--runtime" not in fake_jobs[0]
    podman = M.Config(cfg.state_dir, cfg.repos, 3, runtime="podman")
    call(podman, "draft_plan", repo=str(cfg.repos[0]), goal="g", name="n1", budget_usd=1)
    assert fake_jobs[1][fake_jobs[1].index("--runtime") + 1] == "podman"
    host = M.Config(cfg.state_dir, cfg.repos, 3, unsafe_host=True)
    call(host, "run", repo=str(cfg.repos[0]), budget_usd=1)
    assert "--unsafe-host" in fake_jobs[2] and "--runtime" not in fake_jobs[2]


def test_repo_defaults_to_the_only_allowed_one_and_is_listed_as_a_choice(cfg, fake_jobs):
    text, failed = call(cfg, "run", budget_usd=1)  # no repo: the server allows one
    assert not failed, text
    flags = dict(zip(fake_jobs[0][2::2], fake_jobs[0][3::2], strict=False))
    assert flags["--repo"] == str(cfg.repos[0])
    tools = M.handle(cfg, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    run_schema = next(t for t in tools if t["name"] == "run")["inputSchema"]
    assert run_schema["properties"]["repo"]["enum"] == [str(cfg.repos[0])]
    assert "repo" not in run_schema["required"]


def test_repo_is_required_when_the_server_allows_several(tmp_path, fake_jobs):
    a, b = tmp_path / "a", tmp_path / "b"
    two = M.Config(tmp_path / "s", (a, b), 3)
    text, failed = call(two, "draft_plan", goal="g", name="n", budget_usd=1)
    assert failed and "repo is required" in text and str(b) in text
    assert fake_jobs == []


def test_draft_plan_revises_a_plan_in_place_only_with_itself_as_base(cfg, fake_jobs):
    call(cfg, "save_plan", name="t3", plan=json.loads((EXAMPLES / "case1.json").read_text()))
    text, failed = call(cfg, "draft_plan", goal="g", name="t3", budget_usd=1)
    assert failed and "exists" in text and "base='t3'" in text
    text, failed = call(cfg, "draft_plan", goal="drop shout", name="t3", base="t3",
                        budget_usd=1)
    assert not failed, text
    flags = dict(zip(fake_jobs[0][2::2], fake_jobs[0][3::2], strict=False))
    assert flags["--base"] == flags["--out"] == str(cfg.plans / "t3.json")


def test_list_plans_shows_saved_plans_newest_first(cfg):
    assert call(cfg, "list_plans")[0].startswith("no saved plans")
    plan = json.loads((EXAMPLES / "case1.json").read_text())
    call(cfg, "save_plan", name="older", plan=plan)
    call(cfg, "save_plan", name="newer", plan=plan)
    os.utime(cfg.plans / "older.json", (1, 1))  # make the order certain
    (cfg.plans / ".newer.json.tmp").write_text("half")  # a temp file is not a plan
    (cfg.plans / "broken.json").write_text("{")
    text, failed = call(cfg, "list_plans")
    assert not failed
    names = [line.split()[0] for line in text.splitlines()]
    assert names[-1] == "older" and set(names) == {"older", "newer", "broken"}
    assert "2 task(s)" in text and plan["goal"] in text and "not a valid plan" in text


def test_jobs_started_in_the_same_second_get_their_own_logs(cfg, fake_jobs, monkeypatch):
    monkeypatch.setattr(M.time, "strftime", lambda fmt: "20261129-120000")
    ids = [M._start_job(cfg, "plan", ["plan"]) for _ in range(3)]
    assert ids == ["plan-20261129-120000", "plan-20261129-120000-2", "plan-20261129-120000-3"]
    logs = [FakePopen.started[i][FakePopen.started[i].index(M.JOB_FLAG) + 1] for i in range(3)]
    assert len(set(logs)) == 3 and all(Path(p).exists() for p in logs)


def test_list_jobs_says_what_each_job_is_and_how_it_ended(cfg, fake_jobs, monkeypatch):
    call(cfg, "save_plan", name="c1", plan=json.loads((EXAMPLES / "case1.json").read_text()))
    stamps = iter(["20261129-100000", "20261129-110000", "20261129-120000"])
    monkeypatch.setattr(M.time, "strftime",
                        lambda fmt, *a: next(stamps) if fmt == "%Y%m%d-%H%M%S" else "t")
    plan_job = call(cfg, "draft_plan", goal="g", name="d1", budget_usd=1)[0].split()[2][:-1]
    rev_job = call(cfg, "draft_plan", goal="g", name="c1", base="c1", budget_usd=1)[0] \
        .split()[2][:-1]
    run_job = call(cfg, "run", plan="c1", budget_usd=1)[0].split()[2][:-1]
    (cfg.jobs / f"{plan_job}.log").write_text(
        (cfg.jobs / f"{plan_job}.log").read_text() + "boom\n\n[seam-mcp] exit 1\n")
    (cfg.jobs / f"{rev_job}.log").write_text(
        (cfg.jobs / f"{rev_job}.log").read_text() + "wrote\n\n[seam-mcp] exit 0\n")
    text, failed = call(cfg, "list_jobs")
    assert not failed
    lines = text.splitlines()
    assert [ln.split()[0] for ln in lines if not ln.startswith(" ")] == \
        [run_job, rev_job, plan_job]  # newest first
    assert "running" in lines[0] and "run c1 on repo, cap $1.00" in lines[0]
    assert "finished" in lines[1] and "plan c1 (revision in place)" in lines[1]
    assert "FAILED exit 1" in lines[2] and lines[2].endswith("plan d1")
    assert lines[3] == "    error: boom"  # the failed job's reason, on its own line
    assert call(cfg, "job")[0] == text  # `job` without an id lists the same
    assert call(cfg, "job", job=plan_job)[0].startswith(
        f"job {plan_job}: finished, exit 1\nerror: boom\n")


RACING = {"decisions": [
    {"key": "dimension", "question": "2D or 3D?", "options": ["2D", "3D"],
     "recommended": "2D", "why": "simpler"},
    {"key": "network", "question": "Offline or online?", "options": ["offline", "online"],
     "recommended": "offline", "why": "no server"}], "findings": []}


def _saved_decisions(cfg, name="race"):
    from seam_merge.coordinator.clarify import clarification_from_dict, decisions_to_json
    cfg.decisions.mkdir(parents=True, exist_ok=True)
    path = cfg.decisions / f"{name}.json"
    path.write_text(decisions_to_json(clarification_from_dict(RACING), "make a racing game"))
    return path


def test_clarify_starts_a_job_that_writes_into_the_decisions_dir(cfg, fake_jobs):
    text, failed = call(cfg, "clarify", goal="make a racing game", name="race", budget_usd=1)
    assert not failed and "show_decisions" in text
    flags = dict(zip(fake_jobs[0][2::2], fake_jobs[0][3::2], strict=False))
    assert fake_jobs[0][1] == "clarify" and flags["--out"] == str(cfg.decisions / "race.json")
    assert flags["--goal"] == "make a racing game" and flags["--budget-usd"] == "1.0"
    _saved_decisions(cfg)
    text, failed = call(cfg, "clarify", goal="g", name="race", budget_usd=1)
    assert failed and "exist" in text
    assert call(cfg, "clarify", goal="g", name="x", budget_usd=99)[1]  # over the cap


def test_decisions_are_shown_answered_and_validated(cfg):
    assert call(cfg, "show_decisions")[0].startswith("decisions: none")
    _saved_decisions(cfg)
    assert call(cfg, "show_decisions")[0] == "decisions: race"
    text, failed = call(cfg, "answer_decisions", name="race", answers={"dimension": "3D"})
    assert not failed and "still on the recommended default: ['network']" in text
    data = json.loads(call(cfg, "show_decisions", name="race")[0])
    assert [d["answer"] for d in data["decisions"]] == ["3D", None]
    call(cfg, "answer_decisions", name="race", answers={"dimension": None})
    data = json.loads(call(cfg, "show_decisions", name="race")[0])
    assert data["decisions"][0]["answer"] is None
    for bad, why in [({"speed": "fast"}, "no such decision"), ({"dimension": 3}, "text or null")]:
        text, failed = call(cfg, "answer_decisions", name="race", answers=bad)
        assert failed and why in text, text
    assert call(cfg, "answer_decisions", name="nope", answers={})[1]


def test_draft_plan_plans_to_saved_decisions(cfg, fake_jobs):
    path = _saved_decisions(cfg)
    text, failed = call(cfg, "draft_plan", name="race_plan", decisions="race", budget_usd=1)
    assert not failed, text
    argv = fake_jobs[0]
    assert argv[argv.index("--decisions") + 1] == str(path) and "--goal" not in argv
    assert call(cfg, "draft_plan", name="p2", decisions="missing", budget_usd=1)[1]
    text, failed = call(cfg, "draft_plan", name="p3", budget_usd=1)
    assert failed and "goal is required" in text
    path.write_text("{")  # a broken file fails now, not inside the job
    text, failed = call(cfg, "draft_plan", name="p4", decisions="race", budget_usd=1)
    assert failed and "ClarifyError" in text and len(fake_jobs) == 1


def test_environment_reports_where_jobs_run_without_the_credential(cfg, monkeypatch):
    def fake_run(argv, **kw):
        out = {"claude": "2.1.332 (Claude Code)", "info": "ok"}.get(
            argv[0] if argv[0] == "claude" else argv[1], "")
        code = 1 if argv[1:3] == ["image", "inspect"] else 0
        return M.subprocess.CompletedProcess(argv, code, out, "no such image")
    monkeypatch.setattr(M.subprocess, "run", fake_run)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-secret-value")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("SEAM_CONTAINER_RUNTIME", raising=False)
    text, failed = call(cfg, "environment")
    assert not failed
    info = dict(line.split(": ", 1) for line in text.splitlines())
    assert info["seam"] == M.__version__ and info["claude code"] == "2.1.332 (Claude Code)"
    assert info["sandbox"].startswith("docker, running; image seam-sandbox MISSING")
    assert info["credential"] == "CLAUDE_CODE_OAUTH_TOKEN set"
    assert "sk-secret-value" not in text
    assert info["budget cap per call"] == "$3.00"
    host = M.Config(cfg.state_dir, cfg.repos, 3, unsafe_host=True)
    assert "sandbox: UNSAFE host" in call(host, "environment")[0]


def test_environment_says_what_is_missing(cfg, monkeypatch):
    def missing(argv, **kw):
        raise FileNotFoundError(argv[0])
    monkeypatch.setattr(M.subprocess, "run", missing)
    for k in M.cli.AUTH_ENV:
        monkeypatch.delenv(k, raising=False)
    text = call(cfg, "environment")[0]
    assert "claude code: NOT FOUND (FileNotFoundError)" in text
    assert "NOT RUNNING" in text and "credential: NONE SET" in text


def test_stack_is_passed_to_clarify_and_draft_plan_jobs(cfg, fake_jobs):
    call(cfg, "clarify", goal="g", name="r", budget_usd=1, stack="Python 3.12; pygame 2.6")
    argv = fake_jobs[0]
    assert argv[argv.index("--stack") + 1] == "Python 3.12; pygame 2.6"
    call(cfg, "draft_plan", goal="g", name="p", budget_usd=1, stack="Node 22")
    assert fake_jobs[1][fake_jobs[1].index("--stack") + 1] == "Node 22"
    call(cfg, "draft_plan", goal="g", name="p2", budget_usd=1, stack="  ")
    assert "--stack" not in fake_jobs[2]
    assert call(cfg, "draft_plan", goal="g", name="p3", budget_usd=1, stack=["x"])[1]


@pytest.mark.parametrize("log, code, why", [
    ("planning...\nseam: PreflightError: docker not reachable: is it running?\n", 1,
     "seam: PreflightError: docker not reachable: is it running?"),
    ("seam: BaselineFailed: the full suite fails\n--- suite output ---\nE  boom\n", 1,
     "seam: BaselineFailed: the full suite fails\n--- suite output ---\nE  boom"),
    ("Traceback (most recent call last):\n  File x\nKeyError: 'tasks'\n", 1, "KeyError: 'tasks'"),
    # stdout printed after the traceback (a buffered stream): still the exception
    ("Traceback (most recent call last):\n  File x\n    y\n    ~~^^\nKeyError: 'target'\n\n"
     "== loop round 1: evaluate\n", 1, "KeyError: 'target'"),
    ("", -9, "killed by signal 9"),
])
def test_a_failed_jobs_error_is_found_in_its_log(log, code, why):
    text = f"{M.JOB_HEADER}plan p\n{log}\n[seam-mcp] exit {code}\n"
    assert M._job_error(text, code) == why


def test_evaluate_starts_a_job_on_a_saved_plan(cfg, fake_jobs):
    assert call(cfg, "evaluate", plan="missing")[1]
    call(cfg, "save_plan", name="c1", plan=json.loads((EXAMPLES / "case1.json").read_text()))
    text, failed = call(cfg, "evaluate", plan="c1", goal="v1")
    assert not failed and "no model calls" in text
    argv = fake_jobs[0]
    flags = dict(zip(argv[2::2], argv[3::2], strict=False))
    assert argv[1] == "evaluate" and flags["--plan"] == str(cfg.plans / "c1.json")
    assert flags["--out"] == str(cfg.state_dir / "evaluations" / "c1.json")
    assert flags["--goal"] == "v1" and flags["--repo"] == str(cfg.repos[0])
    assert "evaluate c1" in (cfg.jobs / f"{text.split()[2][:-1]}.log").read_text()


def test_loop_start_runs_a_capped_job_and_auto_needs_the_server_to_allow_it(cfg, fake_jobs):
    call(cfg, "save_plan", name="c1", plan=json.loads((EXAMPLES / "case1.json").read_text()))
    text, failed = call(cfg, "loop_start", plan="c1", budget_usd=2, max_rounds=3)
    assert not failed, text
    argv = fake_jobs[0]
    flags = dict(zip(argv[2::2], argv[3::2], strict=False))
    assert argv[1] == "loop" and flags["--plan"] == str(cfg.plans / "c1.json")
    assert flags["--budget-usd"] == "2.0" and flags["--max-rounds"] == "3"
    assert "--auto" not in argv
    assert call(cfg, "loop_start", plan="c1", budget_usd=50)[1]  # over the server's cap
    text, failed = call(cfg, "loop_start", plan="c1", budget_usd=1, auto=True)
    assert failed and "--allow-loop-auto" in text and len(fake_jobs) == 1
    allowing = M.Config(cfg.state_dir, cfg.repos, 3, allow_loop_auto=True)
    assert not call(allowing, "loop_start", plan="c1", budget_usd=1, auto=True)[1]
    assert "--auto" in fake_jobs[1]


def test_loop_actions(cfg, fake_jobs):
    text, failed = call(cfg, "loop")  # status, with no loop yet
    assert failed and "no loop" in text
    assert call(cfg, "loop", action="dance")[1]
    text, failed = call(cfg, "loop", action="approve")
    assert not failed and "--approve" in fake_jobs[0]
    with writer_lock(cfg.state_dir, "run"):
        assert "busy" in call(cfg, "loop", action="continue")[0]


def test_loop_roadmap_and_grow_are_saved_and_passed_on(cfg, fake_jobs):
    """The roadmap arrives as text (a client names no host path); growth without
    auto still waits for approval, so it needs no launch flag."""
    call(cfg, "save_plan", name="c1", plan=json.loads((EXAMPLES / "case1.json").read_text()))
    text, failed = call(cfg, "loop_start", plan="c1", budget_usd=2, grow=2,
                        roadmap="Kart game.\n## Track\nlaps\n", vision="karts")
    assert not failed, text
    argv = fake_jobs[0]
    flags = dict(zip(argv[2::2], argv[3::2], strict=False))
    assert flags["--roadmap"] == str(cfg.state_dir / "roadmap.md")
    assert (cfg.state_dir / "roadmap.md").read_text().startswith("Kart game.")
    assert flags["--grow"] == "2" and flags["--vision"] == "karts" and "--auto" not in argv
    assert "no milestone" in call(cfg, "loop_start", plan="c1", budget_usd=1,
                                  roadmap="no headings")[0]
    assert call(cfg, "loop_start", plan="c1", budget_usd=1, grow=11)[1]
    assert call(cfg, "loop_start", plan="c1", budget_usd=1, grow=True)[1]
    text, failed = call(cfg, "loop", action="continue", roadmap="## Track\n## Boost\n")
    assert not failed and "--roadmap" in fake_jobs[-1]
    assert "Boost" in (cfg.state_dir / "roadmap.md").read_text()


def test_loop_status_shows_the_servers_roadmap_for_editing(cfg, fake_jobs):
    """seam-ui's "Add milestones…" prefills from this: only the server's own
    roadmap.md is shown, never another file a CLI user named."""
    road = (cfg.state_dir / "roadmap.md").resolve()
    road.parent.mkdir(parents=True, exist_ok=True)
    road.write_text("Vision.\n## Track\nlaps\n")
    from seam_merge.coordinator import loop as L
    s = L.LoopState(plan="p.json", goal="g", budget_usd=1, roadmap=str(road), phase=L.DONE,
                    settings={"unsafe_host": "--unsafe-host" in cfg.sandbox_args()})
    s.save(cfg.state_dir / "loop.json")
    text, failed = call(cfg, "loop")
    assert not failed, text
    assert text.endswith("== roadmap ==\nVision.\n## Track\nlaps\n")
    s.roadmap = "/elsewhere/road.md"
    s.save(cfg.state_dir / "loop.json")
    assert "== roadmap ==" not in call(cfg, "loop")[0]


def test_loop_continue_can_drop_an_earlier_rounds_test(cfg, fake_jobs):
    text, failed = call(cfg, "loop", action="continue", drop_test="server@g9", notes="bad")
    assert not failed, text
    argv = fake_jobs[-1]
    assert argv[argv.index("--drop-test") + 1] == "server@g9"
    assert argv[argv.index("--why") + 1] == "bad"
    assert call(cfg, "loop", action="approve", drop_test="server@g9")[1]  # continue only
    assert call(cfg, "loop", action="continue", drop_test="--stop")[1]  # key@goal only


def test_research_is_saved_by_name_and_plans_take_it_by_name_only(cfg, fake_jobs):
    text, failed = call(cfg, "research", question="Which 3D library?", name="engines",
                        budget_usd=0.5)
    assert not failed, text
    argv = fake_jobs[-1]
    assert argv[1] == "research" and argv[argv.index("--out") + 1].endswith("research/engines.md")
    assert "--repo" not in argv  # the researcher never gets the repository
    assert call(cfg, "draft_plan", goal="g", name="p", budget_usd=1,
                research=["engines"])[1]  # not written yet
    (cfg.state_dir / "research").mkdir(exist_ok=True)
    (cfg.state_dir / "research" / "engines.md").write_text("# r")
    assert call(cfg, "show_research", name="engines")[0] == "# r"
    assert "engines" in call(cfg, "show_research")[0]
    text, failed = call(cfg, "draft_plan", goal="g", name="p", budget_usd=1, research=["engines"])
    assert not failed, text
    assert fake_jobs[-1][fake_jobs[-1].index("--research") + 1].endswith("research/engines.md")
    assert call(cfg, "draft_plan", goal="g", name="p2", budget_usd=1,
                research=["../plans/x"])[1]  # never a path


def test_worker_network_is_fixed_at_launch_and_reaches_only_runs_and_loops(cfg, fake_jobs):
    """Like --unsafe-host: a client can never turn it on; only the launch can."""
    text, failed = call(cfg, "run", budget_usd=1, worker_network=True)
    assert "--worker-network" not in fake_jobs[-1]  # a client's argument is ignored
    opened = M.Config(cfg.state_dir, cfg.repos, 3, worker_network=True)
    assert not call(opened, "run", budget_usd=1)[1]
    assert "--worker-network" in fake_jobs[-1]
    assert not call(opened, "draft_plan", goal="g", name="p", budget_usd=1)[1]
    assert "--worker-network" not in fake_jobs[-1]  # the planner never gets it
    tools = M.handle(cfg, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    assert not any("worker_network" in t["inputSchema"].get("properties", {}) for t in tools)


def test_merge_style_reaches_runs_and_loops_and_only_its_two_values(cfg, fake_jobs):
    assert not call(cfg, "run", budget_usd=1, merge_style="rebase")[1]
    assert fake_jobs[-1][fake_jobs[-1].index("--merge-style") + 1] == "rebase"
    assert not call(cfg, "run", budget_usd=1)[1]
    assert "--merge-style" not in fake_jobs[-1]  # the CLI's default: merge
    text, failed = call(cfg, "run", budget_usd=1, merge_style="squash")
    assert failed and "merge_style" in text


def test_rereview_and_rework_pass_allowed_tests_as_flags(cfg, monkeypatch):
    seen = []
    monkeypatch.setattr(M, "_cli", lambda cfg, *argv: seen.append(argv) or "ok")
    assert not call(cfg, "rereview", task=5, allow_tests=["t.py::a", "t.py::b"])[1]
    assert seen[-1][-4:] == ("--allow-test", "t.py::a", "--allow-test", "t.py::b")
    assert not call(cfg, "rework", task=5, notes="n", allow_tests="t.py::a\nt.py::b")[1]
    assert seen[-1][-4:] == ("--allow-test", "t.py::a", "--allow-test", "t.py::b")
    assert call(cfg, "rereview", task=5, allow_tests=[3])[1]
