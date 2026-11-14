# SEAM progress log

Last updated: 2026-11-13. State: released **seam-merge 0.2.3** on PyPI (tag v0.2.3);
399 tests passing, ruff clean. Design and every measurement: `doc/architecture.md` (§8, §10–§12).

## Done

### v1 milestone (CLAUDE.md) — met
- Engine: task state machine, sqlite store with atomic disjoint claim and single
  merge slot, glob-overlap scopes, crash-safe merge engine, orchestrator.
- Lead (hand-written plans), Claude Code worker and reviewer adapters, Docker sandbox,
  CLI (`plan`, `add-goal`, `run`, `status`, `inspect`).
- Greeter case 1 (happy path) and case 2 (escalation) pass with real agents; case 1
  also with 2 parallel workers.

### Safety
- Credential proxy: workers and the planner run on an internal Docker network and get
  a placeholder token; only the proxy holds the real one and forwards only
  `POST /v1/messages` and `count_tokens`. Isolation tested with real containers.
- `--pull never` on every container (no implicit image pulls).
- Interpreter byproducts (`__pycache__`, `*.pyc`, `.pytest_cache`) never staged.
- Proxy token cap (`--token-cap`, run 2M / plan 500k): meters response usage (cache
  reads at 1/10), refuses generation with 429 once spent.
- Linux: containers run as the host uid:gid with HOME=/tmp.

### Human in the loop
- `seam resolve | rework | rereview | cancel` for escalated tasks; resolve refused unless a
  review approved the branch as-is (invariant 5). Rulings recorded as `human` runs.
- Writer lock (`flock`) on the state dir: every state-writing command; `status` shows
  the holder.
- `seam-mcp`: the CLI as MCP tools over stdio; state dir, repos and per-call
  spend cap fixed at launch. Checked against the official mcp 2.3.0 client.
  A job's exit is logged by the job's own process, so `job` reports it even after
  the server exits or restarts (lost before: found in the case 2 run below).
- Owner decision 2026-11-11: no AI resolver for escalations; keep the current design.
- Worker proposals (`.seam-proposals`): a bug found outside the task is set aside, not
  fixed out of scope; the reviewer judges the deferral; `status` / `inspect` list them;
  `seam proposals` drafts them as a goal for a human to edit (never planned from
  automatically).

### Robustness
- Denied scope requests stored with the task (`pending_scope`), retried after restart.
- A goal's budget resumes from the `runs` table, so restarting `run` never resets it.
- A task whose tests cannot run in the sandbox (exit 125-127: image lacks a tool)
  escalates at once without spending an attempt; `rereview` re-sends the unchanged
  branch to review, allowed only after that environment failure.
- `run` checks the full suite on the target before loading or spending, and refuses a
  red target. When a merged tree fails, the engine also tests the target alone, so a
  broken target is not reported as a semantic conflict.
- Task branches `seam/<namespace>/task-<id>`, one namespace per state dir; merged
  branches deleted, escalated ones kept; tasks stuck in `claimed` started again.
- Empty repositories: `plan` from an empty snapshot; `run` names the one command it
  needs first; "no tests collected" passes the starting check only.

### Accounting and cost
- `runs` table: cost, tokens (input / cache read / cache write / output), review
  notes and probes per agent run; shown by `run`, `status`, `inspect`.
- Worker tools limited to Bash/Edit/Glob/Grep/Read/Write (−45% input tokens).
- Reviewer: rules as system prompt, host settings/plugins not loaded, prompt caching
  off, one-sentence approvals.

### Review gate
- Reviewer gets the changed files' original text (whole by default;
  `--review-context focused` opt-in).
- Adversarial probe tests (`--review-probes`, opt-in): reviewer writes pytest probes,
  the gate runs them in the sandbox, any failure rejects.
- Existing-test guard: a change that deletes, rewrites or silences (skip/xfail, early
  return) a pre-existing test is rejected before tests or a model run, unless the task
  lists it in `may_change_tests`.

### AI lead
- `Planner` interface (`coordinator/planner.py`), sandboxed Claude Code planner
  (`planners/claude_code.py`, read-only tools, structured output), `seam plan`.
- Plans validated by `plan_from_dict`, same rules as hand-written plans.
- Checks at the plan checkpoint (`seam plan`): claim probes run on the untouched code
  (failures reported), statements about current behavior with no probe flagged
  UNCHECKED, and each `test_cmd` compared with `--suite-cmd` (missing doctest flags).
