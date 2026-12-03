# Changelog

## Unreleased

- **`rereview --allow-test PATH::NAME`** (and on `rework`; MCP `allow_tests`). When
  the review gate refuses a rewritten pre-existing test that the plan should have let
  the task change, a human can now allow it; the branch is reviewed again in full.
  Before, no ruling could land such a task, only cancel it. `status` offers it.
- **`--merge-style rebase`** (run, loop; MCP `merge_style`; seam-ui). A task's own
  commits are replayed onto the target instead of a merge commit, so history stays
  linear. Both gates are unchanged: the full suite runs on the replayed tip, which is
  what lands. A commit that does not replay escalates. A loop can switch style when
  it continues. Default stays `merge`.
- **Fix: a loop started on a revision plan re-planned merged work.** A loop's
  revision `plans/<goal-id>.json` keeps the first plan's goal inside, so a new loop on
  it without `--goal` looked for its tasks under the wrong goal. It now uses the goal
  the file was loaded as, and says so.
- **The web, kept away from code-writing agents (doc §16).**
  - `seam research --question … --out r.md`: a researcher with only web search and
    fetch, over an empty directory (no repository, no shell), behind the credential
    proxy on an open network. `seam plan --research r.md` gives the report to the
    planner as data. In the loop, a `## research …` roadmap milestone runs it; every
    later plan gets the report. MCP: `research`, `show_research`, `draft_plan`
    `research`.
  - Vendored dependencies: the planner may plan a `vendor` task (url, version, dest,
    license); `seam plan` downloads it over https and pins its sha256 in the plan for
    you to approve; SEAM writes it and `seam.deps.json` (no model), and the review
    gate rejects any other change to a pinned file. `seam deps verify` re-checks a
    checkout.
  - `--worker-network` (run, loop, seam-mcp, seam-ui; UNSAFE, opt-in, warned): workers
    reach the internet and get web tools. `--offline` turns off research and
    downloads.
- **A stopped loop says what failed, and can tell you.** A "no progress" stop now
  names its gaps (test, kind, first line of the error); for an earlier round's test
  it says the test may be obsolete and how to drop it. `seam loop --status` lists the
  last evaluation's blocking gaps, and seam-ui's loop panel offers "Drop test…" for
  them. `seam loop --notify CMD` (or `$SEAM_LOOP_NOTIFY`) runs your command when the
  loop waits, ends or fails, with no browser open, e.g. on macOS:
  `SEAM_LOOP_NOTIFY="osascript -e 'on run a' -e 'display notification (item 1 of a) with title \"SEAM\"' -e 'end run'"`.
- **Fix: seam-ui's Tasks overview showed Inspect buttons for only the first 40
  tasks**, so newer ones (task 41 on) had none. Every task gets one now, newest first.
- **Fix: a second loop in a state dir collided with the first one's names.** It
  named its revision `<goal>-r2` like the first loop had, overwrote that loop's plan
  file and failed with `GoalAlreadyLoaded`. A new loop now picks an unused name, and
  a revision skips goal ids and plan files already taken (`-r2-b`, ...), so a loop
  stuck this way continues.
