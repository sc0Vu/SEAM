"""Claude Code headless as a worker runtime (`claude -p`), run inside the sandbox.

Everything Claude Code-specific lives here (invariant 8). The agent runs in a
container with only its worktree mounted (invariant 10); it edits files, and SEAM —
not the agent — stages and commits them.
"""

from __future__ import annotations

import json
import shlex
import time
from pathlib import Path

from seam_merge.engine.errors import RateLimited
from seam_merge.engine.git import GitRepo, Identity
from seam_merge.engine.task import Task
from seam_merge.engine.usage import Usage
from seam_merge.sandbox.base import Sandbox
from seam_merge.workers.base import WorkerFailed, WorkerResult

SCOPE_REQUEST_FILE = ".seam-scope-request"
PROPOSALS_FILE = ".seam-proposals"
MAX_PROPOSALS, MAX_PROPOSAL_CHARS = 5, 2000  # agent output: bounded before it is stored


def read_proposals(worktree: Path) -> tuple[str, ...]:
    """Take the worker's proposals file out of the worktree (it is never committed)
    and return its blank-line-separated paragraphs, bounded in count and length."""
    path = worktree / PROPOSALS_FILE
    if not path.exists():
        return ()
    text = path.read_text(errors="replace")
    path.unlink()
    paragraphs = [p.strip() for p in text.replace("\r\n", "\n").split("\n\n") if p.strip()]
    return tuple(p[:MAX_PROPOSAL_CHARS] for p in paragraphs[:MAX_PROPOSALS])
# What a worker needs to edit and test code. Web, sub-agent and notebook tools are left
# out: the credential proxy would refuse their traffic anyway, and every tool's
# definition is resent on every request.
WORKER_TOOLS = ("Bash", "Edit", "Glob", "Grep", "Read", "Write")
WEB_TOOLS = ("WebSearch", "WebFetch")  # only with --worker-network (doc §16)

_PROMPT = """\
You are a SEAM worker. Implement exactly ONE task in this repository (the current
directory). Other agents are working on other files of the same repository in
parallel, so the rules below are hard limits, not suggestions.

TASK: {description}
SPEC / CONTRACT: {spec}

YOU MAY ONLY CREATE OR EDIT FILES MATCHING: {scope}

Rules:
- Never edit a file outside that scope. If the task truly cannot be done without
  editing other files, do NOT edit them: write the globs you need, one per line, to
  the file `{request_file}` and stop immediately. A lead will decide.
- Never change a shared interface (a signature other modules use) unless the task
  explicitly says to.
- If you find a separate problem the task did not ask you to fix (a bug elsewhere, a
  follow-up), do NOT fix it here. Describe it in `{proposals_file}`, one paragraph
  each: what is wrong, where, and why it matters. A lead decides whether it becomes a
  task. If a test the task asks for cannot pass without that separate fix, still write
  the test, mark it `@pytest.mark.xfail(strict=True, reason="needs: <proposal>")`, and
  say so in the proposal.
- Add or update tests for your change, inside your scope. The task's tests run with:
  {test_cmd}
- Tests that already exist record current behavior: keep every original statement
  of each one (adding assertions is fine). Only these may be rewritten:
  {may_change}
- Do not run git and do not commit. Leave your changes in the working tree.
{feedback}When done, reply with a short summary of what you changed.
"""

_FEEDBACK = """\
- A previous attempt is already in the working tree and was REJECTED. Fix it.
  Reviewer feedback:
  {notes}
"""


