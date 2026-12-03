"""SEAM entrypoint: clarify | plan | add-goal | amend | run | evaluate | status | inspect |
resolve | rework | rereview | cancel.

The only place that prints or exits; everything below raises typed exceptions.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from seam_merge import __version__
from seam_merge.coordinator import escalation
from seam_merge.coordinator import loop as loop_
from seam_merge.coordinator.claims import check_acceptance, check_claims, unprobed_claims
from seam_merge.coordinator.clarify import (
    decided_goal,
    decisions_record,
    decisions_to_json,
    load_decisions,
    parse_stack,
    with_stack,
)
from seam_merge.coordinator.evaluate import BLOCKING, Evaluation, TaskProgress, evaluate
from seam_merge.coordinator.lead import Budget, Lead, Plan, PlanError, goal_budget, load_plan
from seam_merge.coordinator.plan_checks import check_test_cmds, plan_changes
from seam_merge.coordinator.revision import TrimmedBase, trim_base
from seam_merge.deps import VENDOR_TYPE, pin_vendor, verify
from seam_merge.engine.errors import SeamError
from seam_merge.engine.git import GitRepo, Identity
from seam_merge.engine.merge import MERGE_STYLES, MergeEngine
from seam_merge.engine.orchestrator import Orchestrator
from seam_merge.engine.scope import scopes_overlap
from seam_merge.engine.states import TERMINAL, State
from seam_merge.engine.usage import format_usage, totals_by_role
from seam_merge.planners.claude_code import (
    ClaudeCodeClarifier,
    ClaudeCodePlanner,
    ClaudeCodeResearcher,
    plan_to_json,
    research_cost,
)
from seam_merge.reviewer.claude_code import ClaudeCodeReviewer
from seam_merge.reviewer.gate import DEFAULT_PROBE_CMD, ReviewGate
from seam_merge.sandbox.docker import (
    DEFAULT_IMAGE,
    ENGINE_ENV,
    ENGINES,
    CredentialProxyContainer,
    DockerSandbox,
    build_image,
    engine,
)
from seam_merge.sandbox.host import WARNING as UNSAFE_HOST_WARNING
from seam_merge.sandbox.host import HostCredentialProxy, HostSandbox
from seam_merge.sandbox.proxy import CREDENTIAL_KINDS
from seam_merge.store import TaskStore
from seam_merge.store.lock import active_writer, writer_lock
from seam_merge.workers.claude_code import ClaudeCodeWorker
from seam_merge.workers.transcript import render, task_logs
from seam_merge.workers.vendor import VendorWorker

AUTH_ENV = tuple(CREDENTIAL_KINDS)  # the real one goes only to the credential proxy

_PROXY_PROBE = """python3 - <<'EOF'
import socket, time, urllib.request
for _ in range(50):
    try:
        urllib.request.urlopen('{health}', timeout=2).read(); print('proxy ok'); break
    except OSError:
        time.sleep(0.2)
try:
    socket.create_connection(('1.1.1.1', 443), 3); print('egress open')
except OSError:
    print('egress blocked')
EOF"""


DEFAULT_SUITE_CMD = "python -m pytest -q"
STACK_HELP = ("the target's fixed environment and versions, e.g. 'Python 3.12; pygame 2.6' "
              "(items split on newlines, ';' or ', '); not asked about, planned to")


class PreflightError(SeamError):
    """The environment can't run a team; raised before any tokens are spent."""


def _store(state_dir: Path) -> TaskStore:
    state_dir.mkdir(parents=True, exist_ok=True)
    return TaskStore(state_dir / "seam.sqlite")


def cmd_add_goal(args: argparse.Namespace) -> None:
    with writer_lock(args.state_dir, "add-goal"):
        _add_goal(args)


def _add_goal(args: argparse.Namespace) -> None:
    plan = load_plan(args.plan)
    store = _store(args.state_dir)
    created = Lead(store, args.goal or plan.goal, Budget(0)).submit_plan(plan)
    for key, t in created.items():
        print(f"task {t.id:>3}  {key:<20} {t.spec.type:<9} scope={list(t.spec.file_scope)}")


def cmd_amend(args: argparse.Namespace) -> None:
    """Replace a goal with a new plan (a change of direction); see `Lead.amend`."""
    plan = load_plan(args.plan)
    with writer_lock(args.state_dir, "amend"):
        store = _store(args.state_dir)
        cancelled, created = Lead(store, args.goal or plan.goal, Budget(0)).amend(
            args.from_goal, plan, cancel_in_flight=args.cancel_in_flight)
    kept = [t.id for t in store.list() if t.spec.goal_id == args.from_goal
            and t.state not in TERMINAL]
    print(f"goal {args.goal or plan.goal!r} amends {args.from_goal!r}")
    print("cancelled: " + (", ".join(f"task {t.id}" for t in cancelled) or "none"))
    if kept:
        print(f"kept in flight (they finish first; their files stay reserved): {kept}")
    for key, t in created.items():
        print(f"task {t.id:>3}  {key:<20} {t.spec.type:<9} scope={list(t.spec.file_scope)}")


def select_credential() -> str:
    """The one credential env var the proxy will hold. Exactly one must be set, so
    which account pays is never ambiguous."""
    present = [k for k in AUTH_ENV if os.environ.get(k)]
    if not present:
        raise PreflightError(f"workers need one of {AUTH_ENV} in the environment "
                             "(e.g. `claude setup-token`, then export CLAUDE_CODE_OAUTH_TOKEN)")
    if len(present) > 1:
        raise PreflightError(f"both {present} are set; unset one so it is clear which "
                             "account the workers use")
    return present[0]


def preflight(args: argparse.Namespace, repo: GitRepo,
              sandbox: DockerSandbox | HostSandbox) -> str:
    """Check everything a run needs before any tokens are spent; return the credential."""
    credential = select_credential()
    if shutil.which("claude") is None:
        raise PreflightError("the reviewer needs the `claude` CLI on PATH")
    if not repo.has_commit(args.target):
        raise PreflightError(
            f"{args.target!r} has no commits yet (an empty repository?). Every task "
            f"branches from a commit and SEAM moves {args.target!r} only from a known "
            "one, so it needs a first commit. Make one and free the branch: "
            f"git -C {args.repo} commit --allow-empty -m 'initial commit' && "
            f"git -C {args.repo} checkout --detach")
    if repo.checked_out_in(args.target):
        raise PreflightError(
            f"{args.target!r} is checked out in {repo.checked_out_in(args.target)}; SEAM "
            "moves that branch, so run it on a dedicated clone "
            f"(git clone {args.repo} <dir>; git -C <dir> checkout --detach)")
    preflight_sandbox(args, sandbox)
    return credential


def container_box(args: argparse.Namespace, **kw) -> DockerSandbox:
    """A container sandbox on `args.runtime`'s engine, as the host user where the
    engine needs that to write the work dir (`Engine.user_args`)."""
    eng = engine(args.runtime)
    return DockerSandbox(args.image, docker=eng.exe, **eng.user_args(), **kw)


def sandbox_for(args: argparse.Namespace, env_values: dict[str, str] | None = None,
                **container_kw) -> DockerSandbox | HostSandbox:
    """Where agents and tests run: a container (the default; invariant 10), or with
    `--unsafe-host` the host itself, which ignores the container-only options
    (network, read-only mounts) because it has nothing to enforce them with."""
    if args.unsafe_host:
        return HostSandbox(args.state_dir / "tmp" / "host-home", env_values)
    return container_box(args, env_values=env_values, **container_kw)


def proxy_for(args: argparse.Namespace,
              credential: str) -> CredentialProxyContainer | HostCredentialProxy:
    """The credential proxy (doc §10): a container, or a 127.0.0.1 host process in
    `--unsafe-host` mode. Either way it is the only process given the credential.
    With `--worker-network` its network is the open one (doc §16)."""
    if args.unsafe_host:
        return HostCredentialProxy(credential, token_cap=args.token_cap)
    return CredentialProxyContainer(credential, args.image, token_cap=args.token_cap,
                                    eng=engine(args.runtime),
                                    open=getattr(args, "worker_network", False))


WORKER_NETWORK_WARNING = (
    "WARNING: --worker-network: workers can reach the internet and have web search and "
    "fetch. A web page can inject instructions into a worker, which could then send "
    "the code it can read out, or fetch and run something, before review sees its "
    "diff. Credentials still stay in the proxy. Use it only on code you would publish.")


HOST_PYTEST_FIX = (
    "make `python -m pytest` work in the shell you start SEAM from, e.g.\n"
    "  python3 -m venv ~/.venvs/seam-target && ~/.venvs/seam-target/bin/pip install pytest\n"
    "  source ~/.venvs/seam-target/bin/activate   # plus your project's dependencies\n"
    "or use Docker instead of --unsafe-host (its image has pytest)")


def _host_pytest(args: argparse.Namespace) -> None:
    """--unsafe-host runs tests with the host's `python`. Check it has pytest before
    anything is spent: required when the suite is pytest or the command judges
    acceptance tests (evaluate, loop); otherwise a warning, since only the plan's
    claim and acceptance checks need it."""
    box = HostSandbox(args.state_dir / "tmp" / "host-home")
    probe = box.run("python -m pytest --version", args.state_dir / "tmp", timeout=60)
    if probe.ok:
        return
    out = probe.output.strip()
    why = out.splitlines()[-1] if out else f"exit {probe.exit_code}"
    needed = ("pytest" in (getattr(args, "suite_cmd", "") or "")
              or getattr(args, "func", None) in (cmd_evaluate, cmd_loop))
    if needed:
        raise PreflightError(f"--unsafe-host: `python -m pytest` does not run on this host "
                             f"({why}); {HOST_PYTEST_FIX}")
    print(f"warning: --unsafe-host: `python -m pytest` does not run on this host ({why}); "
          "the plan's claim and acceptance checks will not run. To fix it, "
          + HOST_PYTEST_FIX, file=sys.stderr)


