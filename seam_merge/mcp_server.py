"""SEAM as an MCP server (stdio): drive SEAM from Claude Code, Claude Desktop, or any
MCP client, including remotely through the client's own remote access.

    seam-mcp --state-dir ~/seam-demo/x-state --repo ~/seam-demo/x \
        [--max-budget-usd 5]

What a client can do is fixed when the server starts, not by the client: one state
dir, the repos it may plan or run on (`--repo`, repeatable), and the most a single run
or plan may spend (`--max-budget-usd`). A client, or a prompt injected into one,
cannot point SEAM at other paths or start an uncapped run.

Tools: environment, status, inspect, the human rulings (resolve, rework, rereview,
cancel), clarify (clarify, show_decisions, answer_decisions), plans (draft, list,
save, show), amend (change a goal's direction), run, the background jobs (list_jobs,
and job for one job's log), evaluate, and the build loop (loop_start, loop). `run`,
`clarify`, `draft_plan`, `evaluate` and the loop start `seam` (the CLI) as a
background process and return at once; `run` takes the state dir's writer lock itself,
so this server never writes task state concurrently with it (the single-writer
condition for sqlite). Everything else goes through `cli.main`, so it gets the same
checks, locking, and messages as the command line.

Protocol: MCP over stdio, newline-delimited JSON-RPC 2.0, tools only. Stdlib only, as
SEAM has no runtime dependencies. stdout carries protocol messages ONLY; logs go to
stderr.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import platform
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from seam_merge import __version__, cli
from seam_merge.coordinator import loop as loop_
from seam_merge.coordinator.clarify import (
    ClarifyError,
    decision_from_dict,
    load_decisions,
)
from seam_merge.coordinator.lead import plan_from_dict
from seam_merge.engine.errors import SeamError
from seam_merge.engine.merge import MERGE_STYLES
from seam_merge.store.lock import active_writer

SERVER_NAME = "seam"
SERVER_VERSION = __version__
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")  # newest first
# Jobs run the installed package by module name (`-I`: no cwd or PYTHON* env on the
# import path), so they work from a pip/pipx install as well as from a checkout.
CLI_MODULE = "seam_merge.cli"
# `-u`: unbuffered, so a job's log is written as it happens (streamed live by seam-ui)
# and stdout and stderr land in the order they were produced.
CLI = ["-I", "-u", "-m", CLI_MODULE]
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class ToolError(SeamError):
    """A tool call that cannot be carried out; reported to the client as an error
    result (not a protocol error), so the model sees the reason."""


@dataclass
class Config:
    """What the server allows, fixed at launch."""

    state_dir: Path
    repos: tuple[Path, ...]
    max_budget_usd: float = 5.0
    runtime: str | None = None  # container engine for plan/run jobs (None: seam's default)
    unsafe_host: bool = False  # plan/run jobs run on the host, no container (UNSAFE)
    allow_loop_auto: bool = False  # a client may start `seam loop --auto` (unmeasured)
    worker_network: bool = False  # run/loop workers get the internet (doc §16; UNSAFE)

    def sandbox_args(self) -> list[str]:
        """The sandbox flags every plan/run job gets: fixed here, never by a client."""
        if self.unsafe_host:
            return ["--unsafe-host"]
        return ["--runtime", self.runtime] if self.runtime else []

    def worker_args(self) -> list[str]:
        """Flags for jobs whose workers write code (run, loop start): fixed at launch,
        never by a client."""
        return ["--worker-network"] if self.worker_network else []

    @property
    def plans(self) -> Path:
        return self.state_dir / "plans"

    @property
    def jobs(self) -> Path:
        return self.state_dir / "jobs"

    @property
    def decisions(self) -> Path:
        return self.state_dir / "decisions"

    @property
    def research(self) -> Path:
        return self.state_dir / "research"


@dataclass
class Tool:
    name: str
    description: str
    schema: dict
    handler: Callable[[Config, dict], str]
    read_only: bool = False
    destructive: bool = False
    extra: dict = field(default_factory=dict)

    def listing(self, cfg: Config | None = None) -> dict:
        """The tool as `tools/list` shows it. With `cfg`, a `repo` argument lists the
        repos this server allows as its `enum`, so a client can offer a choice."""
        schema = self.schema
        if cfg is not None and "repo" in schema.get("properties", {}):
            props = dict(schema["properties"])
            props["repo"] = {**props["repo"], "enum": [str(r) for r in cfg.repos]}
            schema = {**schema, "properties": props}
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": {"type": "object", "additionalProperties": False, **schema},
            "annotations": {"readOnlyHint": self.read_only,
                            "destructiveHint": self.destructive,
                            "openWorldHint": False},
        }


# -- tool handlers ---------------------------------------------------------------

def _cli(cfg: Config, *argv: str) -> str:
    """Run one `seam` subcommand in-process, returning its output; a failure
    becomes a ToolError carrying the CLI's own message."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main([argv[0], "--state-dir", str(cfg.state_dir), *argv[1:]])
        except SystemExit as e:  # argparse rejected the arguments
            code = e.code if isinstance(e.code, int) else 2
    if code != 0:
        raise ToolError((err.getvalue() or out.getvalue()).strip() or f"exit {code}")
    return out.getvalue().strip()


def _task(args: dict) -> str:
    task = args.get("task")
    if not isinstance(task, int) or isinstance(task, bool) or task < 1:
        raise ToolError("task must be a positive integer task id")
    return str(task)


def _notes(args: dict) -> str:
    notes = args.get("notes", "")
    if not isinstance(notes, str):
        raise ToolError("notes must be a string")
    return notes


def status(cfg: Config, args: dict) -> str:
    return _cli(cfg, "status")


def inspect(cfg: Config, args: dict) -> str:
    return _cli(cfg, "inspect", "--task", _task(args))


def worker_log(cfg: Config, args: dict) -> str:
    return _cli(cfg, "logs", "--task", _task(args), *(["--all"] if args.get("all") else []))