- `seam plan --base`: revise an existing plan; departures from the base reported
  (`plan_changes`). One trial (2026-11-13, a from-scratch web game, empty repo): a
  2-task plan with a hand edit, revised to add docs and a Pages workflow; both base
  tasks kept byte-identical, 2 tasks added, report matched ($0.03 + $0.05). n=1, on
  an empty repo: not yet tried where the goal forces a base task to change.
- `seam plan --base` after a run: merged tasks left out (matched by `plan_key`),
  escalated ones kept and flagged, a running goal refused. Unit-tested; no real run.
- Rate-limited runs (429/529) back off instead of counting attempts; hard limits stop
  dispatch. Detection checked against real Claude Code output from a fake 429
  upstream; not yet seen in a real rate-limited run.

### Project
- README, AGPL-3.0-only license, GitHub Pages site (`site/`, deploys on push),
  CI (ruff + pytest on 3.11–3.13, plus a sandbox-image job).
- Commit trailers `SEAM-Task` / `SEAM-Worker` / `SEAM-Attempt`.
- Commit identity (2026-11-12): author = the operator (`run --author`, else git
  user, else SEAM), committer = SEAM; task commits add `Co-Authored-By` per model
  the worker used. No GitHub account for SEAM (a GitHub App once it pushes).
  Seen on real agent output in greeter case 2 (2026-11-12).
- Lead refuses to load the same goal twice; scope requests count toward the retry
  bound.

### Release 0.2.3 (2026-11-13)
- `seam proposals`: a draft goal from workers' proposals.

### Release 0.2.2 (2026-11-13)
- Empty repositories: `plan` plans from an empty snapshot; `run` refuses with the one
  command that fixes it; empty trees export; "no tests collected" passes the baseline
  only. Reported by the owner (`rev-parse main^{commit}` on an empty repo).
- `seam plan` flags statements about current behavior with no probe (UNCHECKED), and
  test_cmds missing the full suite's doctest flags (`--suite-cmd`, told to the planner).

### Release 0.2.1 (2026-11-12)
- Task branches namespaced per state dir (`seam/<ns>/task-<id>`); merged ones deleted;
  tasks stuck in `claimed` are started again. Found by asking whether `--target`
  changes branch names: two state dirs on one repo collided on `seam/task-1`.

### Release 0.2.0 (2026-11-12)
- Existing-test guard, claim probes in `seam plan`, worker proposals; see CHANGELOG.

### Release 0.1.0 (2026-11-12)
- `pipx install seam-merge`; commands `seam`, `seam-mcp`; import package `seam_merge`
  (`seam` on PyPI is an unrelated SDK). `seam image build` builds the sandbox image
  from the packaged Dockerfile (Claude Code 2.1.312 pinned).
- CI tests the installed wheel with the source tree moved away. That test found the
  credential proxy failed for installs outside `$HOME` under colima (fixed: source
  passed inline instead of bind-mounted).
- Releases: bump version + CHANGELOG, push `v<version>`; `release.yml` publishes via
  PyPI trusted publishing (no stored token) and creates the GitHub release.

## Results (single runs; bench and greeter goals author-chosen, replay goals not)