def preflight_sandbox(args: argparse.Namespace, sandbox: DockerSandbox | HostSandbox) -> None:
    """The engine is up, the image exists, and the state dir is visible in containers.
    In `--unsafe-host` mode there is no engine: it prints the warning instead."""
    if args.unsafe_host:
        print(UNSAFE_HOST_WARNING, file=sys.stderr, flush=True)
        if shutil.which("claude") is None:
            raise PreflightError("--unsafe-host runs the `claude` CLI on the host: "
                                 "install it and put it on PATH")
        (args.state_dir / "tmp").mkdir(parents=True, exist_ok=True)
        _host_pytest(args)
        return
    eng = engine(args.runtime)
    if shutil.which(eng.exe) is None:
        raise PreflightError(f"`{eng.exe}` is not on PATH (--runtime {eng.name})")
    if subprocess.run([eng.exe, "info"], capture_output=True).returncode != 0:
        raise PreflightError(f"{eng.name} not reachable: {eng.start_hint}")
    if subprocess.run([eng.exe, "image", "inspect", args.image],
                      capture_output=True).returncode != 0:
        raise PreflightError(f"image {args.image!r} missing: build it with "
                             f"`seam image build --runtime {eng.name} --image {args.image}`")
    probe = args.state_dir / "tmp"
    probe.mkdir(parents=True, exist_ok=True)
    (probe / ".seam-probe").write_text("ok")
    if not sandbox.run("test -f .seam-probe", probe, timeout=120).ok:
        raise PreflightError(f"{args.state_dir} is not visible inside containers "
                             "(colima shares only $HOME by default: use a state dir under it)")


def check_proxy(args: argparse.Namespace,
                proxy: CredentialProxyContainer | HostCredentialProxy,
                probe_dir: Path) -> None:
    """From the worker network: the proxy must answer and nothing else be reachable.
    In `--unsafe-host` mode the proxy answered when it started, and workers have
    open egress, which is said rather than checked."""
    if args.unsafe_host:
        print("--unsafe-host: workers are NOT network-isolated; the proxy meters only "
              "the model calls sent to it", file=sys.stderr)
        return
    box = container_box(args, network=proxy.network)
    out = box.run(_PROXY_PROBE.format(health=proxy.health_url), probe_dir, timeout=120).output
    if "proxy ok" not in out:
        raise PreflightError(f"credential proxy not reachable from {proxy.network}: {out[-300:]}")
    if getattr(proxy, "open", False):
        return  # the human gave these agents the internet (doc §16)
    if "egress blocked" not in out:
        raise PreflightError(f"{proxy.network} is not isolated: workers could reach the internet")


def cmd_plan(args: argparse.Namespace) -> None:
    """Draft a plan for a goal with the LLM planner (doc §12) and write it for review.
    It only reads: the target is exported (no `.git`) and nothing in the repo moves."""
    repo = GitRepo(args.repo)
    out = Path(args.out)
    in_place = bool(args.base) and out.exists() and out.resolve() == Path(args.base).resolve()
    if out.exists() and not in_place:
        raise PreflightError(f"{out} exists; pick another --out (or revise it in place "
                             "with --base and --out both set to it)")
    goal, decided, stack = plan_goal(args)
    research = research_text(args.research)
    base, goal_text, trimmed = None, goal, None
    if args.base:
        full, goal_text = base_plan(Path(args.base), goal, fresh=args.fresh_goal)
        trimmed = trim_against_store(args.state_dir, full, args.base_goal)
        base = trimmed.base
        merged = [t for t in full.tasks if t["key"] in {m.task for m in trimmed.merged}]
    credential = select_credential()
    preflight_sandbox(args, sandbox_for(args))
    scratch = args.state_dir / "tmp"
    with tempfile.TemporaryDirectory(prefix="seam-plan-", dir=scratch) as d:
        if not snapshot(repo, args.target, Path(d)):
            print(f"{args.target!r} has no commits yet: planning from an empty tree "
                  "(`run` will need a first commit)")
        with proxy_for(args, credential) as proxy:
            check_proxy(args, proxy, scratch)
            box = sandbox_for(args, proxy.worker_env(), network=proxy.network)
            planner = ClaudeCodePlanner(box, model=args.model, max_budget_usd=args.budget_usd,
                                        suite_cmd=args.suite_cmd, offline=args.offline)
            print(f"planning on {args.repo}@{args.target} (cap ${args.budget_usd:.2f})")
            draft = (planner.plan(goal_text, Path(d), base=base, merged=merged,
                                  research=research) if base
                     else planner.plan(goal_text, Path(d), research=research))
        # Vendored files: downloaded here on the host (https; data, never run), pinned
        # by sha256 into the plan for the human to approve (doc §16).
        vendor = pin_vendor(draft.plan.tasks, args.state_dir / "vendor-cache",
                            offline=args.offline)
        # The plan's claims about today's code, checked on that same untouched code
        # in the sandbox with no network (doc §12).
        claims = check_claims(draft.plan.tasks, Path(d), sandbox_for(args))
        unprobed = unprobed_claims(draft.plan.tasks, Path(d))
        # Each acceptance test must fail on today's code, or it checks nothing new.
        acceptance = check_acceptance(draft.plan.tasks, Path(d), sandbox_for(args))
    _report_proxy(proxy)
    gaps = check_test_cmds(draft.plan.tasks, args.suite_cmd)
    changes = plan_changes(base.tasks, draft.plan.tasks) if base else []
    checks = {"plan_changes": changes,
              "base_progress": trimmed.merged + trimmed.escalated} if base else {}
    kept = write_plan(out, plan_to_json(draft, goal_text, decided, stack,
                                        acceptance_check=acceptance, claim_check=claims,
                                        unprobed_claims=unprobed, test_cmd_gaps=gaps,
                                        vendor_check=vendor, **checks), in_place)
    if kept:
        print(f"revised {out} in place; the previous version is kept as {kept}")
    by_key = {t["key"]: t for t in draft.plan.tasks}
    for t in draft.plan.tasks:
        deps = f"  after {t.get('blocked_by')}" if t.get("blocked_by") else ""
        print(f"  {t['key']:<24} scope={t['file_scope']}{deps}")
    overlaps = [(a, b) for i, a in enumerate(by_key) for b in list(by_key)[i + 1:]
                if scopes_overlap(by_key[a]["file_scope"], by_key[b]["file_scope"])]
    if overlaps:
        print(f"  overlapping scopes (will run one at a time): {overlaps}")
    print(f"\nplanner notes: {draft.notes}")
    if base:
        _print_changes(changes, args.base, trimmed)
    _print_claims(claims, unprobed)
    _print_acceptance(acceptance, draft.plan.tasks)
    _print_gaps(gaps)
    _print_vendor(vendor)
    usage = format_usage(draft.usage) if draft.usage else "n/a"
    print(f"\nwrote {out}  (${draft.cost_usd:.2f}; {usage})")
    print(f"review it, then: seam run --repo {args.repo} --plan {out} ...")


def _print_vendor(findings: list) -> None:
    if not findings:
        return
    print("\nvendored dependencies (downloaded by SEAM, pinned by sha256; check each "
          "url, version and license before you approve):")
    for f in findings:
        print(f"  {'PINNED' if f.ok else 'NOT PINNED'}  {f.task}/{f.name}: {f.detail}")
    if any(not f.ok for f in findings):
        print("  a vendor task that is not pinned fails when it runs: fix its url, or "
              "remove it from the plan")


def plan_goal(args: argparse.Namespace) -> tuple[str, list[dict] | None, tuple[str, ...]]:
    """The goal `seam plan` gives the planner, the decisions it records, and the fixed
    stack. With `--decisions` (a file `seam clarify` wrote, answered or not) the goal
    is that file's goal text plus every decision as settled (`clarify.decided_goal`);
    a `--goal` given as well is added as a further instruction. `--stack` fixes the
    target's environment and versions, replacing the decisions file's. Checked before
    anything is spent."""
    stack = parse_stack(getattr(args, "stack", None))
    if not args.decisions:
        if not args.goal:
            raise PreflightError("give --goal, or --decisions with a file from `seam clarify`")
        return with_stack(args.goal, stack), None, stack
    goal_text, clar = load_decisions(args.decisions)
    if stack:
        clar = dataclasses.replace(clar, stack=stack)
    if args.goal:
        goal_text = f"{goal_text}\n\nAlso: {args.goal.strip()}"
    return decided_goal(goal_text, clar), decisions_record(clar), clar.stack


def plan_progress(state_dir: Path, goal: str) -> dict[str, TaskProgress]:
    """Each plan key's latest task under `goal` in the state dir: its state, the
    proposals its worker set aside and, if it did not merge, why (the human's latest
    ruling notes, then the escalation note, cut short). Empty when the state dir or
    the goal is absent."""
    db = state_dir / "seam.sqlite"
    if not db.exists():
        return {}
    store = TaskStore(db)
    try:
        tasks = sorted((t for t in store.list()
                        if t.spec.goal_id == goal and t.spec.plan_key), key=lambda t: t.id)
        return {t.spec.plan_key: TaskProgress(str(t.state), tuple(t.proposals),
                                              _why_not_merged(store, t)) for t in tasks}
    finally:
        store.close()