def resolve(cfg: Config, args: dict) -> str:
    return _cli(cfg, "resolve", "--task", _task(args), "--notes", _notes(args))


def rework(cfg: Config, args: dict) -> str:
    return _cli(cfg, "rework", "--task", _task(args), "--notes", _notes(args),
                *_allow_tests(args))


def _allow_tests(args: dict) -> list[str]:
    """`allow_tests` (test ids, a list or one per line) as --allow-test flags."""
    tests = args.get("allow_tests", [])
    if isinstance(tests, str):
        tests = tests.replace(",", "\n").splitlines()
    if not isinstance(tests, list) or not all(isinstance(t, str) for t in tests):
        raise ToolError("allow_tests must be test ids (path::name)")
    return [a for t in tests if t.strip() for a in ("--allow-test", t.strip())]


def rereview(cfg: Config, args: dict) -> str:
    return _cli(cfg, "rereview", "--task", _task(args), "--notes", _notes(args),
                *_allow_tests(args))


def cancel(cfg: Config, args: dict) -> str:
    return _cli(cfg, "cancel", "--task", _task(args), "--notes", _notes(args))


def _name(args: dict, key: str = "name") -> str:
    name = args.get(key)
    if not isinstance(name, str) or not _NAME.match(name):
        raise ToolError(f"{key} must be 1-64 letters, digits, '.', '_' or '-'")
    return name


def _plan_path(cfg: Config, name: str) -> Path:
    return cfg.plans / f"{name}.json"


def _saved_plans(cfg: Config) -> list[Path]:
    """Saved plans, newest first (dotfiles, e.g. a half-written temp file, skipped)."""
    if not cfg.plans.exists():
        return []
    plans = [p for p in cfg.plans.glob("*.json") if not p.name.startswith(".")]
    return sorted(plans, key=lambda p: p.stat().st_mtime, reverse=True)


def list_plans(cfg: Config, args: dict) -> str:
    """One line per saved plan: name, task count, when saved, and its goal."""
    lines = []
    for path in _saved_plans(cfg):
        try:
            data = json.loads(path.read_text())
            goal, n = data.get("goal", "?"), len(data.get("tasks") or [])
        except (ValueError, AttributeError):
            goal, n = "(not a valid plan file)", 0
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(path.stat().st_mtime))
        lines.append(f"{path.stem:<28} {n:>2} task(s)  {when}  goal {goal!r}")
    return "\n".join(lines) or "no saved plans (draft_plan or save_plan makes one)"


def show_plan(cfg: Config, args: dict) -> str:
    path = _plan_path(cfg, _name(args))
    if not path.exists():
        have = sorted(p.stem for p in _saved_plans(cfg))
        raise ToolError(f"no plan {path.stem!r}; saved plans: {have}")
    return path.read_text()


def save_plan(cfg: Config, args: dict) -> str:
    """Validate a plan with the same rules as a hand-written one, then save it."""
    name, plan = _name(args), args.get("plan")
    if isinstance(plan, str):
        try:
            plan = json.loads(plan)
        except ValueError as e:
            raise ToolError(f"plan is not valid JSON: {e}") from None
    checked = plan_from_dict(plan)  # PlanError (a SeamError) if invalid
    cfg.plans.mkdir(parents=True, exist_ok=True)
    _plan_path(cfg, name).write_text(json.dumps(plan, indent=2) + "\n")
    return f"saved plan {name!r}: {len(checked.tasks)} task(s) for goal {checked.goal!r}"


def amend(cfg: Config, args: dict) -> str:
    """Replace a goal with a saved plan; same rules as `seam amend`."""
    old, plan = args.get("from_goal"), _name(args, "plan")
    if not isinstance(old, str) or not old:
        raise ToolError("from_goal is required")
    path = _plan_path(cfg, plan)
    if not path.exists():
        raise ToolError(f"no saved plan {plan!r}")
    argv = ["amend", "--from-goal", old, "--plan", str(path)]
    if args.get("cancel_in_flight") is True:
        argv.append("--cancel-in-flight")
    return _cli(cfg, *argv)


def _repo(cfg: Config, args: dict) -> Path:
    """The repo a spending call acts on: one of the launch-time `--repo`s. It may be
    left out only when the server allows exactly one, which is then unambiguous."""
    raw = args.get("repo")
    if raw is None and len(cfg.repos) == 1:
        return cfg.repos[0]
    if not isinstance(raw, str):
        raise ToolError(f"repo is required: one of {[str(r) for r in cfg.repos]}")
    repo = Path(raw).expanduser().resolve()
    if repo not in cfg.repos:
        raise ToolError(f"repo {repo} is not allowed; this server allows "
                        f"{[str(r) for r in cfg.repos]} (set with --repo at launch)")
    return repo


def _budget(cfg: Config, args: dict) -> float:
    budget = args.get("budget_usd")
    if not isinstance(budget, int | float) or isinstance(budget, bool) or budget <= 0:
        raise ToolError("budget_usd is required: a positive dollar ceiling")
    if budget > cfg.max_budget_usd:
        raise ToolError(f"budget_usd {budget} exceeds this server's cap of "
                        f"${cfg.max_budget_usd:.2f} (--max-budget-usd at launch)")
    return float(budget)