- **The loop pauses on a test that may be wrong** instead of stopping "no progress":
  when every gap left is an acceptance test that has never passed, even after a
  revision aimed at it merged, it names the tests and waits. `seam loop --drop-test
  key@goal --why "…"` (MCP `loop` `drop_test`, a button in seam-ui's loop panel) is
  your ruling that one is wrong: it stops running and the loop re-checks; it also
  reopens a stopped loop. Found in a real loop whose round-9 test registered a name
  the code rightly refuses.
- **seam-ui notifies on task and loop changes**, not only on jobs: a task that
  escalates (click opens it), tasks that merge, and a build loop that starts waiting
  for approval, pauses, finishes or stops. Checked every 15 s while the page is open;
  what was already so when the page opened is not announced.
- **seam-ui views have URLs**: the address names the open view and its key field
  (`#token=…&view=inspect&task=32`), so reload, Back and bookmarks return there. A
  link runs only read-only views; tools that spend or rule only get their form filled.
- **A cancelled or escalated task tells the next revision why**: its `not done` gap
  carries the human's ruling notes and the escalation note. Before, the planner saw
  only "state: cancelled" and, under `--auto`, could plan the same mistake again.
- **seam-ui "Start here"**: the page now opens on a guide for newcomers: the five
  steps from an idea to merged code, a glossary, and the next thing to do (a task
  waiting for your ruling, a running job, a loop waiting for approval, ...). Tools
  are listed under plain labels (e.g. "Start building", with `loop_start` below).
  Each menu group folds (click its heading), ☰ hides the whole menu, and both are
  remembered; the open tool's group always unfolds.
- **Live task and job lists in seam-ui**: Tasks overview and Background jobs refresh
  every 5 s by themselves (on by default; paused in a background tab), keep your
  scroll position, show when they last updated, and stay out of the call history.
- **`seam loop --status` works whatever the sandbox flag**: reading a loop started
  with `--unsafe-host` from a page launched without it was refused ("continue it the
  same way"); only continuing is.
- **seam-ui's notification button shows its state**: "Notify me", "Notifications on"
  (click to send a test) or "Notifications blocked" (with how to unblock). Before, it
  vanished after one click whatever the answer, even when the prompt was dismissed,
  and never showed when notifications were blocked.
- **`seam loop` grows past a complete plan**: `--roadmap road.md` builds your
  milestones (each `## title`) in order after the plan is complete. The file is
  re-read at every milestone, so you can add features while the loop runs, and a
  finished loop reopens when one is added. `--grow N` then lets the AI lead choose up
  to N milestones itself toward the vision (`--vision`, or the roadmap's preamble).
  Every milestone plan waits for `--approve` unless `--auto`, which warns again when
  combined with `--grow`. The round cap now counts per milestone. MCP `loop_start`
  and `loop` take `roadmap` (text), `grow` and `vision`. Tested with scripted steps
  only; not yet run with real agents. Example: `examples/greeter/roadmap.md`.
  seam-ui: "Add milestones…" on the loop panel opens the current roadmap to edit and
  continue; roadmap and vision are text areas; Resume covers the `grow` phase.
- **Loop milestones are planned from a fresh goal** (`seam plan --fresh-goal`):
  before, each milestone's goal was appended to every earlier one, so the prompt
  grew with each milestone and the next one was blurred. Fix revisions still extend
  the goal.
- **A `--roadmap`, `--grow` or `--vision` given to a loop paused on open
  escalations is now kept**; it was dropped.
- **Cancelling the last unfinished tasks no longer breaks the loop**: continuing it
  failed with "no unfinished tasks"; it now goes to evaluation, and the revision
  re-plans the cancelled work.
- **Notifications in seam-ui**: when a job finishes or fails while the page is open,
  a toast appears and, after "🔔 Notify me", a desktop notification; a failure says
  why, and clicking opens the job.
- **Worker transcripts**: each worker run is logged as it happens to
  `<state-dir>/logs/task-<id>-<time>-<worker>.jsonl` (Claude Code's stream-json).
  `seam logs --task N [--all]` and MCP `worker_log` show it readably, and seam-ui's
  `inspect` view streams it live. Accounting is unchanged.
- **`--unsafe-host` checks for pytest first**: a host `python` without pytest used to
  surface as "the full suite fails on main". `run` (pytest suite), `evaluate` and
  `loop` now stop before anything runs and print how to make a venv; `plan` and
  `clarify` warn.
- **Job logs are unbuffered** (`python -u`): seam-ui's live stream gets output as it
  happens (it waited for Python's buffer before), and an uncaught exception's own line
  is reported as the job's error even when stdout lands after it.
- **seam-ui loop panel:** a loop whose step failed (saved in its working phase) now
  shows "Resume (retry <step>)"; before, only Stop was offered.
- **Loop fixes from its first real run:** an acceptance test that cannot run pauses
  the loop for you to fix it (re-planning invented work); work that merged broken
  stays checked in later rounds until it passes; and a plan's acceptance code must
  be valid Python when loaded.
- **Live job logs in seam-ui**: a running job's log (plan, run, loop, ...) streams
  over a WebSocket as it is written, then the job's final state is shown. The token
  travels as a WebSocket subprotocol and the Origin must be the page's own. The plan
  editor also gains "Start loop…".
- **`seam loop`**: the build loop. Each round runs the plan, evaluates it on the
  merged tree (earlier rounds' passing acceptance tests included), revises the plan
  from the gaps, and waits for your approval (`--approve`); `--auto` skips that wait
  (unmeasured, warned). Escalations pause it; it stops when the plan is complete,
  on the budget (runs and revisions), on `--max-rounds`, or when a revision makes no
  progress. State lives in `<state-dir>/loop.json`, so `seam loop` continues where it
  was. First real loop (greeter): a hidden acceptance test caught a missing case,
  the revision fixed it, complete in 2 rounds for ~$0.13. Also over MCP (`loop_start`, `loop`) and as a
  loop panel in seam-ui; a client can use `auto` only if the server was launched with
  `--allow-loop-auto`.
- **`seam evaluate`**: judges a plan on the merged target. Each merged task's
  acceptance test runs on the merged tree in the sandbox; the report lists what is
  broken (with the failure), not done (the task's state), unchecked, untested, and
  what workers proposed, says whether the plan is complete, and writes the next
  revision goal. No model calls. Also as MCP `evaluate` and an "Evaluate on target"
  button in seam-ui's plan editor.
- **Fix (`--unsafe-host`):** on hosts with `python3` but no `python` (macOS), every
  `python -m pytest` (suite, claim and acceptance checks) failed with exit 127. Host
  commands now get a `python` link to `python3` when `python` is missing.
- **Spec and acceptance tests in plans**: the planner writes a `spec` (what it does,
  the shared interfaces, non-goals) and, per task, an `acceptance` scenario with a
  pytest file checking it. `seam plan` runs each acceptance test on today's code,
  where it must fail; one that already passes is flagged. Workers never see them.
- **Failed jobs say why**: `list_jobs` adds each failed job's error (e.g.
  `seam: PreflightError: docker not reachable ...`), `job` shows it in full above the
  log, and seam-ui shows both in red.
- **Fix:** planning a new project (an empty repository) no longer flags "unprobed
  claims": with no existing code, every flagged sentence was about new behavior.
- **`--stack`** on `clarify` and `plan` (and MCP/seam-ui): fix the target's
  environment and versions, e.g. `"Python 3.12; pygame 2.6"`. The clarifier does not
  ask about it, the planner builds to it, and the plan records it. The sandbox image
  must provide it.
- **MCP `environment`, and a setup bar in seam-ui**: seam, Python and Claude Code
  versions, the sandbox (engine running, image present, or UNSAFE host), which
  credential variable is set (name only), and the launch limits. The page shows
  anything missing, and unsafe-host mode, in red.
- **`seam clarify`**: before planning, the planner lists what a goal leaves open
  (for "make a car racing game": 2D or 3D, platform, offline or online, first-version
  scope, ...) with a recommended default and why, plus facts it read from the repo.
  Answer in the decisions file (an option or your own words); `seam plan --decisions
  d.json` plans to the answers, marks unanswered ones as defaults, and records them
  in the plan. First run: 7 sensible decisions for $0.03.
- **Clarify over MCP and in seam-ui**: `clarify`, `show_decisions`,
  `answer_decisions`, and `draft_plan` with `decisions`. The page shows the questions
  as a form and drafts a plan from your answers.
- **MCP `list_jobs`**: background jobs newest first, with state (running, finished,
  FAILED exit N), time of last output and what each job is (`plan test3`, `run c1
  on repo, cap $1.00`); `job` without an id returns the same. In `seam-ui`, each row
  has a button to watch or read the job, and a finished planning job can open its
  plan.
- **Fix:** two jobs started in the same second no longer write into one log.
- **MCP `list_plans`**: saved plans, newest first, with task count, save time and
  goal. In `seam-ui` it opens with a button per plan that loads it into the editor.
- **Revise a plan in place**: `seam plan --base p.json --out p.json` (MCP `draft_plan`
  with `base` = `name`) keeps the previous version as `p.prev.json` and only replaces
  the plan once planning succeeds. In `seam-ui`, the plan editor has a "Revise with
  Claude" box: your edits are saved first, then Claude revises the plan, and the page
  reopens it when the job ends.
- **`--unsafe-host` (opt-in, UNSAFE)** on `plan`, `run`, `seam-mcp` and `seam-ui`:
  for machines with no container engine. Agents and tests run on the host as you,
  with open network egress, and it warns every launch. Kept: every integration gate,
  an allowlisted env and separate HOME per command, and the credential proxy (a
  127.0.0.1 host process with the same token cap). An MCP client cannot turn it on.
- **Podman as the container engine**: `--runtime podman` on `plan`, `run` and
  `image build` (or `SEAM_CONTAINER_RUNTIME=podman`). Rootless Podman maps the host
  user with `--userns keep-id`; the proxy gets egress through a SEAM-made
  `seam-egress` network. Unit-tested; no real-agent run on Podman yet.
- **`seam-ui`**: a local web page for trying every `seam-mcp` tool by hand: draft,
  review and edit plans, run, watch jobs, inspect tasks and rule on escalations. It
  drives a real `seam-mcp` child over stdio with the same launch limits. It listens on
  127.0.0.1 only and needs the per-launch token from the URL it prints.
- **`seam plan --base plan.json`** revises an existing plan instead of starting over:
  `--goal` says what to add or change, the planner keeps the base tasks (your edits)
  unless the goal needs them changed, and every task removed, changed (with the
  fields) or added is printed and recorded in the plan (`plan_changes`). The plan's
  `goal_text` keeps the whole goal: the base's, then `Revision: …`.
- **Revising after a run.** `seam plan --base` looks the base's goal up in the state
  dir (`--base-goal` if it was loaded under another id): merged tasks are left out
  and the planner is told not to plan them again; escalated ones are kept and
  flagged; a goal still running is refused. Tasks now record their plan key
  (`plan_key`; older state dirs gain the column, but their tasks have no key).
- **Rate limits no longer escalate tasks.** A worker or review run the model API
  refused (429/529) used to count as a failed attempt, so a busy API could send
  sound tasks to `needs_human`, and hitting `--token-cap` escalated every task in
  flight. Such runs now count nothing: new runs pause with backoff (60 s doubling to
  15 min) and resume. The spend cap, a spend limit you set, the proxy token cap, or
  6 rate-limited runs in a row stop dispatch instead; `seam run` resumes later.
- **MCP `draft_plan` takes `base`**: the name of a saved plan to revise (names only,
  so a client cannot point the planner at a path outside the plans dir).

## 0.2.3 — 2026-11-13

- **`seam proposals [--out goal.txt]`** drafts a goal from the bugs workers set aside
  instead of fixing them out of scope, each labelled with the task it came from. It
  only drafts: the text is the workers' own, unverified, and a goal instructs the
  lead, so read and edit it before `seam plan`. `status` points to it.

## 0.2.2 — 2026-11-13

- **Empty repositories.** `seam plan` plans a from-scratch goal against an empty
  snapshot instead of failing at `rev-parse main^{commit}`. `seam run` refuses up
  front with the one command that fixes it (`git commit --allow-empty -m "initial
  commit" && git checkout --detach`), instead of clone-and-detach advice that cannot
  work on a branch with no commits. Empty trees export cleanly, and a pytest suite
  that collects no tests passes the starting check (only; merges stay strict).
- **Unchecked claims.** `seam plan` lists each task whose contract states current
  behavior ("existing", "unchanged", ...) without a probe to check it, as UNCHECKED,
  and records them in the plan (`unprobed_claims`).
- **Test commands vs the full suite.** `seam plan --suite-cmd` tells the planner what
  the merge suite runs and warns for a task with no `test_cmd`, or a pytest `test_cmd`
  missing the suite's doctest flags (it could pass review, then fail at merge);
  `seam run --plan` repeats the warning.

## 0.2.1 — 2026-11-12

Fixes for running more than one state dir on the same repository.

- **Task branches no longer collide.** They were always `seam/task-<id>`, and ids
  restart at 1 in every state dir, so a second goal in a fresh `--state-dir` (or a
  run on another `--target`) on the same repo failed with `git worktree add`, leaving
  the task stuck. Branches are now `seam/<namespace>/task-<id>`, with a random
  namespace kept per state dir. Merged branches are deleted; escalated ones are kept.
- **Tasks stuck in `claimed` are started again.** A task left `claimed` by a run that
  stopped early (a crash, or the collision above) was never picked up and held its
  files. The next `run` now starts it, reusing a surviving worktree.

Upgrading: existing state dirs gain a namespace on first use; tasks already in
progress keep their branches.

## 0.2.0 — 2026-11-12

Guards against the failures found by replaying 7 merged boltons fixes, goals and
judging tests written outside the project (`examples/boltons-replay/`). Every
measured result is still a handful of runs; see `doc/architecture.md` §12.

- **Existing-test guard.** The review gate rejects, before tests run or a model is
  paid, a change that deletes a pre-existing test, drops one of its original
  statements, or silences it (skip/xfail markers, an early return). A plan allows a
  deliberate behavior change per task with `may_change_tests`. In the replay a wrong
  contract plus a rewritten test had merged an API break with the suite green.
- **Claim probes.** `seam plan` asks the planner to back each statement about the
  code's current behavior with a small pytest probe, runs the probes on the untouched
  code in the sandbox, and reports any that fail, in the plan file (`claim_check`)
  and on the terminal, for the human to read before `run`.
- **Proposals.** A worker that finds a bug the task did not ask for describes it in
  `.seam-proposals` instead of fixing it out of scope; the reviewer judges the
  deferral, and `status` / `inspect` list the proposals. They never become tasks on
  their own: the lead stays the only task producer.
- **Benchmark.** `examples/boltons-replay/`: goals from contributor PRs, SEAM starting
  from the fix's parent, the maintainers' own tests as a hidden check. Rerun with the
  guards: 12 of 13 tasks merged, 0 regressions, 27/27 hidden target tests.

Upgrading: state dirs from 0.1.0 are migrated in place on first use, and 0.1.0 plan
files still load (the new fields are optional).

## 0.1.0 — 2026-11-12

First release on PyPI, as `seam-merge` (the `seam` name there is an unrelated SDK).
**Alpha, a research prototype**: every measured result is a handful of runs on repos
and tasks chosen by the author (see the README's Results); not for unattended use on
code you care about.

- **Engine.** Task state machine; sqlite store with an atomic, file-scope-disjoint
  claim and a single global merge slot; crash-safe serialized merge engine that
  escalates semantic conflicts (each branch green, the merged tree red) to a human.
- **Two gates before merge.** An independent reviewer runs the task's tests on its
  branch; the merge engine runs the full suite on the merged tree. Optional
  adversarial probe tests (`--review-probes`).
- **Lead.** Hand-written plans, or an LLM planner (`seam plan`) whose drafts pass
  the same validation. `seam amend` changes a goal's direction.
- **Human rulings.** `seam resolve | rework | rereview | cancel` for escalated tasks;
  `seam-mcp` exposes the CLI as MCP tools over stdio.
- **Safety.** Workers and every test run execute in Docker; agents never hold the
  real credential (a credential proxy does, with a token cap). `run` refuses a red
  target before any spend.
- **Commits.** Authored by the operator, committed by SEAM, models credited with
  `Co-Authored-By`.
- **Install.** `pipx install seam-merge`, then `seam image build` builds the sandbox
  image locally (Claude Code 2.1.312 pinned). macOS and Linux only.