def _why_not_merged(store: TaskStore, t) -> str:
    """For a task that did not merge: the human's latest ruling notes (their words
    for the re-plan), then the first line of the escalation note."""
    if t.state not in (State.CANCELLED, State.NEEDS_HUMAN):
        return ""
    human = [r for r in store.runs(t.id) if r.role == "human" and r.notes.strip()]
    parts = [f"human: {human[-1].notes.strip()}"] if human else []
    note = (t.review_notes or "").strip().splitlines()
    if note:
        parts.append(f"escalated: {note[0]}")
    return " / ".join(parts)[:500]


def cmd_evaluate(args: argparse.Namespace) -> None:
    """Judge a plan on the merged target (doc §15.2): run each merged task's
    acceptance test there in the sandbox and list the gaps. No model calls."""
    plan = load_plan(args.plan)
    goal = args.goal or plan.goal
    ev = evaluate_on_target(args, plan, plan_progress(args.state_dir, goal))
    _print_evaluation(ev, goal, len(plan.tasks))
    if args.out:
        Path(args.out).write_text(json.dumps(ev.to_dict(), indent=2) + "\n")
        print(f"wrote {args.out}")


def evaluate_on_target(args: argparse.Namespace, plan: Plan,
                       progress: dict[str, TaskProgress]) -> Evaluation:
    """Export `args.target` and judge `plan` on it in the sandbox (`evaluate`)."""
    repo = GitRepo(args.repo)
    if not repo.has_commit(args.target):
        raise PreflightError(f"{args.target!r} has no commits: nothing has merged yet")
    preflight_sandbox(args, sandbox_for(args))
    scratch = args.state_dir / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    sha = repo.rev_parse(args.target)
    with tempfile.TemporaryDirectory(prefix="seam-eval-", dir=scratch) as d:
        repo.export(sha, Path(d))
        return evaluate(plan, progress, Path(d), sandbox_for(args),
                        target=f"{args.target}@{sha[:10]}")


def _print_evaluation(ev: Evaluation, goal: str, n_tasks: int) -> None:
    print(f"evaluated goal {goal!r} on {ev.target}: {n_tasks} task(s)")
    if ev.passed:
        print(f"  acceptance passes: {', '.join(ev.passed)}")
    for g in ev.gaps:
        print(f"  {g.kind.upper()} {g.task}: {g.detail}")
    blocking = [g for g in ev.gaps if g.kind in BLOCKING]
    print("\nCOMPLETE: every task merged and its acceptance passes on the merged tree"
          if ev.complete else f"\nNOT COMPLETE: {len(blocking)} gap(s) to close")


# -- the build loop (doc §15.2) ------------------------------------------------------

LOOP_FILE = "loop.json"
AUTO_WARNING = ("WARNING: --auto: revised plans go in WITHOUT your approval. The AI lead "
                "has not been measured planning unattended (CLAUDE.md milestone), so "
                "this is unmeasured. Escalations still pause the loop.")
GROW_AUTO_WARNING = ("WARNING: --auto with --grow: the AI lead will also CHOOSE new "
                     "features and build them without asking you, up to the --grow cap "
                     "and the budget.")


class CliSteps:
    """The loop's steps as the ordinary commands, run in this process: each takes its
    own locks and checks, exactly as when a human types it."""

    def __init__(self, repo: Path, state_dir: Path) -> None:
        self.repo, self.state_dir = repo, state_dir

    def _sandbox(self, s: dict) -> list[str]:
        if s.get("unsafe_host"):
            return ["--unsafe-host"]
        return ["--image", s["image"]] + (["--runtime", s["runtime"]] if s.get("runtime") else [])

    def _model(self, s: dict, reviewer: bool = False) -> list[str]:
        out = ["--model", s["model"]] if s.get("model") else []
        if reviewer and s.get("reviewer_model"):
            out += ["--reviewer-model", s["reviewer_model"]]
        return out

    def _main(self, argv: list[str], what: str) -> None:
        if main(argv) != 0:
            raise loop_.LoopError(f"{what} failed (output above); fix it, then continue "
                                  "the loop with `seam loop`")

    def _goal_tasks(self, goal: str):
        db = self.state_dir / "seam.sqlite"
        if not db.exists():
            return []
        store = TaskStore(db)
        try:
            return [t for t in store.list() if t.spec.goal_id == goal]
        finally:
            store.close()

    def plan_tasks(self, state: loop_.LoopState) -> list[dict]:
        return load_plan(state.plan).tasks

    def run(self, state: loop_.LoopState) -> tuple[list[int], str]:
        """Run the goal's unfinished tasks. When the goal is loaded and every task is
        merged or cancelled (a human cancelled the last unfinished ones), there is
        nothing to run, and `seam run` would refuse: go straight to evaluation, which
        reports the cancelled work as not done for the revision to re-plan."""
        s = state.settings
        loaded = self._goal_tasks(state.goal)
        if loaded and all(t.state in TERMINAL for t in loaded):
            print(f"goal {state.goal!r}: every task is merged or cancelled; nothing to run")
            return [], ""
        argv = ["run", "--repo", str(self.repo), "--state-dir", str(self.state_dir),
                "--budget-usd", f"{state.run_budget():.4f}", "--workers", str(s["workers"]),
                "--target", s["target"], "--suite-cmd", s["suite_cmd"],
                *self._sandbox(s), *self._model(s, reviewer=True),
                *(["--worker-network"] if s.get("worker_network") else []),
                "--merge-style", s.get("merge_style", "merge")]
        if not self._goal_tasks(state.goal):
            argv += ["--plan", state.plan, "--goal", state.goal]
        self._main(argv, "the run")
        tasks = self._goal_tasks(state.goal)
        escalated = [t.id for t in tasks if t.state == State.NEEDS_HUMAN]
        unfinished = [t.id for t in tasks
                      if t.state not in TERMINAL and t.state != State.NEEDS_HUMAN]
        stopped = (f"task(s) {unfinished} unfinished: a limit (budget, token cap, rate "
                   "limits) stopped the run" if unfinished else "")
        return escalated, stopped

    def evaluate(self, state: loop_.LoopState) -> dict:
        s = state.settings
        plan = load_plan(state.plan)
        regressions = loop_.regression_tasks(state, {t["key"] for t in plan.tasks})
        full = Plan(goal=plan.goal, tasks=plan.tasks + regressions, spec=plan.spec)
        progress = {**plan_progress(self.state_dir, state.goal),
                    **{r["key"]: TaskProgress("merged") for r in regressions}}
        ns = argparse.Namespace(repo=self.repo, state_dir=self.state_dir, target=s["target"],
                                image=s["image"], runtime=s.get("runtime"),
                                unsafe_host=s.get("unsafe_host", False))
        ev = evaluate_on_target(ns, full, progress)
        _print_evaluation(ev, state.goal, len(full.tasks))
        out = self.state_dir / "evaluations" / f"{state.goal}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(ev.to_dict(), indent=2) + "\n")
        return ev.to_dict()

    def revise(self, state: loop_.LoopState, revision_goal: str,
               fresh: bool = False) -> tuple[str, float]:
        s = state.settings
        # The next free `<name>-r<k>[-b…]`: never another loop's plan file or goal (a
        # failed attempt of ours that left a file just moves on to the next name).
        out = self.state_dir / "plans" / f"{self._next_goal(state)}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        budget = min(s["plan_budget"], state.run_budget())
        research = [a for r in state.research if Path(r["path"]).exists()
                    for a in ("--research", r["path"])]
        self._main(["plan", "--repo", str(self.repo), "--state-dir", str(self.state_dir),
                    "--base", state.plan, "--base-goal", state.goal, "--goal", revision_goal,
                    "--out", str(out), "--budget-usd", f"{budget:.4f}", "--target", s["target"],
                    "--suite-cmd", s["suite_cmd"], *self._sandbox(s), *self._model(s),
                    *(["--fresh-goal"] if fresh else []), *research,
                    *([] if state.web else ["--offline"])],
                   "revising the plan")
        return str(out), float(json.loads(out.read_text()).get("cost_usd") or 0.0)

    def research(self, state: loop_.LoopState, title: str, body: str) -> tuple[str, float]:
        """`seam research` for a roadmap milestone, its report kept in the state dir."""
        s = state.settings
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", title).strip("-.")[:40] or "research"
        out = self.state_dir / "research" / f"{s['name']}-{slug}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        n = 2
        while out.exists():
            out = out.with_name(f"{s['name']}-{slug}-{n}.md")
            n += 1
        budget = min(s["plan_budget"], state.run_budget())
        self._main(["research", "--state-dir", str(self.state_dir),
                    "--question", f"{title}\n{body}".strip(), "--context", state.vision or "",
                    "--out", str(out), "--budget-usd", f"{budget:.4f}",
                    *self._sandbox(s), *self._model(s)], "the research")
        return str(out), research_cost(out.read_text())

    def roadmap(self, state: loop_.LoopState) -> str:
        try:
            return Path(state.roadmap).read_text()
        except OSError as e:
            raise loop_.LoopError(f"cannot read the roadmap {state.roadmap}: {e}") from None

    def taken_goals(self) -> set[str]:
        """Every goal id the state dir already has: loaded (it has tasks) or recorded
        in an amendment."""
        db = self.state_dir / "seam.sqlite"
        if not db.exists():
            return set()
        store = TaskStore(db)
        try:
            return {t.spec.goal_id for t in store.list()} | {
                g for pair in store.amendments() for g in pair}
        finally:
            store.close()

    def _next_goal(self, state: loop_.LoopState, plan_ok: str | None = None) -> str:
        """`<name>-r<k>`, or the first free `-b`, `-c`, ... after it: not a goal this
        state dir has, nor a plan file already there (except `plan_ok`). Another loop
        may have used the name (loops started before names were made unique)."""
        base, taken = f"{state.settings['name']}-r{state.round + 1}", self.taken_goals()
        plans = self.state_dir / "plans"
        for g in [base] + [f"{base}-{c}" for c in "bcdefghijklmnopqrstuvwxyz"]:
            if g not in taken and (g == plan_ok or not (plans / f"{g}.json").exists()):
                return g
        raise loop_.LoopError(f"no free goal id after {base!r}")

    def amend(self, state: loop_.LoopState) -> str:
        # The goal is named after the pending plan's file, which revise chose free.
        new_goal = self._next_goal(state, plan_ok=Path(state.pending).stem)
        self._main(["amend", "--state-dir", str(self.state_dir), "--from-goal", state.goal,
                    "--plan", str(state.pending), "--goal", new_goal], "amending the goal")
        return new_goal