def _start_job(cfg: Config, kind: str, argv: list[str], label: str = "") -> str:
    """Start `seam <argv>` detached, logging to jobs/<id>.log; return the job id.

    The job runs under `run_job` in its own process and session, which appends the
    exit code to the log itself: the server may exit or restart mid-run (a client
    that starts one server per call, a Desktop restart) and `job` still sees it end.
    Each job gets its own log: the id is its start second, with `-2`, `-3`, ... if
    another job took that second, and the file is reserved atomically (`open "x"`), so
    two jobs never share a log. The log starts with `[seam-mcp] job: <label>` (what
    the job is, e.g. `plan test3`), which `list_jobs` shows.
    """
    cfg.jobs.mkdir(parents=True, exist_ok=True)
    stamp = f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}"
    for n in range(1, 100):
        job = stamp if n == 1 else f"{stamp}-{n}"
        log_path = cfg.jobs / f"{job}.log"
        try:
            with log_path.open("x") as log:
                log.write(f"{JOB_HEADER}{label or kind}\n")
            break
        except FileExistsError:
            continue
    else:
        raise ToolError("too many jobs started in one second; try again")
    subprocess.Popen([sys.executable, "-I", "-m", "seam_merge.mcp_server", JOB_FLAG,
                      str(log_path), *CLI, *argv],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    return job


JOB_FLAG = "--run-job"
JOB_HEADER = "[seam-mcp] job: "
_JOB_EXIT = re.compile(r"\[seam-mcp\] exit (-?\d+)\s*$")
_JOB_ID = re.compile(r"-(\d{8}-\d{6})(?:-(\d+))?$")


def run_job(log_path: str, argv: list[str]) -> int:
    """Run `python <argv>` with output appended to `log_path`, then append
    `[seam-mcp] exit <code>`: the line `job` reads to report a finished job."""
    with open(log_path, "a") as log:
        code = subprocess.call([sys.executable, *argv], stdin=subprocess.DEVNULL,
                               stdout=log, stderr=subprocess.STDOUT)
        log.write(f"\n[seam-mcp] exit {code}\n")
    return code


def draft_plan(cfg: Config, args: dict) -> str:
    repo, name, budget = _repo(cfg, args), _name(args), _budget(cfg, args)
    goal = args.get("goal")
    decided = _decisions_path(cfg, _name(args, "decisions")) if "decisions" in args else None
    if decided is not None and not decided.exists():
        raise ToolError(f"no decisions {decided.stem!r}; run `clarify` first")
    if goal is not None and (not isinstance(goal, str) or not goal.strip()):
        raise ToolError("goal must be the goal in prose")
    if goal is None and decided is None:
        raise ToolError("goal is required (the goal in prose), or decisions: a name "
                        "`clarify` saved")
    out = _plan_path(cfg, name)
    if out.exists() and args.get("base") != name:
        raise ToolError(f"plan {name!r} exists; pick another name, or revise it in "
                        f"place with base={name!r}")
    cfg.plans.mkdir(parents=True, exist_ok=True)
    argv = ["plan", "--state-dir", str(cfg.state_dir), "--repo", str(repo),
            "--out", str(out), "--budget-usd", str(budget),
            "--target", _target(args), *cfg.sandbox_args()]
    if goal is not None:
        argv += ["--goal", goal]
    argv += _stack(args)
    if decided is not None:
        load_decisions(decided)  # a ClarifyError (a SeamError) now, not in the job
        argv += ["--decisions", str(decided)]
    names = args.get("research", [])
    if not isinstance(names, list):
        raise ToolError("research must be a list of saved research names")
    for n in names:
        # By name, never a path: the client stays inside the research dir.
        path = cfg.research / f"{_name({'name': n})}.md"
        if not path.exists():
            raise ToolError(f"no research {n!r}; run `research` first")
        argv += ["--research", str(path)]
    if "base" in args:
        # A saved plan by name, never a path: the client stays inside the plans dir.
        base = _plan_path(cfg, _name(args, "base"))
        if not base.exists():
            raise ToolError(f"no saved plan {base.stem!r} to revise")
        argv += ["--base", str(base)]
    if "base" in args:
        what = "in place" if args["base"] == name else f"from {args['base']}"
        label = f"plan {name} (revision {what})"
    else:
        label = f"plan {name}"
    if decided is not None:
        label += f" (to decisions {decided.stem})"
    job = _start_job(cfg, "plan", argv, label)
    return (f"started job {job}: planning (cap ${budget:.2f}). Poll `job` for progress; "
            f"when done, read it with show_plan name={name!r}, then `run` it.")


def _stack(args: dict) -> list[str]:
    """`--stack` for a job, from the optional `stack` argument (plain text)."""
    stack = args.get("stack")
    if stack is None or (isinstance(stack, str) and not stack.strip()):
        return []
    if not isinstance(stack, str):
        raise ToolError("stack must be text, e.g. 'Python 3.12; pygame 2.6'")
    return ["--stack", stack]


STACK = {"stack": {"type": "string", "description": "the target's fixed environment and "
                   "versions, e.g. 'Python 3.12; pygame 2.6' (optional)"}}


def evaluate(cfg: Config, args: dict) -> str:
    """Start `seam evaluate` on a saved plan; the report goes to the job log and to
    `<state-dir>/evaluations/<plan>.json`. Runs tests in the sandbox; no model calls."""
    repo, plan = _repo(cfg, args), _name(args, "plan")
    path = _plan_path(cfg, plan)
    if not path.exists():
        raise ToolError(f"no saved plan {plan!r}")
    out = cfg.state_dir / "evaluations" / f"{plan}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    argv = ["evaluate", "--state-dir", str(cfg.state_dir), "--repo", str(repo),
            "--plan", str(path), "--target", _target(args), "--out", str(out),
            *cfg.sandbox_args()]
    goal = args.get("goal")
    if goal is not None:
        if not isinstance(goal, str) or not goal.strip():
            raise ToolError("goal must be the goal id the plan was loaded as")
        argv += ["--goal", goal]
    job = _start_job(cfg, "evaluate", argv, f"evaluate {plan}")
    return (f"started job {job}: evaluating plan {plan!r} on {_target(args)} (acceptance "
            "tests on the merged tree; no model calls). Poll `job` for the report.")