def parse_result_json(output: str) -> dict:
    """Find Claude Code's `--output-format json` result object in mixed output."""
    for line in reversed(output.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("type") == "result":
            return data
    raise ValueError("no Claude Code result object in output")


# What Claude Code reports when the model API refused a run for capacity, after
# its own retries (~11 tries over ~3 minutes; observed with a fake 429 upstream):
# `"api_error_status": 429, "api_error_type": "rate_limit_error"` and the API's
# message in `result`. 529 / overloaded_error is the API being overloaded.
_CAPACITY_STATUS = {429, 529}
_CAPACITY_TYPES = {"rate_limit_error", "overloaded_error"}
# Limits nothing clears within a run. Claude Code drops the API's `error_code`, so
# these are matched in the message: the organization's spend cap ("You have reached
# your API usage limits"), a spend limit the user set ("... your specified API usage
# limits", a 400), and the SEAM credential proxy's token cap.
_HARD_LIMITS = ("api usage limits", "seam credential proxy: token cap")


def rate_limit_from_result(data: dict, cost_usd: float = 0.0,
                           usage: Usage | None = None) -> RateLimited | None:
    """`RateLimited` if a failed Claude Code run was refused by the model API for
    capacity or by a spending limit (doc §3, rate-limited runs), else None. Shared by
    the worker, the reviewer, and anything else that runs Claude Code headless."""
    if not data.get("is_error"):
        return None
    status, kind = data.get("api_error_status"), data.get("api_error_type")
    text = str(data.get("result") or "")
    hard = any(m in text.lower() for m in _HARD_LIMITS)
    if status in _CAPACITY_STATUS or kind in _CAPACITY_TYPES or (hard and status == 400):
        return RateLimited(f"model API {status} {kind}: {text[:300]}", stop=hard,
                           cost_usd=cost_usd, usage=usage)
    return None


def usage_from_result(data: dict) -> Usage:
    """Tokens from a Claude Code result object. `modelUsage` sums every model the run
    used (including any helper model); fall back to the top-level `usage`."""
    per_model = data.get("modelUsage")
    if isinstance(per_model, dict) and per_model:
        total = Usage()
        for m in per_model.values():
            total += Usage(int(m.get("inputTokens") or 0),
                           int(m.get("cacheReadInputTokens") or 0),
                           int(m.get("cacheCreationInputTokens") or 0),
                           int(m.get("outputTokens") or 0))
        return total
    u = data.get("usage") or {}
    return Usage(int(u.get("input_tokens") or 0), int(u.get("cache_read_input_tokens") or 0),
                 int(u.get("cache_creation_input_tokens") or 0), int(u.get("output_tokens") or 0))


# Anthropic's noreply address, as Claude Code itself uses in Co-Authored-By trailers.
MODEL_EMAIL = "noreply@anthropic.com"


def co_authors_from_result(data: dict, fallback_model: str | None = None) -> tuple[Identity, ...]:
    """Every model a Claude Code run used (`modelUsage` keys), as git identities named
    by model id. The output is untrusted: a key that is not a valid identity name is
    dropped. Falls back to the model the run was started with."""
    per_model = data.get("modelUsage")
    names = sorted(per_model) if isinstance(per_model, dict) and per_model else (
        [fallback_model] if fallback_model else [])
    out = []
    for name in names:
        try:
            out.append(Identity(str(name), MODEL_EMAIL))
        except ValueError:
            continue
    return tuple(out)


class ClaudeCodeWorker:
    """`Worker` that runs Claude Code headless in a sandbox container.

    `sandbox` must allow network and pass the API key by name (see `DockerSandbox`
    `network` / `env_names`), and should overlay the worktree's `.git` read-only.
    """

    def __init__(
        self,
        id: str,
        type: str,
        sandbox: Sandbox,
        model: str | None = None,
        max_budget_usd: float = 1.0,
        timeout: float = 1800,
        claude: str = "claude",
        log_dir: Path | None = None,
        web: bool = False,
    ) -> None:
        """`log_dir`: write each run's transcript there as it happens
        (`task-<id>-<time>-<worker>.jsonl`, Claude Code's stream-json events;
        `workers.transcript` renders them). `web`: also give it WebSearch and
        WebFetch; only for a sandbox the human opened to the internet."""
        self.web = web
        self.id = id
        self.type = type
        self.sandbox = sandbox
        self.log_dir = Path(log_dir) if log_dir else None
        self.model = model
        self.max_budget_usd = max_budget_usd
        self.timeout = timeout
        self.claude = claude

    def prompt(self, task: Task) -> str:
        notes = task.review_notes.strip()
        return _PROMPT.format(
            description=task.spec.description,
            spec=task.spec.spec_ref or "(none beyond the task)",
            scope=", ".join(task.spec.file_scope),
            request_file=SCOPE_REQUEST_FILE,
            proposals_file=PROPOSALS_FILE,
            test_cmd=task.spec.test_cmd or "(none given)",
            may_change=", ".join(task.spec.may_change_tests) or "(none)",
            feedback=_FEEDBACK.format(notes=notes.replace("\n", "\n  ")) if notes else "",
        )

    def command(self, task: Task) -> str:
        argv = [
            self.claude, "-p", self.prompt(task),
            *(["--output-format", "stream-json", "--verbose"] if self.log_dir
              else ["--output-format", "json"]),
            "--dangerously-skip-permissions",  # safe only because we are in the sandbox
            "--tools", ",".join(WORKER_TOOLS + (WEB_TOOLS if self.web else ())),
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--no-session-persistence",
            "--max-budget-usd", str(self.max_budget_usd),
        ]
        if self.model:
            argv += ["--model", self.model]
        return shlex.join(argv)

    def run(self, task: Task, worktree: Path) -> WorkerResult:
        worktree = Path(worktree)
        if self.log_dir:  # the transcript, followable while the run goes on
            log = self.log_dir / f"task-{task.id}-{time.strftime('%Y%m%d-%H%M%S')}-{self.id}.jsonl"
            result = self.sandbox.run(self.command(task), worktree, self.timeout, log=log)
        else:
            result = self.sandbox.run(self.command(task), worktree, self.timeout)
        try:
            data = parse_result_json(result.output)
        except ValueError as e:
            raise WorkerFailed(f"{e}; exit {result.exit_code}: {result.output[-1000:]}") from e
        cost = float(data.get("total_cost_usd") or 0.0)
        usage = usage_from_result(data)
        limited = rate_limit_from_result(data, cost, usage)
        if limited:
            raise limited
        if data.get("is_error") or not result.ok:
            raise WorkerFailed(f"claude run failed: {data.get('result')!r}", cost, usage)

        proposals = read_proposals(worktree)  # removed before anything is staged
        request = worktree / SCOPE_REQUEST_FILE
        if request.exists():
            globs = tuple(g.strip() for g in request.read_text().splitlines() if g.strip())
            request.unlink()
            if globs:
                return WorkerResult(scope_request=globs, cost_usd=cost, usage=usage)

        diff = GitRepo(worktree).stage_all()
        if not diff:
            raise WorkerFailed("claude run changed nothing", cost, usage)
        return WorkerResult(diff=diff, cost_usd=cost, usage=usage,
                            co_authors=co_authors_from_result(data, self.model),
                            proposals=proposals)