@contextlib.contextmanager
def _loop_lock(state_dir: Path):
    """One `seam loop` per state dir at a time (its steps take the writer lock
    themselves, so the loop must not hold it)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(state_dir / "loop.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise loop_.LoopError("another `seam loop` is running on this state dir") from None
        yield
    finally:
        os.close(fd)


def _loaded_goal_of(plan_path: str, plan_goal: str, taken: set[str],
                    own_goal_has_its_tasks: bool) -> str | None:
    """The goal id a plan file was loaded as, when it is not the plan's own `goal`: a
    loop's revision `plans/<goal-id>.json` keeps the first plan's goal inside, but its
    tasks were loaded as `<goal-id>`. Starting a loop on it without --goal looked for
    tasks under the wrong id, found none, and re-planned merged work (racing,
    2026-12-04). None when the plan's own goal holds its tasks, or the file's stem is
    not a loaded goal. (The plan's own goal may well be loaded, with other tasks: the
    first plan of the loop it came from.)"""
    stem = Path(plan_path).stem
    if own_goal_has_its_tasks or stem == plan_goal or stem not in taken:
        return None
    print(f"plan {Path(plan_path).name} was loaded as goal {stem!r} (its own goal "
          f"{plan_goal!r} is not loaded): using {stem!r}; pass --goal to choose another")
    return stem


def _fresh_loop_name(state_dir: Path, name: str, taken: set[str]) -> str:
    """A name no earlier loop in this state dir used: its revisions are goals
    `<name>-r<k>` and plan files `plans/<name>-r<k>.json`, so a reused name would
    collide with them (`GoalAlreadyLoaded`) and overwrite their plans."""
    plans = state_dir / "plans"
    for n in [name] + [f"{name}-{i}" for i in range(2, 1000)]:
        if not any(g.startswith(f"{n}-r") for g in taken) and not any(plans.glob(f"{n}-r*.json")):
            return n
    raise loop_.LoopError(f"no free loop name for {name!r} in {state_dir}")


def _loop_status(state: loop_.LoopState) -> None:
    print(f"loop: round {state.round}, {state.phase}"
          + (f": {state.reason}" if state.reason else ""))
    print(f"  goal {state.goal}; plan {state.plan}"
          + (f"; pending {state.pending}" if state.pending else ""))
    print(f"  budget ${state.budget_usd:.2f} (planning ${state.planning_usd:.2f}); "
          f"rounds cap {state.max_rounds}; " + ("AUTO" if state.auto else "approval each round")
          + f"; merge style {state.settings.get('merge_style', 'merge')}")
    if state.roadmap or state.grow:
        print(f"  milestone {state.milestone or '(starting plan)'}; done "
              f"{state.milestones_done or 'none'}"
              + (f"; roadmap {state.roadmap}" if state.roadmap else "")
              + (f"; lead-chosen {state.grown}/{state.grow}" if state.grow else ""))
    for r in state.research:
        print(f"  research [{r['title']}]: {r['path']}")
    if not state.web:
        print("  offline: no web research, no downloads")
    for d in state.dropped:
        print(f"  dropped test {d['test']} (round {d['round']})"
              + (f": {d['why']}" if d.get("why") else ""))
    for h in state.history:
        result = "complete" if h["complete"] else f"{h['blocking']} blocking gap(s)"
        where = f" [{h['milestone']}]" if h.get("milestone") else ""
        print(f"  round {h['round']}{where}: {result}; passed {h['passed']}")
    last = state.history[-1] if state.history else {}
    if not last.get("complete", True) and last.get("gaps"):
        print("  blocking gaps (last evaluation):")
        for g in last["gaps"]:
            print(f"    {g}")


def _loop_notify(args: argparse.Namespace, phase: str, reason: str) -> None:
    """Run the human's notify command (`--notify`, else $SEAM_LOOP_NOTIFY) when the
    loop waits, ends or fails, with the message as its last argument and in
    $SEAM_LOOP_PHASE / $SEAM_LOOP_REASON. Theirs alone: never set by an MCP client.
    A failing command only warns: a notice must not break the loop."""
    cmd = getattr(args, "notify", None) or os.environ.get("SEAM_LOOP_NOTIFY", "")
    if not cmd.strip():
        return
    message = f"SEAM loop {phase}" + (f": {reason}" if reason else "")
    env = {**os.environ, "SEAM_LOOP_PHASE": phase, "SEAM_LOOP_REASON": reason}
    try:
        subprocess.run([*shlex.split(cmd), message[:500]], env=env, timeout=30, check=False,
                       stdin=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        print(f"warning: the notify command failed: {e}", file=sys.stderr)


def _loop_growth(state: loop_.LoopState, args: argparse.Namespace) -> None:
    """Apply --roadmap, --grow, --vision and --merge-style (at start, or to a loop in
    progress: the roadmap can be attached or replaced, the grow cap raised, and the
    merge style changed for the next run, at any time)."""
    if args.roadmap:
        path = Path(args.roadmap).expanduser().resolve()
        try:
            loop_.parse_roadmap(path.read_text())
        except OSError as e:
            raise loop_.LoopError(f"cannot read the roadmap {path}: {e}") from None
        state.roadmap = str(path)
    if args.grow is not None:
        if args.grow < 0:
            raise loop_.LoopError("--grow must be 0 or more")
        state.grow = args.grow
    if args.vision:
        state.vision = args.vision
    if args.merge_style:
        state.settings["merge_style"] = args.merge_style
    if state.auto and state.grow > state.grown:
        print(GROW_AUTO_WARNING, file=sys.stderr)


def cmd_loop(args: argparse.Namespace) -> None:
    """The build loop (doc §15.2): run, evaluate, revise, approve, repeat, until the
    plan is complete or a stop. Start it with --plan; run it again to continue."""
    path = args.state_dir / LOOP_FILE
    with _loop_lock(args.state_dir):
        if args.plan:
            if path.exists() and loop_.LoopState.load(path).phase not in loop_.FINAL:
                raise loop_.LoopError("a loop is in progress in this state dir: continue it "
                                      "(`seam loop`), or end it with --stop first")
            plan = load_plan(args.plan)
            if not args.goal:
                steps = CliSteps(args.repo, args.state_dir)
                keys = {t["key"] for t in plan.tasks}
                mine = {t.spec.plan_key for t in steps._goal_tasks(plan.goal)} & keys
                args.goal = _loaded_goal_of(args.plan, plan.goal, steps.taken_goals(),
                                            bool(mine))
            name = re.sub(r"[^A-Za-z0-9_.-]+", "-", args.goal or plan.goal).strip("-.")[:40] \
                or "loop"
            name = _fresh_loop_name(args.state_dir, name,
                                    CliSteps(args.repo, args.state_dir).taken_goals())
            state = loop_.LoopState(
                plan=str(Path(args.plan).resolve()), goal=args.goal or plan.goal,
                budget_usd=args.budget_usd, max_rounds=args.max_rounds, auto=args.auto,
                settings={"name": name, "workers": args.workers, "target": args.target,
                          "suite_cmd": args.suite_cmd, "image": args.image,
                          "runtime": args.runtime, "unsafe_host": args.unsafe_host,
                          "model": args.model, "reviewer_model": args.reviewer_model,
                          "plan_budget": args.plan_budget_usd,
                          "worker_network": args.worker_network},
                vision=plan.spec or plan.goal, web=not args.offline)
            if args.auto:
                print(AUTO_WARNING, file=sys.stderr)
            if args.worker_network:
                print(WORKER_NETWORK_WARNING, file=sys.stderr)
            _loop_growth(state, args)
        else:
            state = loop_.LoopState.load(path)
            if args.status:  # reading runs nothing: any sandbox flag may look
                return _loop_status(state)
            if bool(state.settings.get("unsafe_host")) != bool(args.unsafe_host):
                raise loop_.LoopError(
                    "this loop was started " + ("with" if state.settings.get("unsafe_host")
                                                else "without")
                    + " --unsafe-host: continue it the same way")
            if args.worker_network and not state.settings.get("worker_network"):
                raise loop_.LoopError("--worker-network is set when a loop starts, not "
                                      "when it continues")
            if args.stop:
                loop_.stop(state)
                state.save(path)
                return _loop_status(state)
            if args.auto:
                raise loop_.LoopError("--auto is set when a loop starts, not when it continues")
            _loop_growth(state, args)
            if args.drop_test:
                loop_.drop_test(state, args.drop_test, args.why or "")
                print(f"dropped acceptance test {args.drop_test}: evaluating again")
            if args.drop_test:
                pass  # evaluates next
            elif args.approve:
                loop_.approve(state)
            elif state.phase == loop_.PAUSED:
                left = [t.id for t in CliSteps(args.repo, args.state_dir)._goal_tasks(state.goal)
                        if t.state == State.NEEDS_HUMAN]
                if left:
                    state.save(path)  # keep a --roadmap/--grow/--vision given now
                    return _loop_status(state)
                loop_.resume(state)
            elif state.phase == loop_.DONE and loop_.reopen(state):
                pass  # complete, but a roadmap or the lead has a milestone left
            elif state.phase in loop_.WAITING + loop_.FINAL:
                state.save(path)
                return _loop_status(state)
        state.save(path)
        try:
            loop_.drive(state, CliSteps(args.repo, args.state_dir),
                        save=lambda s: s.save(path))
        except Exception as e:
            _loop_notify(args, "failed", str(e))
            raise
        if state.phase in loop_.WAITING + loop_.FINAL:
            _loop_notify(args, state.phase, state.reason)
        _loop_status(state)


def cmd_logs(args: argparse.Namespace) -> None:
    """A task's worker transcript (the latest run; `--all` every run), readable:
    what the agent read, ran and edited, what came back, what it said, and the
    result. Agent-written text, shown as text."""
    logs = task_logs(args.state_dir / "logs", args.task)
    if not logs:
        print(f"no worker logs for task {args.task} (not run yet, or run before worker "
              "logs existed)")
        return
    for p in logs if args.all else logs[-1:]:
        print(f"== {p.name}")
        print(render(p.read_text(errors="replace")) or "(empty so far)")


def cmd_clarify(args: argparse.Namespace) -> None:
    """Before planning, ask the planner what the goal leaves open (doc §15.1): product
    or preference decisions for the human, with recommended defaults, and facts it
    settled by reading the repository. Read-only, in the sandbox, like `plan`."""
    repo = GitRepo(args.repo)
    out = Path(args.out)
    if out.exists():
        raise PreflightError(f"{out} exists; pick another --out")
    stack = parse_stack(args.stack)
    credential = select_credential()
    preflight_sandbox(args, sandbox_for(args))
    scratch = args.state_dir / "tmp"
    with tempfile.TemporaryDirectory(prefix="seam-clarify-", dir=scratch) as d:
        if not snapshot(repo, args.target, Path(d)):
            print(f"{args.target!r} has no commits yet: clarifying for a new project")
        with proxy_for(args, credential) as proxy:
            check_proxy(args, proxy, scratch)
            box = sandbox_for(args, proxy.worker_env(), network=proxy.network)
            clarifier = ClaudeCodeClarifier(box, model=args.model,
                                            max_budget_usd=args.budget_usd)
            print(f"clarifying on {args.repo}@{args.target} (cap ${args.budget_usd:.2f})")
            clar = clarifier.clarify(with_stack(args.goal, stack), Path(d))
    _report_proxy(proxy)
    out.write_text(decisions_to_json(clar, args.goal, stack))
    for f in clar.findings:
        print(f"  found: {f}")
    if not clar.decisions:
        print("\nnothing material is open: plan directly")
    for i, dec in enumerate(clar.decisions, 1):
        print(f"\n{i}. {dec.question}  [{dec.key}]")
        for o in dec.options:
            print(f"   {'*' if o == dec.recommended else ' '} {o}")
        print(f"   recommended: {dec.recommended} ({dec.why})")
    usage = format_usage(clar.usage) if clar.usage else "n/a"
    print(f"\nwrote {out}  (${clar.cost_usd:.2f}; {usage})")
    print("answer each decision's \"answer\" in it (an option or your own words; left "
          "null, the recommended default applies), then:\n"
          f"  seam plan --repo {args.repo} --decisions {out} --out plan.json")


def cmd_research(args: argparse.Namespace) -> None:
    """Research a question on the web for a later plan (doc §16). The researcher has
    WebSearch and WebFetch only, over an empty directory: no repository, no shell, no
    files, so a hostile page has nothing to read or run. In a container it is on the
    open network behind the credential proxy (invariant 13 holds); under
    --unsafe-host, on the host. The report is data for `seam plan --research`."""
    out = Path(args.out)
    if out.exists():
        raise PreflightError(f"{out} exists; pick another --out")
    credential = select_credential()
    if args.unsafe_host:
        print(UNSAFE_HOST_WARNING, file=sys.stderr, flush=True)
        if shutil.which("claude") is None:
            raise PreflightError("--unsafe-host runs the `claude` CLI on the host: "
                                 "install it and put it on PATH")
    else:
        preflight_sandbox(args, sandbox_for(args))
    print("web research: the researcher has WebSearch and WebFetch only, over an empty "
          "directory (no repository, no shell); pages are data", file=sys.stderr)
    scratch = args.state_dir / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="seam-research-", dir=scratch) as d:
        if args.unsafe_host:
            proxy_cm = HostCredentialProxy(credential, token_cap=args.token_cap)
        else:
            proxy_cm = CredentialProxyContainer(credential, args.image, token_cap=args.token_cap,
                                                eng=engine(args.runtime), open=True)
        with proxy_cm as proxy:
            check_proxy(args, proxy, scratch)
            box = sandbox_for(args, proxy.worker_env(), network=proxy.network)
            researcher = ClaudeCodeResearcher(box, model=args.model,
                                              max_budget_usd=args.budget_usd)
            print(f"researching (cap ${args.budget_usd:.2f}): {args.question.strip()[:200]}")
            report = researcher.research(args.question, Path(d), args.context or "")
    _report_proxy(proxy)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report.to_markdown(time.strftime("%Y-%m-%d")))
    usage = format_usage(report.usage) if report.usage else "n/a"
    print(f"\nwrote {out}  ({len(report.sources)} source(s); ${report.cost_usd:.2f}; {usage})")
    print(f"read it, then plan with it: seam plan ... --research {out}")


def cmd_deps(args: argparse.Namespace) -> None:
    """Check every file `seam.deps.json` pins in a checkout (doc §16)."""
    problems = verify(Path(args.dir))
    if problems:
        for p in problems:
            print(f"  {p}")
        raise PreflightError(f"{len(problems)} vendored file(s) do not match seam.deps.json")
    print("every vendored file matches its pinned sha256")


def research_text(paths: list[str] | None) -> str:
    """The reports given with --research, joined, for the planner."""
    parts = []
    for p in paths or []:
        try:
            parts.append(Path(p).read_text())
        except OSError as e:
            raise PreflightError(f"cannot read research {p}: {e}") from None
    return "\n\n".join(parts)


def write_plan(out: Path, text: str, in_place: bool = False) -> Path | None:
    """Write a drafted plan to `out`. Revising in place (`--base` = `--out`) first
    copies the current plan to `<stem>.prev.json` beside it, replacing an older copy,
    and swaps the new file in atomically, so a failure never leaves a half-written
    plan and the previous version can be restored. Returns that copy's path, if any."""
    kept = None
    if in_place:
        kept = out.with_name(out.stem + ".prev.json")
        shutil.copyfile(out, kept)
    tmp = out.with_name(f".{out.name}.tmp")
    tmp.write_text(text)
    os.replace(tmp, out)
    return kept