def _loop_growth_args(cfg: Config, args: dict) -> list[str]:
    """`roadmap` (Markdown text, saved as <state-dir>/roadmap.md: one loop per state
    dir), `grow` (0-10 milestones the lead may choose itself) and `vision`, as
    `seam loop` flags. Growth without `auto` still waits for approval each milestone."""
    out: list[str] = []
    roadmap = args.get("roadmap")
    if roadmap is not None:
        if not isinstance(roadmap, str) or not roadmap.strip():
            raise ToolError("roadmap must be Markdown text with `## title` milestones")
        try:
            loop_.parse_roadmap(roadmap)
        except loop_.LoopError as e:
            raise ToolError(str(e)) from None
        path = cfg.state_dir / "roadmap.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(roadmap)
        out += ["--roadmap", str(path)]
    grow = args.get("grow")
    if grow is not None:
        if not isinstance(grow, int) or isinstance(grow, bool) or not 0 <= grow <= 10:
            raise ToolError("grow must be 0-10")
        out += ["--grow", str(grow)]
    vision = args.get("vision")
    if vision is not None:
        if not isinstance(vision, str) or not vision.strip():
            raise ToolError("vision must be non-empty text")
        out += ["--vision", vision]
    return out + _merge_style_args(args)


def _merge_style_args(args: dict) -> list[str]:
    """`merge_style` (merge or rebase) as the `--merge-style` flag; none if unset."""
    style = args.get("merge_style")
    if style is None:
        return []
    if style not in MERGE_STYLES:
        raise ToolError(f"merge_style must be one of {', '.join(MERGE_STYLES)}")
    return ["--merge-style", style]


def loop_start(cfg: Config, args: dict) -> str:
    """Start `seam loop` on a saved plan as a background job (doc §15.2)."""
    repo, budget, plan = _repo(cfg, args), _budget(cfg, args), _name(args, "plan")
    path = _plan_path(cfg, plan)
    if not path.exists():
        raise ToolError(f"no saved plan {plan!r}")
    rounds = args.get("max_rounds", 5)
    if not isinstance(rounds, int) or isinstance(rounds, bool) or not 1 <= rounds <= 10:
        raise ToolError("max_rounds must be 1-10")
    argv = ["loop", "--state-dir", str(cfg.state_dir), "--repo", str(repo), "--plan", str(path),
            "--budget-usd", str(budget), "--max-rounds", str(rounds), "--target", _target(args),
            *cfg.sandbox_args(), *cfg.worker_args(), *_loop_growth_args(cfg, args)]
    if args.get("auto") is True:
        if not cfg.allow_loop_auto:
            raise ToolError("auto is off on this server: the loop waits for your approval "
                            "each round (launch seam-mcp with --allow-loop-auto to permit it)")
        argv.append("--auto")
    job = _start_job(cfg, "loop", argv, f"loop {plan}, cap ${budget:.2f}"
                     + (" (auto)" if args.get("auto") is True else ""))
    return (f"started job {job}: the build loop on {plan!r} (cap ${budget:.2f}). Watch it "
            "with `job`; `loop` with action=status shows where it is.")


def loop(cfg: Config, args: dict) -> str:
    """The current loop: `status` (default), or `continue`, `approve`, `stop`."""
    action = args.get("action", "status")
    repo = _repo(cfg, args)
    base = ["loop", "--repo", str(repo), *cfg.sandbox_args()]
    if action == "status":
        out = _cli(cfg, *base, "--status")
        road = (cfg.state_dir / "roadmap.md").resolve()  # only one this server saved
        if road.exists() and f"roadmap {road}" in out:
            out += f"\n\n== roadmap ==\n{road.read_text()}"
        return out
    if action == "stop":
        return _cli(cfg, *base, "--stop")
    if action not in ("continue", "approve"):
        raise ToolError("action must be status, continue, approve or stop")
    writer = active_writer(cfg.state_dir)
    if writer:
        raise ToolError(f"the state dir is busy ({writer}); try again when it is free")
    argv = ["loop", "--state-dir", str(cfg.state_dir), "--repo", str(repo), *cfg.sandbox_args(),
            *_loop_growth_args(cfg, args)]
    drop = args.get("drop_test")
    if drop is not None:
        if action != "continue" or not isinstance(drop, str) or not re.fullmatch(
                r"[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+", drop):
            raise ToolError("drop_test goes with action=continue and names an earlier "
                            "round's test as key@goal")
        argv += ["--drop-test", drop, "--why", _notes(args)]
    if action == "approve":
        argv.append("--approve")
    job = _start_job(cfg, "loop", argv, f"loop {action}")
    return f"started job {job}: loop {action}. Watch it with `job`."


def _decisions_path(cfg: Config, name: str) -> Path:
    return cfg.decisions / f"{name}.json"


def clarify(cfg: Config, args: dict) -> str:
    """Start `seam clarify` in the background; the decisions are saved under `name`."""
    repo, name, budget = _repo(cfg, args), _name(args), _budget(cfg, args)
    goal = args.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        raise ToolError("goal is required: the goal in prose")
    out = _decisions_path(cfg, name)
    if out.exists():
        raise ToolError(f"decisions {name!r} exist; pick another name")
    cfg.decisions.mkdir(parents=True, exist_ok=True)
    argv = ["clarify", "--state-dir", str(cfg.state_dir), "--repo", str(repo),
            "--goal", goal, "--out", str(out), "--budget-usd", str(budget),
            "--target", _target(args), *cfg.sandbox_args(), *_stack(args)]
    job = _start_job(cfg, "clarify", argv, f"clarify {name}")
    return (f"started job {job}: clarifying (cap ${budget:.2f}). When done, read the "
            f"questions with show_decisions name={name!r}, answer them with "
            f"answer_decisions, then draft_plan with decisions={name!r}.")


def research(cfg: Config, args: dict) -> str:
    """Start `seam research` in the background; the report is saved under `name`. The
    researcher has web tools only and never sees the repository (doc §16)."""
    name, budget = _name(args), _budget(cfg, args)
    question = args.get("question")
    if not isinstance(question, str) or not question.strip():
        raise ToolError("question is required: what to find out, in prose")
    context = args.get("context", "")
    if not isinstance(context, str):
        raise ToolError("context must be text")
    out = cfg.research / f"{name}.md"
    if out.exists():
        raise ToolError(f"research {name!r} exists; pick another name")
    cfg.research.mkdir(parents=True, exist_ok=True)
    argv = ["research", "--state-dir", str(cfg.state_dir), "--question", question,
            "--out", str(out), "--budget-usd", str(budget), *cfg.sandbox_args()]
    if context.strip():
        argv += ["--context", context]
    job = _start_job(cfg, "research", argv, f"research {name}")
    return (f"started job {job}: web research (cap ${budget:.2f}). When done, read it "
            f"with show_research name={name!r}, then draft_plan with research=[{name!r}].")