| run | outcome | cost |
|---|---|---|
| greeter case 1 | 2/2 merged, zero touch | ≈ $0.05 |
| greeter case 2 | semantic conflict escalated, main never broke | $0.21 |
| boltons-bench-1: 8 independent features | 8/8 merged, 807 tests green | $0.67 |
| boltons-bench-2: 5 dependent tasks | 5/5 merged in order; 2 real bugs rejected and fixed | $1.35 |
| LLM planner on the bench-2 goal | sound 2-task plan, found the coupling unaided | $0.07 |
| that plan, run unedited | 2/2 merged, 0 escalated, 782 tests green — **but 2 real bugs shipped** | $0.47 |
| LLM planner on the bench-1 goal, run unedited (bench4) | same 8-task plan; 8/8 merged, 806 green; probes: 1 inherited defect | $1.44 |
| replay: 7 merged boltons fixes (goals from contributor PRs, maintainers' hidden tests) | 15 tasks: 14 merged, 1 false escalation; 27/27 hidden target tests where merged; 1 silent API break from a wrong planner contract | $2.91 |
| replay rerun with the existing-test guard + claim probes | 13 tasks: 12 merged, 1 false escalation (r1 again); 27/27 hidden where merged; 0 regressions | $2.73 |
| replay r3 rerun (guard + `may_change_tests`) | merged first try, 3/3 hidden, no regression (the original run broke the API) | $0.21 |
| replay r1, the plan that escalated, rerun with proposals | merged first try, 1/1 hidden; the side bug recorded as a proposal (1 controlled trial) | $0.12 |
| greeter case 2, driven entirely over MCP (2026-11-12) | farewell merged; rename escalated as a semantic conflict, main never broke; cancelled over MCP | $0.12 |

## Key findings
- **The review gate is the weak point.** A single LLM review let a significant,
  test-passing bug through about half the time; the LLM-planned run shipped two
  such bugs (stale `qp`/`query_params` on URLs returned by the new query methods;
  `setlist(nan, …)` silently dropping values) past tests, review and the merge suite.
- **Probe tests catch those bugs** (4/4 buggy versions) **but falsely reject 3/4
  correct ones**: the probes asserted pre-existing quirks of the original code.
- **Escalation rate alone is misleading**: a run can merge everything and still ship
  defects. A silent-defect check is needed alongside merged / needs_human.
- First real-code escalation (replay r1), and it was false: the branch was correct.
  It recurred in the rerun; with worker proposals the same plan merged first try.
- With the 2026-11-12 guards, the full replay rerun had 0 regressions (vs 1), but
  the guards were shaped on those same 7 goals: not yet an independent result.
- Replay (independent goals): the planner decomposes well; its *contract* is the weak
  point. r3's planner invented "missing source raises", the reviewer enforced it, the
  worker rewrote an existing test to match, and an API break merged. r1's planner
  added an unrequested test that led to a 3-rejection loop; the worker had no way to
  propose the side bug as a separate task.
- boltons' `qp` alias discards in-place `query_params` edits when read; all three URL
  features (bench-1, 3, 4) fell into it, and no review caught it. It accounts for one
  of bench-3's two "real bugs" too (root cause predates SEAM).

## Open issues
- Reviewer reliability: a single LLM review let a test-passing bug through about half
  the time in bench-1..3. Since then the replay found no silent defect beyond r3's,
  which the existing-test guard now blocks; still a handful of runs.
- A compromised agent can still spend quota through the proxy up to `--token-cap`
  (enforced and documented; nothing further planned).
- Claim probes cover about half the tasks; unprobed statements are only flagged
  (UNCHECKED), by a wording heuristic with a known false alarm (a parameter named
  `keep`).
- The lead is measured on one codebase (boltons). Every guard added on 2026-11-12 was
  shaped on the same 7 replay goals.

## Pending decisions (owner)
- Probe adjudication (one extra reviewer call to judge a failing probe): deferred
  2026-11-11.
- Second-codebase replay benchmark: skipped 2026-11-12. It is what would justify
  plan-and-run in one step (unattended planning), which stays off until then.
- Docker images on this machine (disk ~2.5 GB free): `seam-sandbox-go` (2.41 GB),
  `golang:1.25-bookworm`, `docker:cli`, `python:3.11-slim`, `prijsvink-api`; keep
  `seam-sandbox` and `python:3.13-slim` (tests use them).
- `gh auth login`: the CLI token is still invalid (2026-11-13). CI status is read
  through the public API meanwhile, which is enough for releases.

## Next
1. **Second-codebase benchmark** (when the owner wants it): generalize
   `examples/boltons-replay/replay.py` beyond boltons, pick 6-8 recent merged fixes
   from another Python project, same controls, ~$3-5. Measures the lead on goals it
   was not tuned on.
2. **Plan-and-run in one step**, only after 1 shows the lead holds up off boltons.
3. Probe adjudication, if the owner reopens it.

Done since the last list (2026-11-12/13): the three replay gaps (existing-test guard
+ `may_change_tests`, claim probes, worker proposals); branch namespaces and stranded
`claimed` tasks (0.2.1); empty repositories, UNCHECKED claims, test_cmd vs suite
(0.2.2); `seam proposals` (0.2.3); greeter case 2 over MCP; GitHub Pages is live
(https://sc0vu.github.io/SEAM/).

## Spend
2026-11-13: $0 (no model runs: fixes, checks and releases 0.2.2-0.2.3).
2026-11-12: $7.06 = $0.12 (greeter case 2 over MCP) + $2.91 (replay benchmark, 7 goals)
+ $0.21 (r3 rerun) + $0.72 (two claim-probe re-plans) + $2.73 (full replay rerun) +
$0.37 (r1 proposal trials). (A running total of $9.79 reported in-session counted the
rerun twice; $7.06 is the sum of the items.)
2026-11-11: $1.44 (bench4 planning $0.08 + run $1.36).
Before: ≈ $6 API-equivalent so far (subscription usage): $2.72 in run records (bench1 $0.67,
bench2 $1.35, bench3 $0.47, token-measurement runs $0.24), plus ≈ $0.80 of greeter runs
from before run recording, $0.07 planning, and ≈ $2.40 of reviewer measurements made
outside runs (probes $1.48, context re-reviews ≈ $0.90). The last two are estimates.