def _print_acceptance(results, tasks) -> None:
    """Each task's acceptance test on today's code: it should fail there. One that
    already passes, or a task without one, is called out for the human."""
    missing = [t["key"] for t in tasks if not t.get("acceptance")]
    ok = sum(r.outcome == "fails today" for r in results)
    print(f"\nacceptance tests: {ok}/{len(results)} fail on today's code, as they should"
          if results else "\nacceptance tests: none")
    for r in results:
        if r.outcome != "fails today":
            why = r.detail or "it checks nothing the task adds"
            print(f"  WARNING {r.outcome.upper()}: {r.task}: {why}")
    if missing:
        print(f"  no acceptance test: {missing}")


def _print_claims(claims, unprobed=()) -> None:
    """The claim check, loudly when a claim failed or went unchecked: the human must
    read it before run."""
    held = sum(c.outcome == "holds" for c in claims)
    print(f"\nclaims about current behavior: {held}/{len(claims)} hold" if claims
          else "\nclaims about current behavior: none probed")
    for c in claims:
        if c.outcome != "holds":
            print(f"  WARNING {c.outcome.upper()}: {c.task}/{c.name}: {c.detail}")
    if held < len(claims):
        print("  A false claim becomes a wrong contract that review enforces: fix the "
              "plan's spec_ref (or the probe) before running it.")
    for u in unprobed:
        more = f" (+{u.sentences - 1} more)" if u.sentences > 1 else ""
        print(f"  UNCHECKED: {u.task} states current behavior with no probe{more}: "
              f"\"{u.excerpt}\"")
    if unprobed:
        print("  Check those statements against the code yourself, or re-plan.")


