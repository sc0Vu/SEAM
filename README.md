# SEAM — Software Engineering Agent Merge

*Many agents, one codebase, one seam.* · Project page: <https://sc0vu.github.io/SEAM/>

SEAM runs several coding agents on one goal in parallel and integrates their work
into one real git repository **without a human in the loop for the normal case**.
A lead splits the goal into typed, file-scoped, dependency-ordered tasks; each worker
implements one task in its own git worktree; an independent reviewer and a serialized
merge engine decide what reaches `main`. Its focus is the part most multi-agent
coders skip: **autonomous integration**.

- No two in-flight tasks touch the same files (the claim enforces it).
- Every change passes an independent review *and* the full test suite on the merged
  tree before it merges.
- A semantic conflict (each branch green alone, broken together) is **escalated to a
  human, never silently merged**.

> **Status: research prototype.** The v1 milestone passes with real agents, and SEAM
> has run on a real codebase (boltons). Every result so far is a handful of runs on
> repos and tasks chosen by the project's author — see [Results](#results) for what
> is and is not shown. Not for unattended use on code you care about yet.

## How it works

```
goal ──▶ LEAD (hand-written plan, or `seam plan`: an LLM planner)
           │ typed, file-scoped, dependency-ordered tasks
           ▼
         TASK STORE (sqlite) ── atomic claim: type match, deps merged, scopes disjoint
           │
   ┌───────┴────────┐
 WORKER  …  WORKER     Claude Code headless, one git worktree each, in a Docker sandbox
   │ diff            │
   ▼                 ▼
 REVIEW GATE   deterministic checks (author ≠ reviewer, in scope, task tests green)
   │           then a tool-less LLM reviewer judges diff + original files vs the spec
   ▼
 MERGE ENGINE  ONE task at a time: trial merge → FULL suite on the merged tree
   │             green → main moves (crash-safe) · red or conflict → needs_human
   ▼
 main
```