def show_research(cfg: Config, args: dict) -> str:
    """A saved research report; without `name`, the names saved."""
    if "name" not in args:
        have = sorted(p.stem for p in cfg.research.glob("*.md")) if cfg.research.exists() \
            else []
        return "research: " + (", ".join(have) or "none (research makes them)")
    path = cfg.research / f"{_name(args)}.md"
    if not path.exists():
        raise ToolError(f"no research {path.stem!r}")
    return path.read_text()


def show_decisions(cfg: Config, args: dict) -> str:
    """A saved decisions file; without `name`, the names saved."""
    if "name" not in args:
        have = sorted(p.stem for p in cfg.decisions.glob("*.json")) \
            if cfg.decisions.exists() else []
        return "decisions: " + (", ".join(have) or "none (clarify makes them)")
    path = _decisions_path(cfg, _name(args))
    if not path.exists():
        raise ToolError(f"no decisions {path.stem!r}")
    return path.read_text()


def answer_decisions(cfg: Config, args: dict) -> str:
    """Set answers ({key: text or null}) in a saved decisions file, validated."""
    path = _decisions_path(cfg, _name(args))
    if not path.exists():
        raise ToolError(f"no decisions {path.stem!r}")
    answers = args.get("answers")
    if not isinstance(answers, dict):
        raise ToolError("answers must be an object: {decision key: answer or null}")
    data = json.loads(path.read_text())
    by_key = {d.get("key"): d for d in data.get("decisions", []) if isinstance(d, dict)}
    unknown = sorted(set(answers) - set(by_key))
    if unknown:
        raise ToolError(f"no such decision(s) {unknown}; keys are {sorted(by_key)}")
    for key, answer in answers.items():
        if answer is not None and not isinstance(answer, str):
            raise ToolError(f"{key}: an answer is text or null")
        by_key[key]["answer"] = answer.strip() if answer and answer.strip() else None
    try:
        for d in data["decisions"]:
            decision_from_dict(d, answered=True)
    except ClarifyError as e:
        raise ToolError(str(e)) from None
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)
    open_ = [d["key"] for d in data["decisions"] if not d.get("answer")]
    return (f"saved {len(answers)} answer(s) to {path.stem!r}"
            + (f"; still on the recommended default: {open_}" if open_ else ""))