def base_plan(path: Path, revision: str, fresh: bool = False) -> tuple[Plan, str]:
    """The plan `seam plan --base` revises, validated like any plan, and the goal text
    for the revision: the base's own goal text (when it was a drafted plan) followed by
    the new instruction, so the written plan records the whole goal, not just the last
    change to it. With `fresh` the new instruction stands alone: a loop milestone
    carries its own vision and context, and chaining every earlier milestone onto it
    would grow the prompt without bound and blur which milestone is next."""
    plan = load_plan(path)
    earlier = json.loads(path.read_text()).get("goal_text") or ""
    if fresh or not isinstance(earlier, str) or not earlier.strip():
        return plan, revision
    return plan, f"{earlier.strip()}\n\nRevision: {revision.strip()}"


def trim_against_store(state_dir: Path, base: Plan, base_goal: str | None) -> TrimmedBase:
    """The base without its merged tasks, looked up in the state dir under the goal it
    was loaded as (`base_goal`, default the plan's own goal). A goal that was later
    amended is refused unless named explicitly: its tasks are not the latest ones.
    No state dir yet, or the goal never loaded: the base as it is."""
    db = state_dir / "seam.sqlite"
    if not db.exists():
        return TrimmedBase(base)
    store = TaskStore(db)
    try:
        goal = base_goal or base.goal
        later = [g for g, old in store.amendments() if old == goal]
        if later and not base_goal:
            raise PlanError(f"goal {goal!r} was amended by {later[-1]!r}: pass --base-goal "
                            f"{later[-1]} (or --base-goal {goal} if you mean the old one)")
        return trim_base(base, [t for t in store.list() if t.spec.goal_id == goal])
    finally:
        store.close()


def _print_changes(changes, base, trimmed: TrimmedBase) -> None:
    """Every departure from the base plan, which may hold the human's own edits, and
    what the state dir says the base's goal already did."""
    if trimmed.merged:
        done = ", ".join(f"{m.task} (task {m.task_id})" for m in trimmed.merged)
        print(f"\nalready merged, left out of the base: {done}")
    for e in trimmed.escalated:
        print(f"  ESCALATED {e.task} (task {e.task_id}) is still in the base: it keeps "
              f"its files until you `seam cancel --task {e.task_id}`, or load the plan "
              "with `seam amend --cancel-in-flight`")
    replanned = {m.task for m in trimmed.merged} & {c.task for c in changes}
    for k in sorted(replanned):
        print(f"  WARNING: {k} already merged, and the revision plans it again")
    if not changes:
        print(f"\nchanges to {base}: none")
        return
    print(f"\nchanges to {base}:")
    for c in changes:
        what = f" ({', '.join(c.fields)})" if c.fields else ""
        print(f"  {c.change.upper():<8} {c.task}{what}")
    if any(c.change != "added" for c in changes):
        print("  The base tasks were changed: if you edited them, check that your edits "
              "survived.")


def _print_gaps(gaps) -> None:
    """Tasks whose own tests will not catch what the merge suite will (warnings)."""
    for g in gaps:
        print(f"  WARNING test_cmd: {g.task}: {g.message}")


def identity(text: str) -> Identity:
    """argparse type for `Name <email>`."""
    return Identity.parse(text)


def snapshot(repo: GitRepo, target: str, dest: Path) -> bool:
    """Write `target`'s committed tree into `dest` for the planner to read; return
    False, leaving `dest` empty, if `target` has no commits yet (planning a project
    from scratch in an empty repository)."""
    if not repo.has_commit(target):
        return False
    repo.export(repo.rev_parse(target), dest)
    return True


def cmd_run(args: argparse.Namespace) -> None:
    """Run a team. Holds the state dir's writer lock throughout, so no other command
    changes task state while agents work (the single-writer condition for sqlite)."""
    with writer_lock(args.state_dir, "run"):
        _run(args)


def run_author(args: argparse.Namespace, repo: GitRepo) -> Identity | None:
    """Who the run's commits are authored by: `--author`, else the repo's configured
    git user, else None (SEAM authors them). The operator who launched the run is
    accountable for what it merges; SEAM is the committer either way (doc §4)."""
    return args.author or repo.configured_identity()


def _run(args: argparse.Namespace) -> None:
    repo = GitRepo(args.repo)
    repo.author = run_author(args, repo)
    print(f"commits authored by {repo.author or 'SEAM (no git user configured)'}, "
          "committed by SEAM")
    tests = sandbox_for(args)
    credential = preflight(args, repo, tests)
    store = _store(args.state_dir)
    scratch = args.state_dir / "tmp"
    merger = MergeEngine(store, repo, tests, suite_cmd=args.suite_cmd,
                         target=args.target, scratch=scratch, merge_style=args.merge_style)
    # Before anything is loaded or spent: nothing can merge into a red target.
    print(f"checking the full suite on {args.target} before any agent runs...")
    if merger.require_green_baseline().exit_code != 0:
        print(f"  no tests on {args.target} yet: nothing to break; every merge must "
              "still pass the full suite")
    if args.plan:
        _add_goal(args)
        _print_gaps(check_test_cmds(load_plan(args.plan).tasks, args.suite_cmd))
    with proxy_for(args, credential) as proxy:
        check_proxy(args, proxy, scratch)
        _run_team(args, store, repo, tests, scratch, proxy, merger)
    _report_proxy(proxy)


def _report_proxy(proxy: CredentialProxyContainer | HostCredentialProxy) -> None:
    """What the workers drew through the proxy, and anything it refused."""
    if proxy.metered() is not None:
        cap = f"{proxy.token_cap:,}" if proxy.token_cap is not None else "none"
        print(f"proxy: {proxy.metered():,} metered tokens (cap {cap})")
    for line in proxy.refused():
        print(f"warning: {line}")


def _run_team(args, store, repo, tests, scratch, proxy, merger) -> None:
    # Workers see only the proxy URL and a placeholder credential (doc §10).
    worker_box = sandbox_for(args, proxy.worker_env(), network=proxy.network,
                             readonly=(".git",))
    web = getattr(args, "worker_network", False)
    if web:
        print(WORKER_NETWORK_WARNING, file=sys.stderr, flush=True)
    types = sorted({t.spec.type for t in store.list() if t.state not in TERMINAL})
    workers = [
        ClaudeCodeWorker(f"{ty}-{i}", ty, worker_box, model=args.model,
                         max_budget_usd=args.run_budget_usd,
                         log_dir=args.state_dir / "logs", web=web)
        for ty in types if ty != VENDOR_TYPE for i in range(1, args.workers + 1)
    ]
    if VENDOR_TYPE in types:  # SEAM writes pinned files itself: no model (doc §16)
        workers.append(VendorWorker(args.state_dir / "vendor-cache"))
    if not workers:
        raise PreflightError("no unfinished tasks: pass --plan or run add-goal first")
    reviewer = ClaudeCodeReviewer(model=args.reviewer_model or args.model,
                                  probes=args.review_probes)
    # The cap covers the goals this run works on, including what earlier runs spent.
    goals = sorted({t.spec.goal_id for t in store.list() if t.state not in TERMINAL})
    budget = goal_budget(store, args.budget_usd, goals)
    lead = Lead(store, args.goal or (goals[0] if len(goals) == 1 else "goal"), budget)
    orch = Orchestrator(
        store, lead, repo, workers,
        gate=ReviewGate(repo, tests, reviewer, target=args.target, scratch=scratch,
                        focused_context=args.review_context == "focused",
                        probe_cmd=DEFAULT_PROBE_CMD if args.review_probes else None),
        merger=merger,
        worktree_root=args.state_dir / "worktrees",
        target=args.target,
        notify=lambda msg: print(msg, flush=True),
    )
    print(f"running {len(workers)} worker(s) on {args.repo} (budget ${args.budget_usd:.2f}"
          + (f", ${budget.spent_usd:.2f} already spent" if budget.spent_usd else "") + ")")
    report = orch.run()
    _print_tasks(report.tasks)
    print(f"\nspent ${report.spent_usd:.2f}"
          + ("  (BUDGET EXHAUSTED: dispatch stopped)" if report.budget_exhausted else ""))
    if report.stopped:
        print(f"STOPPED: {report.stopped}\n  Tasks keep their state; `seam run` resumes "
              "them once the limit clears.")
    _print_usage(store)


def _print_usage(store: TaskStore) -> None:
    for role, (n, cost, usage) in sorted(totals_by_role(store.runs()).items()):
        print(f"  {role:<8} {n:>2} run(s)  ${cost:.3f}  {format_usage(usage)}")


def _print_tasks(tasks) -> None:
    for t in tasks:
        note = t.review_notes.strip().splitlines()[0][:70] if t.review_notes.strip() else ""
        print(f"task {t.id:>3}  {t.state:<16} att={t.attempts}  {t.spec.description[:40]:<40}"
              f"  {note}")


def cmd_image_build(args: argparse.Namespace) -> None:
    """Build the sandbox image from the Dockerfile shipped in the package."""
    eng = engine(args.runtime)
    print(f"building {args.image} (python + pytest + Claude Code) with {eng.name}...")
    build_image(args.image, args.claude_code_version, eng)
    print(f"built {args.image}")


def proposals_goal(tasks) -> str:
    """Every recorded proposal as a draft goal for `seam plan`, or '' if none.

    Proposals are text written by worker agents, and a goal instructs the planner, so
    the draft says so at the top: it is for a human to read, edit and then plan from,
    never planned from automatically (invariant 7: the lead, with a human at the plan
    checkpoint, decides what becomes a task)."""
    found = [(t, p) for t in tasks for p in t.proposals]
    if not found:
        return ""
    parts = ["Fix the following problems, found by SEAM workers while doing other tasks "
             "and set aside rather than fixed there. Each is the worker's own description, "
             "not verified: check it against the code before planning a fix.\n"]
    for t, p in found:
        parts.append(f"### From task {t.id} ({t.state}): {t.spec.description[:80]}\n\n{p}\n")
    return "\n".join(parts)