Each task moves through a state machine (`open → claimed → in_progress → submitted →
in_review → approved → queued_for_merge → merging → merged`, with bounded retries and
`needs_human` as the escalation exit). The full design — states, the claim, the
merge protocol, the invariants — is in **[doc/architecture.md](https://github.com/sc0Vu/SEAM/blob/main/doc/architecture.md)**;
the project rules are in [CLAUDE.md](https://github.com/sc0Vu/SEAM/blob/main/CLAUDE.md).

### Safety model

- **Everything agent-written runs in a container**, never on the host: worker runs,
  every test run, the merge-time suite, and the planner. Test runs have no network.
- **Agents never hold your credential.** Workers and the planner run on an internal
  Docker network whose only reachable host is SEAM's credential proxy. They get a
  placeholder token; the proxy swaps in the real one and forwards only
  `POST /v1/messages` (and `count_tokens`) to the Anthropic API. Nothing else is
  reachable, so a prompt-injected agent can neither read the token nor send your code
  anywhere but the model API.
- **Agents never run git.** SEAM stages and commits their edits, with git hooks
  disabled, and a worktree's `.git` is mounted read-only into the container.
- **The reviewer has no tools**: it reads the spec, the diff and the original files
  and returns a verdict; it cannot execute or edit anything.

- **The proxy caps tokens** (`--token-cap`): it meters the usage every model response
  reports and refuses generation once the run's cap is spent, a limit the agents
  cannot lift.

What it does *not* protect against: a compromised agent can still spend model quota
through the proxy up to that cap.

## Requirements

- macOS or Linux (not Windows), Python ≥ 3.11
- Somewhere to run agents and tests. Pick **one** of these three; you never need more
  than one:

  | mode | needs | isolation |
  |---|---|---|
  | Docker (default) | Docker, `seam image build` | containers |
  | `--runtime podman` | Podman, `seam image build --runtime podman` | containers |
  | `--unsafe-host` | nothing extra: `claude` and the suite's tools on PATH | **none** |

  Docker on macOS: e.g. [Colima](https://github.com/abiosoft/colima). Colima shares
  only `$HOME` with containers, so keep repos and state dirs under `$HOME`.
  Podman is the same containers through a different engine: pass `--runtime podman`
  to `plan`, `run` and `image build`, or export `SEAM_CONTAINER_RUNTIME=podman`.
  Podman support is unit-tested but has not had a real-agent run yet; `run` checks
  the proxy and the network isolation before any agent starts, so a gap shows up
  there rather than mid-run.

  `--unsafe-host` uses no container engine at all (no Docker, no Podman, no image):
  agents and tests run directly on your machine, as you. Run it from a shell whose
  `python` (a venv is best) has pytest and your project's dependencies; a host with
  only `python3` gets a `python` link to it. Without pytest, `run`, `evaluate` and
  `loop` stop before anything runs and print how to set one up:

  ```sh
  python3 -m venv ~/.venvs/seam-target && ~/.venvs/seam-target/bin/pip install pytest
  source ~/.venvs/seam-target/bin/activate   # then start seam / seam-ui from here
  ``` **This is unsafe:** a
  prompt-injected worker can read and change your files and reach the network. Use it
  only on a throwaway machine or account. The review, merge and full-suite gates
  still apply, and the credential still goes only to a local proxy that enforces the
  token cap. See doc/architecture.md §14.
- [Claude Code](https://docs.claude.com/en/docs/claude-code) on the host (the reviewer
  uses your normal `claude` login).
- One credential for the agents, as an environment variable — **exactly one** of:
  - `CLAUDE_CODE_OAUTH_TOKEN` (a Claude Pro/Max subscription; create it with
    `claude setup-token`), or
  - `ANTHROPIC_API_KEY`.

## Install

```sh
pipx install seam-merge                   # or: uv tool install seam-merge
colima start                              # or start Docker another way
seam image build                          # the sandbox image: python + pytest + Claude Code

# set the credential without it landing on screen or in shell history
read -s "CLAUDE_CODE_OAUTH_TOKEN?token: " && export CLAUDE_CODE_OAUTH_TOKEN
```

Never commit the credential; `.env` and `*.local.*` are gitignored.

The package is `seam-merge` on PyPI (`seam` is an unrelated project); it installs the
`seam` and `seam-mcp` commands and has no Python dependencies.

## Quick start: the two v1 cases

The examples live in this repository, so clone it first
(`git clone https://github.com/sc0Vu/SEAM && cd SEAM`).
[examples/greeter](https://github.com/sc0Vu/SEAM/blob/main/examples/greeter/README.md) is a four-file repo with two plans:
case 1 (two disjoint tasks → both merge, zero human touch) and case 2 (a deliberately
faulty plan whose tasks conflict semantically → one merges, the other is escalated).

```sh
examples/greeter/make_repo.sh ~/seam-demo/case1
seam run --repo ~/seam-demo/case1 --plan examples/greeter/case1.json \
    --state-dir ~/seam-demo/case1-state --budget-usd 3 --workers 2
seam status --state-dir ~/seam-demo/case1-state
```

SEAM moves the target branch itself, so run it on a **dedicated clone** whose target
branch is not checked out (`make_repo.sh` leaves `HEAD` detached). Starting from an
empty repository? `seam plan` works as is; before `seam run`, give it a first commit
and free the branch: `git commit --allow-empty -m "initial commit" && git checkout --detach`.

## Commands

| command | what it does |
|---|---|
| `seam clarify --repo R --goal "…" --out d.json` | before planning: lists what the goal leaves open (e.g. 2D or 3D, offline or online) with recommended defaults, plus facts read from the repo. Answer in the file; unanswered questions take the default |
| `… --stack "Python 3.12; pygame 2.6"` (on `clarify` and `plan`) | fix the target's environment and versions: never asked about, planned to, and recorded. The sandbox image must provide them (build one with the toolchain and pass `--image`), or use `--unsafe-host` |
| `seam plan --repo R --decisions d.json --out plan.json` | plan to the answered decisions (recorded in the plan; defaults marked as defaults) |
| `seam plan --repo R --goal "…" --out plan.json` | the LLM planner drafts a plan from a goal in prose (read-only, in the sandbox) and writes it for you to review or edit |
| `seam plan --repo R --base plan.json --goal "…" --out plan2.json` | revise an existing plan (e.g. one you edited) instead of starting over: keeps its tasks unless the goal needs them changed, adds what it asks for, and lists every task removed, changed or added. With `--out` the same file as `--base`, it revises in place and keeps the old version as `plan.prev.json`. The goal is added to the base's goal text; `--fresh-goal` makes it replace that text instead (the build loop does this for each new milestone) |
| `seam run --repo R --plan plan.json` | load the plan and run the team until nothing more can progress |
| `seam run --repo R` | resume the tasks already in the state dir |
| `seam run ... --merge-style rebase` | land each task as its own commits replayed onto the target (linear history, no merge commit); the full suite runs on exactly that. Also on `loop` (changeable when it continues) and MCP `merge_style`. Default `merge` |
| `seam run ... --worker-network` | UNSAFE, opt-in: workers can reach the internet and use web search and fetch (warned every launch; also on `loop`, `seam-mcp`, `seam-ui`, never settable by a client) |
| `seam add-goal --plan plan.json` | load a plan without running it |
| `seam evaluate --repo R --plan plan.json [--out e.json]` | judge a plan on the merged target: each merged task's acceptance test runs there in the sandbox; lists what is broken, not done or unchecked, plus untested tasks and workers' proposals (no model calls) |
| `seam research --question "…" --out r.md` | web research for a plan: a researcher with web search and fetch only, no repository, no shell; `seam plan --research r.md` uses it. A loop's `## research …` milestone runs it |
| `seam deps verify --dir <checkout>` | check vendored files against `seam.deps.json`. A plan may include a `vendor` task: SEAM downloads the file and pins its sha256 in the plan for you to approve, then writes it itself; no agent downloads anything |
| `seam loop --repo R --plan plan.json --budget-usd 5` | the build loop: run, evaluate, revise the plan from the gaps, wait for your approval (`seam loop --approve`), repeat until complete. Escalations pause it, and so does a test that has never passed even after a fix (drop it with `--drop-test key@goal` if it is wrong); it stops on the budget, `--max-rounds`, or when a revision makes no progress, naming the gaps. `--notify CMD` (or `$SEAM_LOOP_NOTIFY`) runs your command when it waits, ends or fails. `--auto` skips the approval (unmeasured). Starting on a loop's revision plan (`plans/<goal-id>.json`) picks the goal it was loaded as. `--roadmap road.md` (each `## title` a milestone, re-read every milestone, so add features while it runs) and `--grow N` (then the lead chooses up to N milestones itself) keep it going past a complete plan; each milestone plan waits for approval too. `--status`, `--stop`. One real loop so far (greeter, 2 rounds, ~$0.13) |
| `seam status` | task states, the merge slot and queue, escalations, cost and tokens |
| `seam proposals [--out goal.txt]` | draft a goal from the bugs workers set aside instead of fixing out of scope; agent-written, so read it before `seam plan` |
| `seam logs --task N [--all]` | a task's worker transcript, readable: each file the agent read or edited, each command and what came back, its messages, and the result with cost (seam-ui streams it live) |
| `seam inspect --task N` | one task: branch, diff, every run with its cost, rejection notes |
| `seam resolve --task N` | requeue an escalated task whose branch a review approved (it escalated at merge); the full suite still runs |
| `seam rework --task N --notes "…"` | send an escalated task back to a worker with your guidance |
| `seam rereview --task N` | after fixing the sandbox image, review a task whose tests could not run in it |
| `seam rereview --task N --allow-test PATH::NAME` | the gate refused a rewritten existing test the plan should have allowed (e.g. one pinning a value the task changes): allow it and review the branch again. Also on `rework`; MCP `allow_tests` |
| `seam cancel --task N` | cancel a task and everything that depends on it |
| `seam amend --from-goal A --plan new.json` | change direction: cancel goal A's unstarted tasks, keep merged and in-flight work, load the new plan; A's spend counts toward the new goal's budget |

Commands that change task state refuse to run while another one (usually a `run`)
holds the state dir, so a human ruling never races a running team.

Before any agent starts, `run` runs `--suite-cmd` on the target's committed tree in the
sandbox and refuses if it fails, at no model cost. Nothing can merge into a red target.
Typical causes: the image lacks the project's toolchain (build one with it and pass
`--image`), or files the build needs are untracked or gitignored (SEAM tests commits).

All take `--state-dir` (default `./.seam`). Useful `run` options:

| option | default | meaning |
|---|---|---|
| `--target` | `main` | the branch SEAM merges into |
| `--workers` | 2 | workers per task type |
| `--budget-usd` | 5 | ceiling for the goal, including earlier runs of it; no new agent run starts once it is spent |
| `--run-budget-usd` | 1 | ceiling per worker run |
| `--token-cap` | 2,000,000 | metered tokens the credential proxy forwards for all workers of the run (cache reads count a tenth) |
| `--suite-cmd` | `python -m pytest -q` | the FULL suite run on every merged tree |
| `--model`, `--reviewer-model` | Claude Code's default | models for workers / reviewer |
| `--review-context` | `whole` | `focused` sends large files as an outline plus the code the diff touches (cheaper, less tested) |
| `--author` | the repo's git `user.name <user.email>` | who the run's commits are authored by |
| `--review-probes` | off | the reviewer also writes adversarial pytest probes; any failure rejects (see Results) |

A plan is JSON: a `goal` and `tasks`, each with `key`, `type`, `description`,
`spec_ref` (the contract it implements), `file_scope` (globs, including its tests),
`blocked_by` (task keys that must merge first), `test_cmd`, and optionally
`acceptance` (`{scenario, code}`: a pytest file checking the task's visible behavior;
it must fail on today's code, and workers never see it), a top-level `spec`
(markdown), and `may_change_tests` (existing tests, `path::name`, the task may rewrite because it
deliberately changes their behavior; the review gate rejects any other rewrite). See
[examples/boltons/plan2.json](https://github.com/sc0Vu/SEAM/blob/main/examples/boltons/plan2.json).

**Cost.** On a subscription, the `$` figures are Claude Code's reported
API-equivalent cost and count against your plan's usage limits; with an API key they
are billed. Measured so far: greeter case 1 ≈ $0.05, boltons goals $0.67–$1.35
(see Results). `run` prints cost and tokens by role; `inspect` per run.

**Commits.** You are the author of what your run merges (`--author`, else your git
`user.name`/`user.email`; `SEAM merge engine` if neither is set), and SEAM is the
committer. Each task commit credits the models that wrote it with `Co-Authored-By`,
and the trailers say which worker ran them: `git log --grep 'SEAM-Worker: backend-2'`.

## Use it from your coding agent (MCP)

`seam-mcp` exposes SEAM as MCP tools: `environment` (versions, sandbox, credential
name, limits), `status`, `inspect`, the rulings
(`resolve`, `rework`, `rereview`, `cancel`), clarify (`clarify`, `show_decisions`,
`answer_decisions`), plans (`list_plans`, `draft_plan`, `save_plan`, `show_plan`),
`amend`, `run`, `evaluate`, the build loop (`loop_start`, `loop`), and the background
jobs (`list_jobs`, and `job` for one job's log).
It is a plain stdio MCP server, so any MCP client can drive SEAM: plan, run, watch,
and rule on escalations from the agent you already use.

In Claude Code, the `seam-build` skill (`.claude/skills/seam-build/`) teaches the agent
the workflow: clarify, plan, `seam loop` with a roadmap, and handing escalations to
you rather than ruling on them.

**Claude Code** (tested):

```sh
claude mcp add seam -- seam-mcp \
    --state-dir ~/seam-demo/x-state --repo ~/seam-demo/x --max-budget-usd 3
```

**Claude Desktop** (tested), **Cursor**, **Gemini CLI** and most other clients take
the same `mcpServers` JSON, each in its own file (`claude_desktop_config.json`,
`.cursor/mcp.json` or `~/.cursor/mcp.json`, `~/.gemini/settings.json`):

```json
{
  "mcpServers": {
    "seam": {
      "command": "seam-mcp",
      "args": ["--state-dir", "/home/you/seam-demo/x-state",
               "--repo", "/home/you/seam-demo/x", "--max-budget-usd", "3"]
    }
  }
}
```

**Codex CLI** uses TOML in `~/.codex/config.toml`:

```toml
[mcp_servers.seam]
command = "seam-mcp"
args = ["--state-dir", "/home/you/seam-demo/x-state",
        "--repo", "/home/you/seam-demo/x", "--max-budget-usd", "3"]
```

Use absolute paths, and give the full path to `seam-mcp` if the client does not
inherit your shell's `PATH`. Tested: Claude Code, Claude Desktop, and the official
`mcp` Python client. The others follow each client's documented MCP setup but have
not been run against SEAM yet; please report what you find.

Limits are set here, at launch, not by the client: one state dir, the repos a client
may plan or run on (`--repo`, repeatable), and the most a single run or plan may spend.
Every spending call must also give its own `budget_usd`. `run` and `draft_plan` start
`seam` in the background, and `run` holds the state dir's writer lock as usual. The
server inherits its environment from the client that starts it, so export the
credential in the shell you start the client from; don't put it in the MCP config.
`seam-mcp` opens no network port. To work remotely, use your client's own remote access
(e.g. Claude Code's Remote Control).

**Try the tools by hand: `seam-ui`.** A local web page that starts the real `seam-mcp`
and drives it over stdio, as an MCP client would. It opens on **Start here**: the five
steps from an idea to merged code in plain words (describe, answer, review the plan,
build, watch and decide), a glossary, and the one thing to do next, worked out from
the loop, the tasks and the jobs (a task waiting for your ruling comes first). Every
tool is listed under a plain label with its code name below; menu groups fold, and ☰
hides the menu. Each view has its own URL (e.g. `…&view=inspect&task=32`), so reload,
Back and bookmarks return to it; a link opens a read-only view, never one that spends
or rules. It has a form for every tool, a plan
editor (show a plan, edit it by hand or have Claude revise it in place, validate and
save, then run it), a decisions form (answer what `clarify` asked, then draft a plan
from the answers), ruling buttons on
`inspect`, job logs and worker transcripts that stream live (WebSocket), a toast and
a desktop notification (after "Notify me") when a job finishes or fails, a task
escalates or merges, or the build loop starts waiting for you or ends, a loop panel,
auto-refreshing `status`, a call history, and a setup bar
(seam, Claude Code and Python versions, the sandbox and whether it is up, which
credential is set; anything missing, and unsafe-host mode, in red). It asks before any
call that spends or rules.

```sh
seam-ui --state-dir ~/seam-demo/x-state --repo ~/seam-demo/x --max-budget-usd 3
```

It takes the same launch limits, passed straight to `seam-mcp`. It listens on
127.0.0.1 only. Every API call needs the random token in the URL it prints, and a
Host header naming the loopback address.

### Other agents doing the work

The agent you drive SEAM *from* can be anything that speaks MCP. The agents that do the
work *inside* SEAM are Claude Code today: workers, the reviewer and the planner, each
behind its own interface (`Worker`, `Reviewer`, `Planner`; invariant 8). Pick any
Claude model per role:

```sh
seam plan --model claude-fable-5-2 ...                       # the planner
seam run  --model claude-sonnet-5-5 --reviewer-model claude-opus-5-5 ...
```

Another runtime (Codex CLI, Gemini CLI, Aider, ...) needs two things, neither built
yet: an adapter in `seam_merge/workers/` implementing `Worker.run(task, worktree) ->
WorkerResult` (edit only inside the worktree and the task's file scope, run in the
sandbox, report cost), and credential-proxy support for that vendor's API, which
today forwards only Anthropic's Messages API (doc/architecture.md §10). Without the
second, the agent would need the real key inside its container, which SEAM refuses
(invariant 13).

## Results

2026-10-30 to 2026-11-12, Claude Code workers, Opus 5.5 reviewer; full detail and caveats in
[doc/architecture.md §8, §11, §12](https://github.com/sc0Vu/SEAM/blob/main/doc/architecture.md).

| run | outcome |
|---|---|
| greeter case 1 (1 and 2 workers) | both tasks merged, zero touch; two workers ran in parallel |
| greeter case 2 | semantic conflict caught by the merge-time suite and escalated; `main` never broke |
| boltons-bench-1: 8 independent features | 8/8 merged, 0 escalated; `master` 807 tests green; $0.67 |
| boltons-bench-2: 5 tasks with dependencies and a shared file | 5/5 merged in the right order; the reviewer rejected 2 real bugs, both fixed on retry; $1.35 |
| LLM planner on the bench-2 goal | 2-task plan with the right dependency; found the coupling on its own; $0.07 |
| that plan, run unedited | 2/2 merged, 0 escalated — but 2 test-passing defects shipped (one inherited from a boltons bug); $0.47 |
| LLM planner on the bench-1 goal, run unedited | same 8-task plan as the hand-written one; 8/8 merged, 0 escalated; probes found 1 defect, inherited from a boltons bug that bench-1's hand-planned run also hit; $1.44 |
| replay rerun with the existing-test guard and claim probes | 13 tasks, 12 merged, 1 escalated (r1 again, again a correct branch); 27/27 hidden target tests where work merged; 0 regressions; $2.73 |
| replay: 7 merged boltons fixes, goals from contributor PRs, judged by the maintainers' hidden tests | 15 tasks, 14 merged, 1 escalated (a false escalation: its branch was correct); 27/27 hidden target tests pass where work merged; 1 silent API break, caused by a wrong planner contract that the reviewer enforced; $2.91 |

What these do **not** show:

- **An escalation rate on real code.** One real-code task has escalated (1 of 38), and
  it was a false escalation. The replay goals come from outside the project, but the
  sample is 7 goals; too few to call a rate.
- **That merged means correct.** Behavioral probes, run after the fact, found
  test-passing defects on master after both LLM-planned runs.
- **A reliable reviewer.** Re-reviews showed a single LLM review let a significant,
  test-passing bug through about half the time. Adversarial probe tests caught 4/4
  buggy versions but also falsely rejected 3/4 correct ones (their assertions encoded
  pre-existing quirks of the original code), so probes stay opt-in.
- **Anything statistical.** Each result is 1–3 runs.

## Layout

```
seam_merge/       the import package (PyPI: seam-merge)
  coordinator/   the lead: plans → tasks, scope rulings, budget; Planner interface
  planners/      planner runtime adapter (Claude Code)
  engine/        task state machine, git ops, the serialized merge engine, orchestrator
  workers/       Worker interface + Claude Code adapter
  reviewer/      the review gate + Claude Code reviewer adapter
  sandbox/       Docker sandbox, credential proxy, sandbox image
  store/         sqlite task store: atomic claim, single merge slot, run accounting
  cli.py         `seam`: plan | run | add-goal | amend | status | inspect | resolve | rework | cancel
  mcp_server.py  `seam-mcp`: the same, as MCP tools over stdio
examples/        greeter (v1 cases), boltons (real-repo benchmarks)
doc/             architecture.md — the design and every measurement
```

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest && .venv/bin/ruff check .
```

Releases: bump `version` in `pyproject.toml`, add a `CHANGELOG.md` entry, then push a
`v<version>` tag; `.github/workflows/release.yml` publishes to PyPI.

The engine, coordinator and state machine import no model runtime, so they are
unit-tested without model calls; the Docker tests run when a daemon is available.
Rules for changes (tests and docs in the same change, keep `doc/architecture.md` in
sync, one logical change per commit) are in [CLAUDE.md](https://github.com/sc0Vu/SEAM/blob/main/CLAUDE.md).

## License

SEAM is licensed under the **GNU Affero General Public License v3.0 only**
(`AGPL-3.0-only`); see [LICENSE](https://github.com/sc0Vu/SEAM/blob/main/LICENSE). If you distribute SEAM or a modified
version, or let others use a modified version over a network, you must make its
source available under the same license.