def _probe(argv: list[str], timeout: float = 15) -> tuple[bool, str]:
    """Run a version or health command; (succeeded, its first line or the error)."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, type(e).__name__
    text = (proc.stdout or proc.stderr or "").strip()
    return proc.returncode == 0, text.splitlines()[0] if text else f"exit {proc.returncode}"


def environment(cfg: Config, args: dict) -> str:
    """Where this server's jobs will run, as `key: value` lines: versions, the sandbox
    (engine up, image present, or UNSAFE host), which credential variable is set (its
    NAME only; the value never leaves the environment), and the launch limits."""
    ok, claude = _probe(["claude", "--version"])
    lines = [
        f"seam: {__version__}",
        f"python: {platform.python_version()} on {platform.system()} {platform.machine()}",
        f"claude code: {claude if ok else 'NOT FOUND (' + claude + ')'}",
    ]
    if cfg.unsafe_host:
        lines.append("sandbox: UNSAFE host (no container: agents and tests run as you)")
    else:
        eng = cli.engine(cfg.runtime)
        up, _ = _probe([eng.exe, "info"])
        image = up and _probe([eng.exe, "image", "inspect", cli.DEFAULT_IMAGE])[0]
        state = "running" if up else f"NOT RUNNING ({eng.start_hint})"
        lines.append(f"sandbox: {eng.name}, {state}; image {cli.DEFAULT_IMAGE} "
                     + ("present" if image else "MISSING (seam image build)" if up else "unknown"))
    creds = [k for k in cli.AUTH_ENV if os.environ.get(k)]
    lines.append("credential: " + (", ".join(creds) + " set" if creds
                                   else "NONE SET (clarify, draft_plan and run will fail)"))
    lines += [f"state dir: {cfg.state_dir}",
              f"repos: {', '.join(str(r) for r in cfg.repos) or 'none'}",
              f"budget cap per call: ${cfg.max_budget_usd:.2f}"]
    return "\n".join(lines)


def _target(args: dict) -> str:
    target = args.get("target", "main")
    if not isinstance(target, str) or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$", target):
        raise ToolError("target must be a plain branch name")
    return target


def run(cfg: Config, args: dict) -> str:
    repo, budget = _repo(cfg, args), _budget(cfg, args)
    writer = active_writer(cfg.state_dir)
    if writer:
        raise ToolError(f"the state dir is busy ({writer}); poll `status` until it is free")
    argv = ["run", "--state-dir", str(cfg.state_dir), "--repo", str(repo),
            "--budget-usd", str(budget), "--target", _target(args), *cfg.sandbox_args(),
            *cfg.worker_args()]
    if "plan" in args:
        argv += ["--plan", str(_plan_path(cfg, _name(args, "plan")))]
        if not Path(argv[-1]).exists():
            raise ToolError(f"no saved plan {args['plan']!r}")
    workers = args.get("workers", 2)
    if not isinstance(workers, int) or isinstance(workers, bool) or not 1 <= workers <= 8:
        raise ToolError("workers must be 1-8")
    argv += ["--workers", str(workers), *_merge_style_args(args)]
    suite = args.get("suite_cmd")
    if suite is not None:
        if not isinstance(suite, str) or not suite.strip():
            raise ToolError("suite_cmd must be a non-empty command")
        argv += ["--suite-cmd", suite]  # runs in the sandbox, like every test run
    job = _start_job(cfg, "run", argv,
                     f"run {args.get('plan', '(resume)')} on {repo.name}, cap ${budget:.2f}")
    return (f"started job {job}: team run (cap ${budget:.2f}). Poll `status` for task "
            "states and `job` for the run's log.")


def _job_state(text: str) -> tuple[str, int | None]:
    """(state, exit code) from a job log: finished once the wrapper wrote its exit."""
    done = _JOB_EXIT.search(text)
    if not done:
        return "running", None
    code = int(done.group(1))
    return ("finished" if code == 0 else f"FAILED exit {code}"), code


_SEAM_ERROR = re.compile(r"^seam: \w+: ", re.M)


def _job_error(text: str, code: int) -> str:
    """Why a failed job failed, from its log: the CLI's own `seam: <Error>: <message>`
    (to the end of the log, as some messages carry output after them), else an
    uncaught exception's own line (the first unindented line after the last
    `Traceback`), else the last line before the exit marker, else the code."""
    body = _JOB_EXIT.sub("", text).rstrip()
    found = list(_SEAM_ERROR.finditer(body))
    if found:
        return body[found[-1].start():].strip()
    if "Traceback (most recent call last):" in body:
        after = body.rsplit("Traceback (most recent call last):", 1)[1].splitlines()
        for ln in after:
            if ln.strip() and not ln.startswith((" ", "\t")):
                return ln.strip()
    lines = [ln for ln in body.splitlines() if ln.strip() and not ln.startswith(JOB_HEADER)]
    if lines:
        return lines[-1].strip()
    return f"killed by signal {-code}" if code < 0 else f"exit {code}, no output"


def _job_order(path: Path) -> tuple[str, int]:
    """Start order from the id (`<kind>-<YYYYmmdd-HHMMSS>[-n]`), across kinds."""
    m = _JOB_ID.search(path.stem)
    return (m.group(1), int(m.group(2) or 1)) if m else ("", 0)


def list_jobs(cfg: Config, args: dict) -> str:
    """One line per background job, newest first: id, state, last output, label."""
    logs = sorted(cfg.jobs.glob("*.log"), key=_job_order, reverse=True) \
        if cfg.jobs.exists() else []
    lines = []
    for path in logs[:LIST_JOBS_MAX]:
        text = path.read_text(errors="replace")
        first = text.split("\n", 1)[0]
        label = first[len(JOB_HEADER):] if first.startswith(JOB_HEADER) else "(no label)"
        state, code = _job_state(text)
        last = time.strftime("%m-%d %H:%M", time.localtime(path.stat().st_mtime))
        lines.append(f"{path.stem:<28} {state:<14} last output {last}  {label}")
        if code:
            lines.append(f"    error: {_job_error(text, code).splitlines()[0][:200]}")
    more = len(logs) - LIST_JOBS_MAX
    if more > 0:
        lines.append(f"... and {more} older job(s)")
    return "\n".join(lines) or "no jobs yet (draft_plan and run start them)"


LIST_JOBS_MAX = 30


def job(cfg: Config, args: dict) -> str:
    if "job" not in args:
        return list_jobs(cfg, args)
    path = cfg.jobs / f"{_name(args, 'job')}.log"
    if not path.exists():
        raise ToolError(f"no job {path.stem!r}")
    text = path.read_text(errors="replace")
    state, code = _job_state(text)
    if code is not None:
        state = f"finished, exit {code}"
    else:
        state = "running (no exit recorded yet)"
    error = f"error: {_job_error(text, code)}\n\n" if code else ""
    return f"job {path.stem}: {state}\n{error}\n" + text[-6000:]


TASK = {"task": {"type": "integer", "minimum": 1, "description": "task id"}}
NOTES = {"notes": {"type": "string", "description": "your reasoning (recorded)"}}
BUDGET = {"budget_usd": {"type": "number", "exclusiveMinimum": 0,
                         "description": "dollar ceiling (required; capped by the server)"}}
REPO = {"repo": {"type": "string", "description": "path of an allowed repo clone "
                 "(may be omitted when the server allows only one)"}}
TARGET = {"target": {"type": "string", "description": "branch SEAM merges into",
                     "default": "main"}}
GROWTH = {
    "roadmap": {"type": "string", "description": "Markdown: text before the first heading "
                "is the vision; each `## title` is a milestone built, in order, once the "
                "plan is complete (re-read every milestone; resend to add milestones)"},
    "grow": {"type": "integer", "minimum": 0, "maximum": 10,
             "description": "after the roadmap, milestones the AI lead may choose itself "
                            "(each waits for approval unless auto)"},
    "vision": {"type": "string", "description": "what the product is for (for grow)"}}

ALLOW_TESTS = {"allow_tests": {"type": "array", "items": {"type": "string"},
                               "description": "test ids (path::name, as the gate names "
                               "them) the task may rewrite: your ruling that the plan "
                               "missed them"}}
MERGE_STYLE = {"merge_style": {"type": "string", "enum": list(MERGE_STYLES),
                               "description": "merge (default): a merge commit per task; "
                               "rebase: the task's commits replayed onto the target, "
                               "linear history"}}

TOOLS = [
    Tool("environment", "Where jobs run: seam, Python and Claude Code versions; the "
         "sandbox (engine running, image present, or UNSAFE host); which credential "
         "variable is set (name only); state dir, repos and budget cap.",
         {"properties": {}}, environment, read_only=True),
    Tool("status", "Task states, merge queue, cost, escalations, and the rulings that "
         "apply to each escalated task.", {"properties": {}}, status, read_only=True),
    Tool("inspect", "One task: branch, diff, every agent run with cost and notes.",
         {"properties": TASK, "required": ["task"]}, inspect, read_only=True),
    Tool("worker_log", "A task's worker transcript, readable: each file the agent read "
         "or edited, each command it ran and what came back, what it said, and the result "
         "with cost. The latest run; all=true for every run.",
         {"properties": {**TASK, "all": {"type": "boolean"}}, "required": ["task"]},
         worker_log, read_only=True),
    Tool("resolve", "Requeue an escalated task whose branch a review approved (it "
         "escalated at merge time). The full test suite still runs at merge. Refused "
         "for a branch that failed review: use rework or cancel.",
         {"properties": {**TASK, **NOTES}, "required": ["task"]}, resolve),
    Tool("rework", "Send an escalated task back to a worker with guidance; its retry "
         "budget restarts. The next run picks it up.",
         {"properties": {**TASK, "notes": {"type": "string", "minLength": 1,
                                           "description": "guidance for the worker"},
                         **ALLOW_TESTS},
          "required": ["task", "notes"]}, rework),
    Tool("rereview", "Review an escalated task's unchanged branch again: after the "
         "sandbox environment its tests could not run in has been fixed, or with "
         "allow_tests, your ruling that the plan should have let it rewrite those "
         "pre-existing tests (the gate refused them).",
         {"properties": {**TASK, **NOTES, **ALLOW_TESTS}, "required": ["task"]}, rereview),
    Tool("cancel", "Cancel a task and every task that depends on it.",
         {"properties": {**TASK, **NOTES}, "required": ["task"]}, cancel, destructive=True),
    Tool("clarify", "Before planning: ask the planner what the goal leaves open "
         "(background job; spends up to budget_usd). Saves decisions under `name`: "
         "product or preference questions with options and a recommended default, plus "
         "facts it read from the repo. Answer with answer_decisions, then draft_plan "
         "with decisions=name.",
         {"properties": {**REPO, "goal": {"type": "string"},
                         "name": {"type": "string", "description": "decisions name"},
                         **STACK, **BUDGET, **TARGET},
          "required": ["goal", "name", "budget_usd"]}, clarify),
    Tool("show_decisions", "Read saved decisions (questions, options, recommended "
         "default, current answer); without `name`, list them.",
         {"properties": {"name": {"type": "string"}}}, show_decisions, read_only=True),
    Tool("answer_decisions", "Answer saved decisions: `answers` maps a decision key to "
         "an option or your own words (null: back to the recommended default).",
         {"properties": {"name": {"type": "string"},
                         "answers": {"type": "object"}},
          "required": ["name", "answers"]}, answer_decisions),
    Tool("draft_plan", "Start the LLM planner on a goal (background job; spends up to "
         "budget_usd). The plan is saved under `name` for review before any run. With "
         "`base`, it revises that saved plan instead of starting over: `goal` says what "
         "to add or change, and every task removed, changed or added is reported. "
         "With base equal to name, the plan is revised in place and its previous "
         "version is kept as `<name>.prev`. With `decisions` (a name `clarify` saved), "
         "it plans to those answers; `goal` is then optional.",
         {"properties": {**REPO, "goal": {"type": "string"},
                         "decisions": {"type": "string",
                                       "description": "saved decisions to plan to"},
                         "name": {"type": "string", "description": "plan name"},
                         "base": {"type": "string",
                                  "description": "a saved plan to revise (optional)"},
                         "research": {"type": "array", "items": {"type": "string"},
                                      "description": "saved research reports to plan with"},
                         **STACK, **BUDGET, **TARGET},
          "required": ["name", "budget_usd"]}, draft_plan),
    Tool("research", "Research a question on the web before planning (background job; "
         "spends up to budget_usd). The researcher has web search and fetch only and "
         "never sees the repository. The report (findings, options, versions, licenses, "
         "sources; unverified) is saved under `name`; give it to draft_plan as research.",
         {"properties": {"question": {"type": "string"},
                         "context": {"type": "string",
                                     "description": "what the product is (no code is shared)"},
                         "name": {"type": "string", "description": "report name"},
                         **BUDGET},
          "required": ["question", "name", "budget_usd"]}, research),
    Tool("show_research", "Read a saved research report; without `name`, list them.",
         {"properties": {"name": {"type": "string"}}}, show_research, read_only=True),
    Tool("evaluate", "Judge a saved plan on the merged target (background job; runs "
         "tests in the sandbox, no model calls): each merged task's acceptance test, and "
         "the gaps: broken, not done, unchecked, untested, workers' proposals; whether "
         "the plan is complete, and the next revision goal.",
         {"properties": {**REPO, "plan": {"type": "string", "description": "saved plan name"},
                         "goal": {"type": "string",
                                  "description": "goal id it was loaded as (default: "
                                                 "the plan's)"}, **TARGET},
          "required": ["plan"]}, evaluate),
    Tool("loop_start", "Start the build loop on a saved plan (background job; spends up "
         "to budget_usd over all rounds): run, evaluate on the merged tree, revise the plan "
         "from the gaps, wait for approval, repeat. Escalations pause it.",
         {"properties": {**REPO, "plan": {"type": "string", "description": "saved plan name"},
                         **BUDGET, **TARGET,
                         "max_rounds": {"type": "integer", "minimum": 1, "maximum": 10},
                         "auto": {"type": "boolean", "description": "skip approval "
                                  "(unmeasured; only if the server allows it)"},
                         **GROWTH, **MERGE_STYLE},
          "required": ["plan", "budget_usd"]}, loop_start),
    Tool("loop", "The build loop: action=status (default) shows the round, phase and "
         "why it waits; continue (after ruling on escalations, or a finished loop with "
         "roadmap milestones left), approve (the pending revised plan) and stop. "
         "continue/approve may replace the roadmap or raise grow.",
         {"properties": {**REPO, "action": {"type": "string",
                                            "enum": ["status", "continue", "approve", "stop"]},
                         **GROWTH, **MERGE_STYLE,
                         "drop_test": {"type": "string", "description": "with continue: your "
                                       "ruling that an earlier round's acceptance test "
                                       "(key@goal) is wrong; it stops running"},
                         "notes": {"type": "string", "description": "with drop_test: why"}}},
         loop),
    Tool("amend", "Change direction: replace goal `from_goal` with a saved plan. "
         "Cancels the old goal's unstarted tasks (and, with cancel_in_flight, its started "
         "ones); merged work stays. The old goal's spend counts toward the new budget.",
         {"properties": {"from_goal": {"type": "string"},
                         "plan": {"type": "string", "description": "saved plan name"},
                         "cancel_in_flight": {"type": "boolean", "default": False}},
          "required": ["from_goal", "plan"]}, amend, destructive=True),
    Tool("save_plan", "Validate and save a plan (JSON object with goal and tasks), "
         "e.g. an edited draft.",
         {"properties": {"name": {"type": "string"},
                         "plan": {"type": ["object", "string"]}},
          "required": ["name", "plan"]}, save_plan),
    Tool("list_plans", "List saved plans, newest first: name, task count, when saved, "
         "and goal. A `<name>.prev` is the version before an in-place revision.",
         {"properties": {}}, list_plans, read_only=True),
    Tool("show_plan", "Read a saved plan.", {"properties": {"name": {"type": "string"}},
                                              "required": ["name"]},
         show_plan, read_only=True),
    Tool("run", "Start a team run (background job; spends up to budget_usd and runs "
         "agents in the sandbox). With `plan`, loads that saved plan first; without, "
         "resumes the unfinished tasks.",
         {"properties": {**REPO, **BUDGET, **TARGET,
                         "plan": {"type": "string", "description": "saved plan name"},
                         "workers": {"type": "integer", "minimum": 1, "maximum": 8},
                         **MERGE_STYLE,
                         "suite_cmd": {"type": "string",
                                       "description": "the FULL test suite command"}},
          "required": ["budget_usd"]}, run),
    Tool("list_jobs", "List background jobs (clarify, draft_plan, run, evaluate), newest "
         "first: id, "
         "state (running, finished, FAILED exit N), time of last output, and what the "
         "job is; a failed job's error follows on its own line.",
         {"properties": {}}, list_jobs, read_only=True),
    Tool("job", "A background job's status and log tail; without `job`, list jobs.",
         {"properties": {"job": {"type": "string"}}}, job, read_only=True),
]
_BY_NAME = {t.name: t for t in TOOLS}


# -- protocol --------------------------------------------------------------------

def handle(cfg: Config, msg: dict) -> dict | None:
    """Answer one JSON-RPC message; None for notifications (no reply)."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _error(None, -32600, "invalid request")
    mid, method = msg.get("id"), msg.get("method")
    if "id" not in msg:
        return None  # a notification, e.g. notifications/initialized
    params = msg.get("params") or {}
    if method == "initialize":
        asked = params.get("protocolVersion")
        version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return _result(mid, {"protocolVersion": version,
                             "capabilities": {"tools": {"listChanged": False}},
                             "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                             "instructions": INSTRUCTIONS})
    if method == "ping":
        return _result(mid, {})
    if method == "tools/list":
        return _result(mid, {"tools": [t.listing(cfg) for t in TOOLS]})
    if method == "tools/call":
        tool = _BY_NAME.get(params.get("name"))
        if tool is None:
            return _error(mid, -32602, f"unknown tool {params.get('name')!r}")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return _error(mid, -32602, "arguments must be an object")
        try:
            text, failed = tool.handler(cfg, args), False
        except SeamError as e:
            text, failed = f"{type(e).__name__}: {e}", True
        except Exception as e:  # a bug must not kill the server; report it
            text, failed = f"internal error: {type(e).__name__}: {e}", True
        return _result(mid, {"content": [{"type": "text", "text": text or "(no output)"}],
                             "isError": failed})
    return _error(mid, -32601, f"method not found: {method}")


INSTRUCTIONS = (
    "SEAM runs a team of coding agents on one repo and merges their work only after an "
    "independent review and the full test suite. Use `status` first. Escalated tasks "
    "(needs_human) wait for a human ruling: confirm with the user before resolve, "
    "rework or cancel, and before draft_plan or run, which spend money.")


def _result(mid, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def serve(cfg: Config, stdin=sys.stdin, stdout=sys.stdout) -> None:
    """Read JSON-RPC messages line by line until stdin closes."""
    for line in stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = _error(None, -32700, "parse error")
        else:
            reply = handle(cfg, msg)
        if reply is not None:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == [JOB_FLAG]:  # internal: a background job started by `_start_job`
        return run_job(argv[1], argv[2:])
    p = argparse.ArgumentParser(prog="seam-mcp", description=__doc__.splitlines()[0])
    p.add_argument("--state-dir", required=True,
                   type=lambda s: Path(s).expanduser().resolve())
    p.add_argument("--repo", action="append", default=[],
                   type=lambda s: Path(s).expanduser().resolve(),
                   help="a repo clone the client may plan or run on (repeatable)")
    p.add_argument("--max-budget-usd", type=float, default=5.0,
                   help="the most one run or plan may spend")
    p.add_argument("--runtime", choices=sorted(cli.ENGINES),
                   help="container engine for plan/run jobs")
    p.add_argument("--unsafe-host", action="store_true",
                   help="UNSAFE: plan/run jobs run agents and tests on this machine, "
                        "with no container")
    p.add_argument("--allow-loop-auto", action="store_true",
                   help="let a client start `seam loop --auto` (no approval between "
                        "rounds; unmeasured)")
    p.add_argument("--worker-network", action="store_true",
                   help="UNSAFE: run/loop workers can reach the internet and use web "
                        "search and fetch (doc §16)")
    a = p.parse_args(argv)
    cfg = Config(a.state_dir, tuple(a.repo), a.max_budget_usd, a.runtime, a.unsafe_host,
                 a.allow_loop_auto, a.worker_network)
    print(f"seam-mcp: state dir {cfg.state_dir}, repos {[str(r) for r in cfg.repos]}, "
          f"cap ${cfg.max_budget_usd:.2f}", file=sys.stderr)
    if cfg.unsafe_host:
        print(cli.UNSAFE_HOST_WARNING, file=sys.stderr)
    if cfg.worker_network:
        print(cli.WORKER_NETWORK_WARNING, file=sys.stderr)
    serve(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