def cmd_proposals(args: argparse.Namespace) -> None:
    """Print, or write to --out, a draft goal made of the recorded proposals."""
    goal = proposals_goal(_store(args.state_dir).list())
    if not goal:
        print("no proposals recorded")
        return
    if args.out is None:
        print(goal)
        return
    out = Path(args.out)
    if out.exists():
        raise PreflightError(f"{out} exists; pick another --out")
    out.write_text(goal)
    print(f"wrote {out}: written by worker agents, so read and edit it, then: "
          f"seam plan --repo <clone> --goal \"$(cat {out})\" --out <plan.json>")


def cmd_status(args: argparse.Namespace) -> None:
    tasks = _store(args.state_dir).list()
    counts = Counter(t.state for t in tasks)
    print("  ".join(f"{s}={n}" for s, n in sorted(counts.items())) or "no tasks")
    store = _store(args.state_dir)
    if store.runs():
        print("usage:")
        _print_usage(store)
    merging = [t.id for t in tasks if t.state is State.MERGING]
    queued = [t.id for t in tasks if t.state is State.QUEUED_FOR_MERGE]
    print(f"merge slot: {merging or 'free'}   queue: {queued}")
    for new, old in store.amendments():
        print(f"goal {new!r} amends {old!r}")
    writer = active_writer(args.state_dir)
    if writer:
        print(f"writing now: {writer}")
    _print_tasks(tasks)
    for t in tasks:
        if t.state is State.NEEDS_HUMAN:
            print(f"\n== ESCALATED task {t.id}: {t.spec.description}\n{t.review_notes}")
            print(f"   rule on it: {_rulings(store, t.id)}")
    proposed = [t for t in tasks if t.proposals and t.state is not State.CANCELLED]
    if proposed:
        print("\n== PROPOSED follow-ups (a worker set these aside; `seam proposals` drafts "
              "them as a goal):")
        for t in proposed:
            for p in t.proposals:
                print(f"   task {t.id}: {p.splitlines()[0][:150]}")


def _rulings(store: TaskStore, task_id: int) -> str:
    """The commands that apply to an escalated task as it stands."""
    options = [f"rework --task {task_id} --notes '...'", f"cancel --task {task_id}"]
    if escalation.approved_as_is(store, task_id):
        options.insert(0, f"resolve --task {task_id}")
    if escalation.env_failed(store, task_id):
        options.insert(0, f"rereview --task {task_id} (after fixing the sandbox image)")
    elif escalation.rewrote_tests(store, task_id):
        options.insert(0, f"rereview --task {task_id} --allow-test <id> (if the plan "
                          "should have let it rewrite those tests)")
    return " | ".join(options)


def cmd_resolve(args: argparse.Namespace) -> None:
    with writer_lock(args.state_dir, "resolve"):
        t = escalation.resolve(_store(args.state_dir), args.task, args.notes)
    print(f"task {t.id} -> {t.state}: the next `run` merges it after the full suite")


def cmd_rework(args: argparse.Namespace) -> None:
    with writer_lock(args.state_dir, "rework"):
        t = escalation.rework(_store(args.state_dir), args.task, args.notes,
                              tuple(args.allow_test or ()))
    print(f"task {t.id} -> {t.state}: the next `run` sends it back to {t.owner} "
          "with your notes")


def cmd_rereview(args: argparse.Namespace) -> None:
    with writer_lock(args.state_dir, "rereview"):
        t = escalation.rereview(_store(args.state_dir), args.task, args.notes,
                                tuple(args.allow_test or ()))
    print(f"task {t.id} -> {t.state}: the next `run` reviews its branch again")


def cmd_cancel(args: argparse.Namespace) -> None:
    with writer_lock(args.state_dir, "cancel"):
        gone = escalation.cancel(_store(args.state_dir), args.task, args.notes)
    print("cancelled: " + ", ".join(f"task {t.id}" for t in gone))


def cmd_inspect(args: argparse.Namespace) -> None:
    store = _store(args.state_dir)
    t = store.get(args.task)
    print(f"task {t.id}  [{t.state}]  attempts={t.attempts}  owner={t.owner}")
    print(f"description: {t.spec.description}\nspec_ref: {t.spec.spec_ref}")
    print(f"file_scope: {list(t.spec.file_scope)}  blocked_by: {list(t.spec.blocked_by)}")
    print(f"branch: {t.branch}  worktree: {t.worktree_path}")
    print(f"test_cmd: {t.spec.test_cmd}  merge: {t.base_sha} -> {t.merge_sha}")
    print("\n--- runs ---")
    for r in store.runs(t.id) or []:
        print(f"{r.role:<8} {r.agent_id:<12} {r.outcome:<13} ${r.cost_usd:.3f}  "
              f"{format_usage(r.usage)}")
        if r.outcome == "reject" and r.notes:
            print("         " + r.notes.strip().replace("\n", "\n         "))
    logs = task_logs(args.state_dir / "logs", t.id)
    if logs:
        print("\n--- worker logs (read with `seam logs --task "
              f"{t.id}`; --all for every run) ---")
        for p in logs:
            print(f"  {p.name}")
    print(f"\n--- review notes ---\n{t.review_notes or '(none)'}")
    if t.proposals:
        print("\n--- proposed by the worker as separate tasks (not done here) ---")
        for i, p in enumerate(t.proposals, 1):
            print(f"{i}. " + p.replace("\n", "\n   "))
    print(f"\n--- diff ---\n{t.diff or '(none)'}")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="seam", description=__doc__)
    p.add_argument("--version", action="version", version=f"seam-merge {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--state-dir", type=lambda s: Path(s).expanduser().resolve(),
                        default=Path(".seam").resolve(), help="task store + worktrees")

    def unsafe_host(sp):
        sp.add_argument("--unsafe-host", action="store_true",
                        help="UNSAFE: no container; agents and tests run on this machine "
                             "as you (for hosts without docker/podman; doc §14)")

    def runtime(sp):
        sp.add_argument("--runtime", choices=sorted(ENGINES),
                        default=os.environ.get(ENGINE_ENV) or None,
                        help=f"container engine (default: ${ENGINE_ENV}, else docker)")

    cl = sub.add_parser("clarify", help="list what a goal leaves open, before planning")
    common(cl)
    cl.add_argument("--repo", required=True, type=lambda s: Path(s).expanduser().resolve())
    cl.add_argument("--goal", required=True, help="the goal, in prose")
    cl.add_argument("--out", required=True, help="where to write the decisions JSON")
    cl.add_argument("--stack", help=STACK_HELP)
    cl.add_argument("--target", default="main")
    cl.add_argument("--image", default=DEFAULT_IMAGE)
    runtime(cl)
    unsafe_host(cl)
    cl.add_argument("--model")
    cl.add_argument("--budget-usd", type=float, default=0.5, help="ceiling for clarifying")
    cl.add_argument("--token-cap", type=int, default=300_000,
                    help="metered tokens the credential proxy forwards (doc §10)")
    cl.set_defaults(func=cmd_clarify)

    pl = sub.add_parser("plan", help="draft a plan for a goal with the LLM planner")
    common(pl)
    pl.add_argument("--repo", required=True, type=lambda s: Path(s).expanduser().resolve())
    pl.add_argument("--goal",
                    help="the goal, in prose (with --base: what to add or change); "
                         "optional with --decisions")
    pl.add_argument("--decisions", metavar="FILE",
                    help="an answered decisions file from `seam clarify`: plan to it")
    pl.add_argument("--stack", help=STACK_HELP + " (replaces a decisions file's)")
    pl.add_argument("--base", metavar="PLAN",
                    help="revise this plan (e.g. one you edited) instead of starting over")
    pl.add_argument("--fresh-goal", action="store_true",
                    help="with --base: the goal replaces the base's goal text instead of "
                         "extending it (the build loop uses it for a new milestone)")
    pl.add_argument("--base-goal", metavar="ID",
                    help="the goal id --base was loaded as, to leave out its merged tasks "
                         "(default: the plan's own goal)")
    pl.add_argument("--out", required=True, help="where to write the plan JSON")
    pl.add_argument("--target", default="main")
    pl.add_argument("--image", default=DEFAULT_IMAGE)
    runtime(pl)
    unsafe_host(pl)
    pl.add_argument("--model")
    pl.add_argument("--budget-usd", type=float, default=1.0, help="ceiling for planning")
    pl.add_argument("--suite-cmd", default=DEFAULT_SUITE_CMD,
                    help="the FULL suite `run` will use, so test_cmds can match it")
    pl.add_argument("--token-cap", type=int, default=500_000,
                    help="metered tokens the credential proxy forwards (doc §10)")
    pl.add_argument("--offline", action="store_true",
                    help="plan no dependency download (doc §16)")
    pl.add_argument("--research", action="append", metavar="FILE",
                    help="a report from `seam research`, given to the planner as data "
                         "(repeatable)")
    pl.set_defaults(func=cmd_plan)

    dp = sub.add_parser("deps", help="check vendored files against seam.deps.json")
    dp.add_argument("action", choices=["verify"])
    dp.add_argument("--dir", default=".", help="a checkout of the repository (default: .)")
    dp.set_defaults(func=cmd_deps)

    rs = sub.add_parser("research", help="research a question on the web, for a plan")
    common(rs)
    rs.add_argument("--question", required=True, help="what to find out, in prose")
    rs.add_argument("--context", help="what the product is (no code is shared)")
    rs.add_argument("--out", required=True, help="where to write the report (markdown)")
    rs.add_argument("--image", default=DEFAULT_IMAGE)
    runtime(rs)
    unsafe_host(rs)
    rs.add_argument("--model")
    rs.add_argument("--budget-usd", type=float, default=0.5, help="ceiling for the research")
    rs.add_argument("--token-cap", type=int, default=500_000,
                    help="metered tokens the credential proxy forwards (doc §10)")
    rs.set_defaults(func=cmd_research)

    g = sub.add_parser("add-goal", help="load a plan's tasks into the store")
    common(g)
    g.add_argument("--plan", required=True)
    g.add_argument("--goal", help="goal label (defaults to the plan's)")
    g.set_defaults(func=cmd_add_goal)

    a = sub.add_parser("amend", help="replace a goal with a new plan (change of direction)")
    common(a)
    a.add_argument("--from-goal", required=True, help="the goal being replaced")
    a.add_argument("--plan", required=True, help="the new plan")
    a.add_argument("--goal", help="the new goal's id (defaults to the plan's)")
    a.add_argument("--cancel-in-flight", action="store_true",
                   help="also cancel the old goal's started tasks (never one mid-merge)")
    a.set_defaults(func=cmd_amend)

    r = sub.add_parser("run", help="run a team until no more progress is possible")
    common(r)
    r.add_argument("--repo", required=True, type=lambda s: Path(s).expanduser().resolve())
    r.add_argument("--plan", help="load this plan first (else run existing tasks)")
    r.add_argument("--goal")
    r.add_argument("--target", default="main")
    r.add_argument("--workers", type=int, default=2, help="workers per task type")
    r.add_argument("--merge-style", choices=MERGE_STYLES, default="merge",
                   help="merge: a merge commit per task; rebase: the task's commits "
                        "replayed onto the target, linear history (doc §6)")
    r.add_argument("--budget-usd", type=float, default=5.0, help="ceiling for the goal")
    r.add_argument("--run-budget-usd", type=float, default=1.0, help="ceiling per worker run")
    r.add_argument("--token-cap", type=int, default=2_000_000,
                   help="metered tokens the credential proxy forwards for all workers "
                        "of this run, enforced outside the agents (doc §10)")
    r.add_argument("--suite-cmd", default=DEFAULT_SUITE_CMD, help="the FULL suite")
    r.add_argument("--image", default=DEFAULT_IMAGE)
    runtime(r)
    unsafe_host(r)
    r.add_argument("--worker-network", action="store_true",
                   help="UNSAFE: workers can reach the internet and use web search and "
                        "fetch (doc §16); warned every launch")
    r.add_argument("--model")
    r.add_argument("--reviewer-model")
    r.add_argument("--author", type=identity, metavar="'NAME <EMAIL>'",
                   help="author of the commits this run makes (default: the repo's git "
                        "user.name/user.email); SEAM is always the committer")
    r.add_argument("--review-context", choices=["whole", "focused"], default="whole",
                   help="original files for the reviewer: whole, or focused on what the "
                        "diff touches (cheaper; less tested, see doc §8)")
    r.add_argument("--review-probes", action="store_true",
                   help="reviewer also writes adversarial pytest probes; the gate runs "
                        "them in the sandbox and any failure rejects (doc §11)")
    r.set_defaults(func=cmd_run)

    im = sub.add_parser("image", help="the sandbox image workers and tests run in")
    im_sub = im.add_subparsers(dest="image_cmd", required=True)
    ib = im_sub.add_parser("build", help="build it locally from the packaged Dockerfile")
    ib.add_argument("--image", default=DEFAULT_IMAGE, help="tag to build")
    runtime(ib)
    ib.add_argument("--claude-code-version", help="override the pinned Claude Code version")
    ib.set_defaults(func=cmd_image_build)

    pr = sub.add_parser("proposals", help="draft a goal from the work workers set aside")
    common(pr)
    pr.add_argument("--out", help="write the draft goal here (default: print it)")
    pr.set_defaults(func=cmd_proposals)

    ev = sub.add_parser("evaluate", help="judge a plan on the merged target: acceptance "
                                         "tests and gaps (no model calls)")
    common(ev)
    ev.add_argument("--repo", required=True, type=lambda s: Path(s).expanduser().resolve())
    ev.add_argument("--plan", required=True, help="the plan whose tasks were run")
    ev.add_argument("--goal", help="the goal id it was loaded as (default: the plan's)")
    ev.add_argument("--target", default="main")
    ev.add_argument("--image", default=DEFAULT_IMAGE)
    runtime(ev)
    unsafe_host(ev)
    ev.add_argument("--out", help="also write the evaluation as JSON here")
    ev.set_defaults(func=cmd_evaluate)

    lp = sub.add_parser("loop", help="build loop: run, evaluate, revise, approve, repeat")
    common(lp)
    lp.add_argument("--repo", required=True, type=lambda s: Path(s).expanduser().resolve())
    lp.add_argument("--plan", help="start a loop on this plan (else continue the current one)")
    lp.add_argument("--goal", help="goal id to load the plan as (default: the plan's)")
    lp.add_argument("--budget-usd", type=float, default=5.0,
                    help="ceiling for the whole loop: every run and every revision")
    lp.add_argument("--max-rounds", type=int, default=5,
                    help="most fix revisions per milestone")
    lp.add_argument("--plan-budget-usd", type=float, default=0.5, help="ceiling per revision")
    lp.add_argument("--offline", action="store_true",
                    help="no web: a `## research ...` milestone is planned as ordinary "
                         "work, and no plan downloads a dependency (set at start)")
    lp.add_argument("--auto", action="store_true",
                    help="UNMEASURED: put revised plans in without asking (escalations "
                         "still pause)")
    lp.add_argument("--roadmap", help="Markdown file: each `## title` is a milestone to "
                    "build after the plan is complete, in order; re-read every milestone, "
                    "so add to it while the loop runs (also when continuing a loop)")
    lp.add_argument("--grow", type=int, default=None, metavar="N",
                    help="after the roadmap (or the plan), let the AI lead choose up to N "
                         "more milestones itself toward the vision (default 0)")
    lp.add_argument("--vision", help="what the product is for, for --grow (default: the "
                    "roadmap's text before its first milestone, else the plan's spec)")
    lp.add_argument("--approve", action="store_true", help="accept the pending revised plan")
    lp.add_argument("--drop-test", metavar="KEY@GOAL",
                    help="your ruling that an earlier round's acceptance test is wrong: stop "
                         "running it and evaluate again (works on a paused or stopped loop)")
    lp.add_argument("--why", help="with --drop-test: why (recorded)")
    lp.add_argument("--notify", metavar="CMD",
                    help="run CMD when the loop waits for you, ends or fails; the message "
                         "is its last argument (default: $SEAM_LOOP_NOTIFY)")
    lp.add_argument("--stop", action="store_true", help="end the loop")
    lp.add_argument("--status", action="store_true", help="show the loop and exit")
    lp.add_argument("--workers", type=int, default=2)
    lp.add_argument("--merge-style", choices=MERGE_STYLES,
                    help="merge (default) or rebase, for every run of the loop; can be "
                         "changed when the loop continues")
    lp.add_argument("--target", default="main")
    lp.add_argument("--suite-cmd", default=DEFAULT_SUITE_CMD)
    lp.add_argument("--image", default=DEFAULT_IMAGE)
    runtime(lp)
    unsafe_host(lp)
    lp.add_argument("--worker-network", action="store_true",
                    help="UNSAFE: every run's workers can reach the internet (doc §16; "
                         "set at start)")
    lp.add_argument("--model")
    lp.add_argument("--reviewer-model")
    lp.set_defaults(func=cmd_loop)

    lg = sub.add_parser("logs", help="a task's worker transcript: what the agent did")
    common(lg)
    lg.add_argument("--task", type=int, required=True)
    lg.add_argument("--all", action="store_true", help="every run, not only the latest")
    lg.set_defaults(func=cmd_logs)

    s = sub.add_parser("status", help="task states, merge queue, escalations")
    common(s)
    s.set_defaults(func=cmd_status)

    i = sub.add_parser("inspect", help="one task's branch, diff, review notes")
    common(i)
    i.add_argument("--task", type=int, required=True)
    i.set_defaults(func=cmd_inspect)

    for name, func, help_, notes_help in (
        ("resolve", cmd_resolve, "requeue an escalated task whose approved branch "
         "needs no edits (the full suite still runs at merge)", "why (recorded)"),
        ("rework", cmd_rework, "send an escalated task back to its worker with notes",
         "guidance for the worker (required)"),
        ("rereview", cmd_rereview, "review an escalated task's branch again: after "
         "fixing the sandbox environment its tests could not run in, or with "
         "--allow-test", "why (recorded)"),
        ("cancel", cmd_cancel, "cancel a task and every task that depends on it",
         "why (recorded)"),
    ):
        h = sub.add_parser(name, help=help_)
        common(h)
        h.add_argument("--task", type=int, required=True)
        h.add_argument("--notes", default="", required=name == "rework", help=notes_help)
        if name in ("rereview", "rework"):
            h.add_argument("--allow-test", action="append", metavar="PATH::NAME",
                           help="your ruling that the plan should have let the task "
                                "rewrite this pre-existing test (repeatable; as the gate "
                                "names it)")
        h.set_defaults(func=func)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        args.func(args)
    except SeamError as e:
        print(f"seam: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
