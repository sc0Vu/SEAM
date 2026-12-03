# Architecture — SEAM (Software Engineering Agent Merge)

> Living design doc. Source of truth for the architecture. CLAUDE.md is the
> always-loaded constitution; this file is the detail, read before working on the
> engine, state machine, merge/review protocol, or task schema. Keep it in sync with
> the code in the same change (per CLAUDE.md Definition of Done).

**SEAM** is a multi-agent system where one coordinator decomposes a goal into tasks
and many specialized agents implement them **in parallel on one real repository** —
each in its own git worktree — while an independent reviewer and a **serialized
merge engine** integrate their work. The novel component is the autonomous **review +
merge engine**; everything else is commodity we build on.

Design lineage: the coordination pattern (one planner, many stateless workers pulling
from a shared task queue, datastore-as-memory, proof-before-done) is borrowed from
autonomous pentesting agents (ARTEX), retargeted from pentesting — where workers
produce *append-only facts* that never conflict — to code, where workers edit
*mutable shared state* and conflicts are the central problem. So the whole design is
organized around *preventing* conflicts cheaply and *resolving* the rare residual
ones safely.

---

## 1. Substrate decision — own the engine, rent the workers

The parts you build *on* are commodities; the one thing nobody has built is the
autonomous integration engine. So: **own the coordinator + merge engine; treat the
worker runtime as pluggable.**

- **Worker runtime = pluggable.** A worker is any headless coding agent that, given a
  task + a git worktree, returns a diff. Behind one interface
  `Worker.run(task, worktree) -> WorkerResult` (`seam_merge/workers/base.py`), where the result
  is exactly one of a `diff` or a `scope_request` (globs it needs outside its
  file_scope — it stops rather than editing them, §5), plus optional `proposals`:
  separate work it found and set aside (§2, proposals). v1 = Claude Code headless;
  alternates = AgentScope `ReActAgent`, SWE-agent. No runtime specifics leak into the
  engine.
- **Isolation = git worktrees** — one worktree + branch per in-flight task.
- **Safety = a container sandbox** — all agent-written code and test runs execute in a
  container, never the host. A diff is data until it passes review + merge; its tests
  are untrusted code. Behind one interface `Sandbox.run(cmd, workdir, timeout) ->
  RunResult` (`seam_merge/sandbox/base.py`); v1 = `DockerSandbox`, a fresh `docker run --rm` per
  command with only the work dir mounted, `--pull never` (images are built or pulled
  explicitly, never implicitly by name), `--network none`, `--cap-drop ALL`,
  `no-new-privileges`, and memory/pid caps. Image: `seam_merge/sandbox/Dockerfile`
  (`seam-sandbox`: python + pytest + Claude Code, its version pinned), shipped in the
  package and built locally by `seam image build` (Dockerfile on stdin, no build
  context); never pulled, as every container runs with `--pull never`. Test runs get `--network none`.
  Worker runs need the model API, so they run on the `--internal` network
  `seam-workers`, whose only reachable host is SEAM's credential proxy (§10). They
  get the proxy's URL and a *placeholder* credential; the real one is held only by
  the proxy. The worktree's `.git` pointer is overlaid read-only so a worker cannot
  repoint the host's git at a hostile config.
- **Product = coordinator + merge/review engine** — the novel IP.

Rejected as *the architecture*: Claude Code agent teams and AgentScope — fine as
worker runtimes, but neither does autonomous merge, so building the novel component
inside them couples the IP to someone else's frame.

---

## 2. Components

```
LEAD/PLANNER (one)  → decomposes goal into typed, file-scoped, dependency-ordered
                      tasks; sole task producer; owns the frozen interface contract;
                      grants scope-expansion requests; enforces the budget cap.
      │ writes tasks
      ▼
TASK STORE  → shared truth + state machine (sqlite v1 → postgres).
      │ atomic claim (typed + file-scope-disjoint)
      ▼
WORKERS (N, typed)  → each claims one task, works in its own worktree/branch inside
                      the sandbox, returns a diff, marks submitted. Stateless, one
                      task, then stop. Requests scope expansion rather than escaping scope.
                      Rework (changes_requested / rework) = a NEW worker run on the
                      SAME branch + worktree, handed the review_notes.
      ▼
REVIEWER (independent)  → runs the task's tests on the branch + reviews diff vs spec.
                          approve | changes_requested.
      ▼
MERGE ENGINE (novel, SERIALIZED)  → rebase → FULL suite on merged tree → merge | escalate.
      │ merged → graph changed → wake lead (re-plan)
```

ARTEX mapping: lead = planner (sole producer, singular), workers = ARTEX workers,
task store = dual graph (merged main = asset/truth; per-task branch =
exploration/working), reviewer + merge = prove_goal gate, made real for mutable code.
**Budget cap** (CLAUDE.md conventions) is per goal and enforced by the lead — it stops
dispatching when the goal's token/cost ceiling is hit. It lives with goals, not tasks.
The `goals` table records each goal and the goal it amends, if any.

**Changing direction** (`Lead.amend`, `seam amend --from-goal A --plan new.json`).
The human writes the goal (the one input SEAM cannot infer, and what every review
checks against). When it changes, `amend` replaces goal A with goal B's plan, under the
writer lock:
- Everything is checked before anything changes: the new plan is valid, A exists, and
  B is a new id that isn't loaded yet. A bad amendment leaves the store untouched.
- A's `open` tasks are cancelled, cascading to their dependents. With
  `--cancel-in-flight`, A's started tasks are cancelled too, except one `merging`
  (invariant 12).
- Merged work stays on main. Kept in-flight tasks still hold their scopes, so B's
  tasks on the same files wait for them (invariant 2).
- B's tasks are loaded, and `goals` records "B amends A"; `status` shows it.
- B's budget includes the spend of A and of everything A amended (`goal_lineage`), so
  amending a goal never resets its cap.
The planner reads the current repo, so a plan drafted after some work merged
builds on that work.
The **architect** (owns the interface contract) is a hat the lead wears in v1; split
out later. Contract changes go through the lead, serialized — a worker never changes
a shared interface unilaterally (the main source of semantic conflicts).

**Orchestrator** (`seam_merge/engine/orchestrator.py`) — the loop that runs a team. One process,
and the *only* writer of task state: worker and review runs execute concurrently in
a thread pool and hand back results; the loop thread applies every transition (the
condition that keeps sqlite valid). Each pass: drain the merge queue (serially),
retry denied scope requests that merges may have freed, dispatch idle workers (rework
on their own in_progress tasks first, then adopt an in_progress task of their type
whose owner is not in this run — after a restart with fewer workers, or a human's
`rework` — via `TaskStore.reassign`, then a task left `claimed` by a run that stopped before
starting it, then a fresh claim → new worktree + branch `seam/<namespace>/task-<id>`
off the target; a leftover worktree is reused and its actual branch recorded), start
one review if the reviewer is free; then wait
for any run to finish. A worker's changes are committed on its branch by the
orchestrator, and the diff stored at submit is git's (`target...branch`), not the
worker's. It stops when nothing is running and nothing can start (done, escalated,
blocked, or budget spent). The lead's budget is checked before every new agent run;
runs already in flight may overshoot it by at most one run each.
Denied scope requests are stored with the task (`pending_scope`), and every pass
retries all `blocked` tasks' requests, so a restart picks them up too.

**Review gate** (`seam_merge/reviewer/gate.py`) — deterministic checks before any model is paid:
reviewer ≠ author, non-empty diff, every changed path inside file_scope, **no
pre-existing test rewritten** unless the task lists it in `may_change_tests`, the task's
own `test_cmd` green on the branch in the sandbox (if it cannot run at all, the task
escalates as an environment failure, §3); only then the `Reviewer` runtime
judges the git diff against the spec, given the changed files as they were at the merge
base (smallest first, up to `context_chars`, default 200k characters; larger or binary
files are listed as omitted), so it checks the diff against the real surrounding code
rather than its memory of similar code. Files are sent whole by default; `run
--review-context focused` instead sends files over 12k characters as a focused view
(`seam_merge/reviewer/context.py`: an `ast` outline of every definition and assignment, plus the
full source of what the diff touches, uses, or aliases), ~3x cheaper but less tested
(§8). v1 reviewer runtime (`seam_merge/reviewer/claude_code.py`): `claude -p` with
**all tools disabled** and a JSON verdict schema, the diff on stdin, from an empty temp
dir (no project config). With no tools it can only read, so it runs outside the
sandbox; the diff is labelled untrusted in the prompt, and a manipulated approve
still has to pass the merge-time full suite.

*Proposals: separate work a worker sets aside* (`WorkerResult.proposals`; Claude
Code worker: the file `.seam-proposals`, removed before staging, at most 5
paragraphs of 2,000 characters). Constraint served: invariant 7 keeps task creation
with the lead, but a worker that finds a separate bug had only two moves, fix it out
of task or drop it, and the reviewer rejects the first; in the replay that loop ended
in a false escalation twice (§12, r1). Now the worker describes it instead of fixing
it, and a test the task asks for that depends on it is marked `xfail(strict=True)`.
The proposals are stored with the task (latest submission), shown to the reviewer as
untrusted data, which accepts a deferral only if the work is genuinely outside the
task, and listed by `status` and `inspect`. A proposal never becomes a task by
itself: the lead, or a human through a new goal, decides. `seam proposals` gathers
them into a draft goal, headed as unverified agent text, for a human to edit before
`seam plan`; it never plans from them itself, since a goal instructs the lead.

*The existing-test guard* (`seam_merge/reviewer/existing_tests.py`). Constraint
served: invariant 5's second gate is only as strong as the suite, and a worker can
edit the suite. In the replay (§12, r3) a wrong contract was enforced by the reviewer
and the worker rewrote a pre-existing test to match, so a behavior change merged with
everything green. The rule is syntactic: a test function present at the merge base is
rewritten if it was deleted or any of its original top-level statements or decorators
(compared as `ast.unparse`) is gone, or if the change silences it (a skip/xfail
marker on it, its class or its module, or an added `return`, `pytest.skip()` or
`pytest.xfail()`); other added assertions or new tests are free. A rewrite
the task does not list rejects the attempt before tests run or a model is paid, and
repeated rejections escalate (invariant 11): when the contract contradicts the
existing behavior, a human decides. Only the lead authorizes (`may_change_tests`, in
the plan where a human reads it before `run`). Measured before shipping on every
SEAM run and maintainer fix available (§12): it flags r3's rewrite and nothing in
the other 6 replay results, the 4 earlier boltons runs (25 tasks), or 6 of 7
maintainer fixes; the 7th (r3's own fix) changes 2 existing tests, the 2 that r3's
plan named. Doctests and tests outside `test_*.py`/`*_test.py` files are not guarded.

---

## 3. Task state machine

```
open ─claim(worker)─▶ claimed ─start─▶ in_progress ─submit─▶ submitted
in_progress ─needs files outside scope─▶ scope_requested ─grant(lead)─▶ in_progress
                                                        ─deny(lead)──▶ blocked
blocked ─unblock(lead re-grants once disjoint)─▶ in_progress
submitted ─pickup(reviewer)─▶ in_review
in_review ─approve─▶ approved ─auto─▶ queued_for_merge
in_review ─changes_requested─▶ in_progress            (same branch, new run; bounded)
in_progress ─fail(worker run crashed/empty)─▶ in_progress  (re-run; bounded)
in_review ─fail(review run crashed)─▶ submitted            (re-review; bounded)
in_review ─escalate(task tests could not run)─▶ needs_human (no attempt counted)
in_progress ─rate_limited(model API refused the run)─▶ in_progress (no attempt counted)
in_review ─rate_limited(model API refused the run)─▶ submitted    (no attempt counted)
queued_for_merge ─take(merge engine, SINGLE SLOT)─▶ merging
merging ─clean─▶ merged                               (→ wake lead)
merging ─textual or semantic conflict─▶ needs_human
needs_human ─resolve(human)─▶ queued_for_merge   (approved branch, fine as-is)
needs_human ─rework(human, with notes)─▶ in_progress     (attempts reset to 0)
needs_human ─rereview(human, env fixed or tests allowed)─▶ submitted  (same branch, judged again)
(attempts exceeded on review/fail/scope request) ─▶ needs_human
any non-terminal except merging ─cancel(lead)─▶ cancelled   (cascades to dependents)
on restart: task in `merging` ─merge commit on main─▶ merged
                               ─otherwise────────────▶ queued_for_merge
```

Implemented as a pure transition table in `seam_merge/engine/states.py` (`next_state`); the store
routes every state change through it. `cancel` is refused while `merging` — a merge in
flight finishes or is recovered, never abandoned half-applied. Cancelling a task
cancels every task that transitively lists it in `blocked_by`: they could never be
claimed, and would otherwise sit `open` forever. `rework` resets the retry budget
because a human's judgment has replaced the loop that exhausted it; `resolve` is for a
branch that needs no further edits (e.g. the human fixed main), `rework` for one that
does (e.g. escalated after failing review).

**Environment failures** (`RunResult.env_failure`: exit 127 command not found, 126 not
executable, 125 the container failed to start) mean the task's tests never ran, which
is the sandbox's fault and nothing a worker can fix. The gate then returns a verdict
marked `environment` (recorded as run outcome `env_fail`), and the task `escalate`s
straight to `needs_human` without counting an attempt and without paying a reviewer.
Before this, such a rejection went back to the worker, whose next runs could only
"change nothing" until the retry bound: seen on a Go project run in a Python-only image.

**Rate-limited runs** (`RateLimited`, `seam_merge/engine/errors.py`). Constraint
served: invariant 11 bounds the task's own failures, so a run the provider refused
must not spend them. Before, a worker or review run that died on a 429 counted as a
`fail`; three escalated a sound task, and the credential proxy's own token cap (a 429)
would have escalated every task in flight. A runtime adapter that can tell raises
`RateLimited` instead. For Claude Code (`rate_limit_from_result` in
`seam_merge/workers/claude_code.py`, used by worker and reviewer) that is a failed
result with `api_error_status` 429/529 or `api_error_type` `rate_limit_error` /
`overloaded_error`, as observed against a fake 429 upstream; a hard limit is told
apart by its message ("API usage limits", the proxy's "token cap"), since Claude Code
drops the API's `error_code`. Then and the orchestrator applies `rate_limited`, which counts nothing, records
run outcome `rate_limited` (cost still charged), and pauses every new agent run with
exponential backoff (60 s doubling to 15 min; Claude Code has already retried for
about 3 minutes by then). Merges continue during a pause; they make no model calls.
`RateLimited(stop=True)` (the organization's spend cap, a user-set spend limit, the
proxy's token cap: nothing clears within the run) stops dispatch at once, and so do
6 rate-limited runs in a row, the bound that keeps a limit that never clears from
looping. A stop leaves tasks where they are; a later `seam run` resumes them.

**Human rulings** (`seam_merge/coordinator/escalation.py`; `seam resolve | rework | rereview |
cancel`).
These are the only way a task leaves `needs_human`.
- `resolve` is refused unless the task's latest non-human run is an approving review,
  i.e. the branch has not changed since a review approved it. That is the case for a
  task that escalated at merge time. A branch that failed review can therefore never
  be requeued for merge without a new approving review (invariant 5); its rulings are
  `rework` or `cancel`. The merge-time full suite still runs after a `resolve`.
- `rework` requires notes, which reach the worker as its feedback ("From a human: …"),
  since without new guidance it would repeat the loop that escalated.
- `rereview` is allowed when the latest non-human run is an environment failure
  (`env_fail`): the branch was never judged. After the human fixes the sandbox (e.g. a
  custom `--image`), the unchanged branch goes back to `submitted` and through the
  whole gate again, so it can never skip a review.
- `rereview --allow-test PATH::NAME` (and `rework --allow-test`) answer a gate that
  refused rewritten pre-existing tests: the human rules that the lead's
  `may_change_tests` missed them (e.g. tests pinning a value the task was asked to
  change), so they join the task's list (`TaskStore.allow_tests`, only in
  `needs_human`). Each must be a `path::name` id inside the task's file_scope. The
  branch then goes through the whole gate again, the reviewer included, so widening
  the list never skips a review; and only a human can widen it. `status` offers it
  when the latest verdict was that refusal. Seen on racing (2026-12-04): a "longer
  tracks" task escalated because two tests pinned the old lengths and the plan had not
  listed them; no ruling could land it, and `resolve` correctly refused.
- `cancel` cascades to dependents as above.

Each ruling is recorded as a `runs` row (role `human`, cost 0). `status` lists the
rulings that apply to each escalated task.

**Retry bound.** `attempts` bounds the review loop, failed worker runs (`fail`), and
scope requests (`request_scope`: each grant buys another worker run, so a task that
keeps widening its scope escalates rather than growing it until the budget runs out).
All three share one per-task count; a rate-limited run counts toward none of them
(bounded instead by the consecutive-run limit above). Merge failures never loop:
the first textual or semantic conflict goes to `needs_human` (`merge_conflict` still
increments `attempts`, as a record of how often the task bounced).

**Scope-holding states.** A task's file_scope stays reserved (§5) in every state
except `open`, `merged`, and `cancelled` — i.e. whenever a branch with live edits
exists. This deliberately includes `submitted`, `approved`, `blocked`, and
`needs_human`: those branches may still merge, so a second task touching the same
files would reintroduce exactly the conflict the claim exists to prevent.

Invariants: `merging` is a single global slot; no `merged` without `in_review` +
merge-time full suite; `changes_requested` returns to the same worker and is **bounded
(default 3 attempts)** → `needs_human`; a crash during `merging` rolls the branch back
out of main and requeues (partial merge never persists).

---

## 4. Task schema
```
id, goal_id, type(backend|frontend|devops|ui|docs),   (worker types; the reviewer
                                                       is a role, not a task type)
description, spec_ref (frozen contract section implemented),
file_scope[]  (module/dir-level globs this task may touch — see §5 on granularity),
blocked_by[]  (task ids that must be merged first), priority,
state, owner, branch, worktree_path, test_cmd,
attempts (review/merge bounces so far), review_notes, diff,
base_sha, merge_sha  (main before the merge; the commit main moves to — the merge
                      commit, or the replayed tip under rebase — recorded before main
                      moves, cleared on each new `take`; see §6 crash-safety),
pending_scope[]  (globs of a denied scope request, kept while the task is `blocked`
                  so it is retried even after a restart; cleared when granted),
may_change_tests[]  (pre-existing tests, `path::[Class::]name`, the lead lets this
                     task rewrite because it deliberately changes what they assert;
                     every other pre-existing test is guarded, §2 review gate),
proposals[]  (separate work the worker set aside in its latest submission; text for
              the reviewer and the lead, never a task by itself, §2),
plan_key  (the `key` of the plan task it was made from, so a revision of that plan
           can tell which tasks already merged, §12; NULL for older state dirs)
```

**Task branches.** `seam/<namespace>/task-<id>`, where the namespace is a short
random id made once per state dir and stored in it (`meta` table). Task ids restart
at 1 in every state dir, so without it two state dirs on one repo (a second goal, a
fresh `--state-dir`, a different `--target`) would collide on `seam/task-1`, which
previously made `git worktree add -b` fail and stranded the task in `claimed`. A
branch that already exists in the namespace is the task's own (a resume after a crash
or a removed worktree) and is reattached, keeping its commits. After a merge the
branch is deleted, but only if every commit on it is in the target and the ref has
not moved; branches of escalated or cancelled tasks stay for a human to inspect.

**Commit identity.** SEAM makes every commit (agents never run git), so the
**committer** is always `SEAM merge engine <seam@localhost>`. The **author** is the
operator who launched the run (`run --author`, else the target repo's git
`user.name`/`user.email`; SEAM itself if neither is set): a person is accountable
for what a run merges, and a model can neither sign off nor hold copyright. Who did
the work is in the message trailers: task commits carry `SEAM-Task`, `SEAM-Worker`,
`SEAM-Attempt`, and one `Co-Authored-By: <model id> <vendor noreply>` per model the
run used. The worker adapter names those models (`WorkerResult.co_authors`) because
only it knows its runtime's vendor (invariant 8); they come from the agent's own
output, so `Identity` refuses any name or email containing `<`, `>` or a newline and
the adapter drops such entries — a trailer cannot be forged. Merge commits carry
`SEAM-Task` and `SEAM-Worker` (the task's owner). Separate workers with
`git log --grep 'SEAM-Worker: backend-2'`. SEAM has no GitHub account of its own: it
runs under each operator's identity and pushes nothing in v1; a GitHub App (`[bot]`
identity) is the fit once it pushes or opens PRs.

**Worker transcripts.** `seam run` gives each worker a log directory
(`<state-dir>/logs`): the Claude Code adapter then runs with `--output-format
stream-json --verbose`, and the sandbox writes the output to
`task-<id>-<time>-<worker>.jsonl` as it is produced (`Sandbox.run(..., log=)`, both
Docker and host). Accounting is unchanged: the run's final `result` event carries the
same cost and usage as `--output-format json`. `workers/transcript.py` renders events
for a human (the tool calls with their file or command, tool results cut to a few
lines, the agent's messages, the result with turns and cost; paths relative to the
worktree), and is the one renderer behind `seam logs --task N [--all]`, MCP
`worker_log`, and seam-ui, which streams a transcript live over its WebSocket
(`/api/worker-logs/<file>`, a log-name pattern, never a path), closing at the
`result` event. Transcripts are agent-written text, shown as text, and stay in the
state dir. First real run (greeter case 1, 2026-11-29): both tasks merged, worker
cost recorded as before ($0.045), transcripts readable. The reviewer and planner do
not write transcripts yet.

**Run accounting** (`runs` table, `seam_merge/engine/usage.py`): one row per agent run against a
task: `role` (worker | reviewer | gate — a review the deterministic checks decided,
no model), `agent_id`, `outcome`, `cost_usd`, tokens split into uncached input,
cache reads, cache writes, and output, as the runtime reports them (Claude Code's
`modelUsage`, summed over every model a run used), and a review's `notes`, so a
rejection's reasons survive after a later approval overwrites the task's
`review_notes`. Older state dirs gain the column on open. No state transition reads it;
the lead sums it to resume a goal's budget (§8). `run` prints totals by role, `status` too, `inspect` per run.

---

## 5. Task assignment — atomic, typed, file-scope-disjoint

```sql
UPDATE tasks SET state='claimed', owner=$worker
WHERE id = (
  SELECT t.id FROM tasks t
  WHERE t.state='open' AND t.type=$worker_type
    AND NOT EXISTS (SELECT 1 FROM unnest(t.blocked_by) b
                    JOIN tasks p ON p.id=b WHERE p.state <> 'merged')
    AND NOT EXISTS (SELECT 1 FROM tasks x
                    WHERE x.state IN ('claimed','in_progress','scope_requested',
                                      'submitted','in_review','approved','blocked',
                                      'queued_for_merge','merging','needs_human')
                      AND overlaps(x.file_scope, t.file_scope))  -- glob test, below
  ORDER BY t.priority DESC, t.id ASC
  LIMIT 1 FOR UPDATE SKIP LOCKED
) RETURNING *;
```
`FOR UPDATE SKIP LOCKED` + MVCC → Postgres once workers write directly. The
file_scope non-overlap check is the conflict-prevention core: two in-flight workers
never touch the same files, so most merges are trivial. (v1 sqlite is valid only while
a single orchestrator process is the sole writer.)

**Writer lock** (`seam_merge/store/lock.py`). Every command that writes task state (`run`,
`add-goal`, `resolve`, `rework`, `cancel`) first takes an exclusive `flock` on
`<state-dir>/writer.lock`. A second writer is refused (`StoreBusy`) instead of racing
the running orchestrator. Readers (`status`, `inspect`) take no lock, and `status`
shows who holds it. The OS releases the lock when its holder exits, crash included.

**v1 implementation** (`seam_merge/store/sqlite.py`): the SQL above is the Postgres target. In
sqlite the claim is a read-check-write inside one `BEGIN IMMEDIATE` transaction, with
the scope-holding set from §3 and the glob overlap
test below. The single `merging` slot is also enforced by the database itself: a
partial unique index on `state WHERE state='merging'` rejects a second `take`.

**Scope granularity + the chicken-and-egg.** The lead can't perfectly predict exact
files for a new feature, so **file_scope is declared at module/directory granularity**
(globs like `auth/**`, `api/users.*`), not exact file lists, and overlap is tested on
those globs. Array `&&` in the SQL above only matches *identical* strings (`auth/**`
vs `auth/login.py` would pass as disjoint), so overlap is a real glob test
(`seam_merge/engine/scope.py`): segment-wise, `**` overlaps anything below it, a wildcard segment
is matched against a literal one, and two wildcard segments are assumed to meet. It is
**conservative** — false "overlap" only serializes two tasks; a false "disjoint" would
break invariant 2, and it never reports one. When a worker discovers mid-task that it must touch something outside its
scope, it transitions `in_progress → scope_requested` with the paths; the lead
re-checks disjointness against all in-flight tasks and either grants (expands
file_scope) or denies (→ `blocked`, re-planned later). This keeps invariant 2 true
even though scopes are predicted, not known.

**Tests and shared directories.** A task's tests count against its file_scope like any
other file. Put them inside the module's scope (`auth/tests/**`) or a per-module test
dir (`tests/auth/**`); a scope of plain `tests/**` overlaps every other task that adds
tests and serializes them all. Files that running code generates (`__pycache__/`,
`*.pyc`, `.pytest_cache/`; `ARTIFACT_EXCLUDES` in `seam_merge/engine/git.py`) are never staged, so
a worker that runs its tests does not trip the scope check with them.

---

## 6. The merge + review engine (novel component)

Two gates. Review runs in parallel across tasks; **merge is strictly serial.** They
run **two different test passes** on purpose:

**Review gate** (independent, parallelizable): a reviewer agent in a different context
from the author gets the diff + `spec_ref` + results of **the task's own tests run on
its branch**, and verifies (1) those tests pass (it runs them in the sandbox, doesn't
trust the worker), (2) the diff implements the spec, not something adjacent, (3) no
correctness/security red flags, (4) stayed in file_scope. → approve | changes_requested
(bounded; exceed → needs_human).

**Merge gate** (single slot, serialized, crash-safe; `seam_merge/engine/merge.py`): for the one
task in `merging` (next taken = priority desc, id asc) —
1. trial-merge the branch onto current main with **no working tree**:
   `git merge-tree --write-tree`, then `commit-tree` → a two-parent merge commit
   that no ref points at yet. With `--merge-style rebase` (run, loop; MCP
   `merge_style`), the trial merge still checks for conflicts, and then the branch's
   own commits are replayed onto main instead (`GitRepo.replay`): each commit's diff
   is applied to a temporary index (`apply --cached --3way`), never a checkout, and
   re-committed with its own author, date and message (SEAM the committer). History
   stays linear, one commit per worker commit, no merge commit. A commit that does not
   replay, or a branch holding a merge commit, escalates like a textual conflict.
   (`merge-tree --merge-base` would do it in one call but needs git 2.40.)
2. textual conflict → `needs_human`, always (v1). Disjoint file_scopes make one
   impossible between SEAM tasks, so a textual conflict means main changed outside
   SEAM — a human's call, not an auto-resolver's.
3. **run the FULL test suite on the MERGED tree** (under rebase: the replayed tip,
   which is exactly what lands) in the sandbox (integration check —
   distinct from the reviewer's branch-level run). The tree is `git archive`d into a
   temp dir — a plain copy with no `.git`, so the sandboxed suite can't reach the repo.
4. green → publish (below), mark merged, wake lead; red or timed out → `needs_human`
   with the suite's output tail in `review_notes`.
5. release slot; the next queued task is merged against the new main.
If main's compare-and-swap fails (main moved outside SEAM mid-suite), nothing was
published and the task is requeued to merge against the new main. Any unexpected error
before publishing also requeues (main untouched) and re-raises. All engine git calls
run with hooks disabled, so no repository-supplied code executes on the host.

**Baseline check** (`MergeEngine.require_green_baseline`). `run` first runs the full
suite on the target's committed tree, before the plan is loaded, the proxy starts, or
any agent runs. Every merge needs a green suite, so a red target means nothing can
land; the run refuses (`BaselineFailed`) at no model cost. The message tells a missing
tool (exit 125–127: use an `--image` with the toolchain) apart from failing tests, and
reminds that SEAM tests commits only: files present in a folder but untracked or
gitignored are absent. Both failures were seen on a real Go project (a Python-only
image, then `cmd/` files hidden by a `.gitignore` rule) and cost $0.49 of agent runs
before this check existed. A pytest suite that collects no tests (exit 5: a project
with no tests yet) passes the baseline only; the merge gate stays strict.

**Empty repositories.** A target with no commits cannot be run on: every task branches
from a commit, and the merge moves the target only by compare-and-swap from a known
one. `run` refuses first, before the checked-out check (whose clone-and-detach advice
is impossible for a branch with no commits), and prints the one command that fixes it
(`commit --allow-empty`, then `checkout --detach`). SEAM does not write that root
commit itself: the empty branch is usually the user's checked-out branch. `plan` only
reads, so it plans a from-scratch goal against an empty snapshot.

**Broken target vs semantic conflict.** When the merged tree fails, the engine also runs
the suite on the target alone. If that fails too, the escalation says the target itself
is broken (not a conflict with the task; fix it, then `resolve`); otherwise it reports
a semantic conflict between the task and the target.

**The target branch must not be checked out** in any working tree: moving a checked-out
branch's ref leaves that tree's files stale. The engine refuses (`TargetCheckedOut`);
run SEAM against a dedicated clone of the real repo.
Crash-safety: the merge commit (or replayed tip) is built off main on no ref and the suite runs
on it there; main is never touched until both gates have passed. Publishing is then:
(a) record `base_sha`/`merge_sha` on the task, (b) compare-and-swap main from
`base_sha` to `merge_sha` (`git update-ref`), (c) mark `merged`. A crash can leave the
task `merging` at any point; on restart (`TaskStore.recover_merging`):
- `merge_sha` is on main (an ancestor check, so it holds for a replayed tip too) →
  the crash fell between (b) and (c). Main only moved after
  the full suite passed, so both gates were met: finish it as `merged`. Rolling it
  back would discard a verified merge and move main backwards.
- otherwise → main was never moved: requeue to `queued_for_merge`.
Either way a partial merge never reaches main.

**Semantic-conflict escalation** (the honest boundary — not solved, by design): two
branches pass their own tests, no textual conflict, but break merged. Detected by step
3 failing with no textual conflict → `needs_human`/architect. **Escalation rate is the
project's core metric.**

**Why escalation stays rare**: (1) file_scope non-overlap, (2) frozen lead-owned
contract kills the interface-conflict class, (3) one-logical-change tasks → small clean
diffs. Frequent escalation = upstream decomposition/contract fault, not the merger.

**Known throughput ceiling**: the single merge slot serializes integration, so merge
throughput is bounded regardless of worker count. This is intended (correctness over
speed); workers still work in parallel, only integration is serial. If the merge slot
becomes the bottleneck, the fix is faster test suites / smaller diffs, not parallel
merges.

---

## 7. Reuse (don't rebuild)
git worktrees (Claude Code teams / Conductor); container sandbox (AgentScope's model,
or plain Docker) for untrusted execution; SWE-agent `git diff` as the worker
deliverable; Aider tree-sitter repo map to compute file_scope + worker context; Agyn's
reviewer-approves-PR gate; MetaGPT's structured-doc blackboard for the contract;
Claude Code headless / AgentScope as worker runtime.

---

## 8. v1 walking skeleton
1 lead (hardcoded task list ok) + 2 workers + 1 reviewer + merge engine, in a sandbox.
Two cases on a real small repo: (1) two disjoint-scope tasks merge green autonomously;
(2) two shared-interface tasks ESCALATE (caught at merge-time full suite), never
silently merge a break. Success = (1) zero-touch, (2) correctly escalated. Only then
add worker types, Postgres, the architect role, the scope-expansion UX polish, and a UI.

**Status.** Engine-level regression tests for both cases pass with scripted workers
and an inspect-only fake sandbox (`tests/test_orchestrator.py`, `test_v1_case*`). The
real-runtime run (Claude Code workers in Docker, Claude Code reviewer) is
`examples/greeter`. The greeter repo is a toy: passing it proves the mechanism, not the
escalation rate.

**Real-runtime results (2026-10-30, greeter, `--workers 1`, default model, OAuth auth;
cost is Claude Code's reported `total_cost_usd`, single runs, not a benchmark):**

| case | outcome | attempts | reported cost |
|---|---|---|---|
| 1 happy path | both tasks `merged`, zero human touch; main suite green (11 passed) | 0 rejections | $0.08 |
| 1, `--workers 2` | both `merged` by different workers (backend-1, backend-2), zero touch; main suite green (10 passed) | 0 rejections | $0.08 |
| 2 escalation | rename `merged`; `farewell` → `needs_human` (merge-time suite: `cannot import name 'greet'`); main never broken (2 passed) | rename rejected once (bytecode, see below) | $0.21 |

Both v1 success criteria were met once each. In the `--workers 2` run the two task
commits landed 4 s apart, about 12 s after start, so the runs overlapped (no start
times are logged; this is inferred from commit times). Not yet shown: any
repeat-rate or escalation-rate figure. The first case-1 attempt exposed a bug:
`git add -A` staged `__pycache__/` written by the worker's own test runs, which the
gate rejected as out-of-scope edits; fixed by `ARTIFACT_EXCLUDES` (§5). Branches
committed before that fix cannot drop the bytecode (deletions are excluded too) and
need a fresh run.

The v1 lead is a hand-written plan (`seam_merge/coordinator/lead.py`). Its budget covers the
goals of the run's unfinished tasks and starts from what the `runs` table already
records for them (`goal_budget`), so restarting `run` never resets the cap: every
charge to a budget has a `runs` row. Planning cost has no task, so it is not in it. A goal loads once per store: a second load of the same goal id
raises `GoalAlreadyLoaded` rather than duplicating tasks (duplicates would hold the
same file_scopes and could never be claimed).

---

**Token use (2026-10-30, case 1, `--workers 2`, warm cache, single runs).** Measured
with the `runs` table:

| | before | after |
|---|---|---|
| worker input tokens, 2 runs | 85.6k (99% cache reads) | 47.0k (98%) |
| worker cost | $0.024 | $0.020 |
| reviewer cost, 2 reviews (Opus 5.5) | $0.059 | $0.027 |
| total | $0.08 | $0.05 |

Changes: workers get only `Bash, Edit, Glob, Grep, Read, Write` (no web, sub-agent or
notebook tools, whose definitions were resent on every request); the reviewer's rules
became its whole system prompt, with host settings, plugins and MCP not loaded. The
first run after either change pays a one-time cache write (that run cost $0.11). The
reviewer still approved a correct diff and rejected a planted `.upper()`→`.lower()`
bug. Caveman was evaluated and not adopted: its output-voice saving is small for
code-heavy runs, its log compression targets large outputs the greeter lacks, and
its cloud features would send model traffic to a third party past the proxy.

**First real-codebase run: boltons-bench-1 (2026-10-30, `examples/boltons`).**
boltons @ `d31d821` (775 tests incl. doctests, offline in ~8 s); 8 feature tasks, one
per module, written by the AI that built SEAM (so **not an independent benchmark**),
`--workers 2`, full suite with doctests at merge.

| result | value |
|---|---|
| merged / needs_human | **8 / 0** (escalation rate 0/8) |
| review rejections, failed runs | 0, 0 |
| master after the run | 807 passed (775 + 32 new), 16 commits, +360 lines |
| cost | $0.67: workers $0.353 (8 runs, 89% cache hit), reviewer $0.312 (8 reviews) |

What this does and doesn't show: the mechanism ran end to end on real code with no
human touch. It does **not** exercise escalation on real code: one task per module
with disjoint scopes gave the merge suite nothing to catch, so 0/8 says little about
the escalation rate a real goal would see. Two findings:
- *The reviewer sees only the diff.* On `LRI.resize` it noted it could not open
  `cacheutils.py` and judged eviction accounting partly from memory of upstream
  boltons. It was right here, but on unfamiliar code it would be guessing. Candidate
  fix: give it the pre-change contents of the changed files (bounded), still with no
  tools.
- *Review cost ~= worker cost.* Opus 5.5 reviews wrote ~1.2k output tokens each, much
  of it in approval notes nobody acts on.

Follow-up (same day): the gate now passes the changed files' original text (§2).
Re-reviewing the `LRI.resize` branch with it, the reviewer checked the change against
`cacheutils.py` itself instead of memory. Cost of that one review (21k input tokens,
Opus 5.5): $0.19 with Claude Code's prompt caching (all cache writes, never reused),
$0.10 with caching disabled for reviews, $0.09 with one-sentence approval notes
(output 864 → 428 tokens); before the change, diff-only reviews cost ~$0.04. The
planted `.upper()`→`.lower()` bug was still rejected. Single measurements.

**boltons-bench-2: one goal with dependencies (2026-10-30, `examples/boltons/plan2.json`).**
Goal: query-parameter editing for `URL`. 5 tasks: `OrderedMultiDict.setlist` (frozen
contract) in `dictutils`; the same on urlutils' vendored OMD copy; `URL.replace_query`
(blocked by `setlist`, since `QueryParamDict` subclasses `dictutils.OMD` in-package);
`URL.without_query_params`; docs (blocked by the three it documents). Three tasks share
`urlutils.py`. Same authorship caveat as bench-1; every dependency the author could
see was declared.

| result | value |
|---|---|
| merged / needs_human | **5 / 0** |
| review rejections | 2, both fixed on the next run (see below) |
| ordering | `setlist` ∥ vendored copy; `without_query_params` claimed only after the vendored copy merged (shared scope); `replace_query` only after `setlist` and `without_query_params` merged; docs last |
| master | 786 passed |
| cost | $1.35: workers $0.37 (7 runs), reviewer **$0.98** (7 reviews) |

The two rejections were real (both confirmed later by running the buggy versions in
the sandbox): `setlist` matched keys by equality only, so a `nan` key was duplicated
instead of replaced (fixed to identity-then-equality, as `dict` does);
`without_query_params` assigned `ret.query_params`, a `cachedproperty`, leaving the
URL's `_query` text stale — a defect visible only from the original `urlutils.py`,
which the reviewer now receives. (Those notes were reconstructed from the diffs:
rejection notes were overwritten on approval until runs started keeping them.) The
proxy refused one `POST /v1/messages/count_tokens`; it is now allowed.

Read honestly: claim serialization, dependency ordering and the review loop all
worked on real code, and no task escalated. The reviewer is now ~73% of cost:
`urlutils.py` alone is ~55k characters, so each review read ~35k tokens on Opus.
Escalation on real code is still unobserved; it needs a goal whose decomposition is
wrong somewhere, which a careful hand-written plan rarely is.

**Focused reviewer context, measured (2026-10-30).** Re-reviews of bench-2's two
buggy first versions, both confirmed by running them in the sandbox: buggy
`without_query_params` returned a URL whose `to_text()` was `?b=2` while `qp` and
`query_params` still held `a=1, a=3` (worker tests passed); buggy `setlist` duplicated
a `nan` key instead of replacing it. Per review, on Opus 5.5:

| context | `without_query_params` bug caught | `setlist` bug caught | cost / review |
|---|---|---|---|
| whole files (default) | 1 of 2 | 1 of 2 | $0.13–0.18 |
| focused view | 0 of 3 | 0 of 1 | $0.04–0.06 |

(Whole-file counts include the original run's rejections.) Too few samples to rank
the two, but the direction is against the focused view, so it stays opt-in. The
larger finding is that **an LLM review is a probabilistic gate**: a significant,
test-passing bug got through whole-file review half the time. The merge-time suite
cannot catch what the tests don't assert; making review reliable on such bugs (e.g.
several independent reviews, any rejection wins, or a reviewer that proposes a
failing test) is open work.

## 9. Risks
- **Semantic merge is unsolved in general** — escalation is a feature; the lever is
  decomposition/contract quality, not a cleverer merger.
- **Reviewer strength gates everything** — a weak reviewer passes bad diffs or thrashes
  on good ones. Invest here.
- **Serialized merge is a throughput ceiling** (by design) — accept it; optimize test
  speed, not merge parallelism.
- **Cost scales with workers** (~3–4×+); the budget cap and "only parallelize genuinely
  partitionable work" are the controls.
- **Toy-repo success ≠ large-repo success** — the honest benchmark is escalation rate
  on a real codebase.
- **Container uid on Linux — handled.** The sandbox image runs as `node` (uid 1000).
  On macOS (Colima, Docker Desktop) file sharing maps ownership, so that works. On
  Linux a bind mount keeps host ownership, so every container that touches a host
  work dir (workers, the planner, test runs) runs as the host `uid:gid`
  (`sandbox.docker.host_user`) with `HOME=/tmp`, since that uid has no home in the
  image. A real-container test checks the write and the resulting file owner.
  Rootless Podman differs: `--user <host uid>` there is a subordinate uid that cannot
  write the mount, so Podman containers use `--userns keep-id` instead
  (`Engine.user_args`).
- **Container engines — Docker and Podman.** Every call goes through the engine's
  CLI, so a docker-compatible engine is an `Engine` record in `sandbox/docker.py`
  (`--runtime`, or `$SEAM_CONTAINER_RUNTIME`). Each isolation flag SEAM relies on
  (`--network none`, `--internal`, `--cap-drop ALL`, `no-new-privileges`, memory/pids
  caps, `--pull never`) means the same in both. They differ in three places: the
  host-user mapping (above), the network that gives the proxy egress (docker's
  `bridge`; for Podman a SEAM-made, non-internal `seam-egress`, since rootless
  Podman's default network cannot be relied on), and `network inspect` output (read as
  JSON in either shape). The image builds with `-f -` and an empty context on Podman.
  Podman is unit-tested only. The preflight proxy and egress check (§10) runs on
  either engine before any agent starts. Engines outside the docker CLI dialect
  (Apple `container`) are not supported.
- **Predicted file_scope can be wrong** — the scope-expansion protocol (§5) is what
  keeps invariant 2 true when a prediction misses; watch how often it fires.

---

## 10. Credential proxy for worker containers

**Constraint served: safety (invariants 10 and 13).** Before this, a worker container
held the real API credential in its environment *and* had open network egress. The
worker runs an agent over untrusted repo content, so a prompt-injected worker can read
the credential and send it, or the repo, anywhere. For OAuth that credential is a
long-lived subscription token. This is the main gap before SEAM runs on a real repo.

**Design.**
```
worker container ──(internal net, no egress)──▶ seam-proxy ──(bridge)──▶ api.anthropic.com
  dummy credential                               real credential (-e NAME)
  ANTHROPIC_BASE_URL=http://seam-proxy:8080      swaps the auth header; allowlist
```
- `docker network create --internal seam-workers`: containers on it reach each other
  but nothing outside. Worker runs move from `bridge` to this network.
- `seam-proxy`: one long-lived container per `run`, on `seam-workers` *and* `bridge`,
  started by the CLI before any worker and removed after (`docker rm -f`, also on
  Ctrl-C). It is SEAM's own code (stdlib Python, in the `seam-sandbox` image), not
  agent-written, and it is the only process that holds the credential.
- Forwarding rule: only `POST /v1/messages` and `POST /v1/messages/count_tokens` (any
  query string) are forwarded to `https://api.anthropic.com`; everything else gets
  403. (`count_tokens` was added after a real run showed Claude Code calling it.) The proxy replaces
  `Authorization: Bearer …` (OAuth) or `x-api-key` (API key) with the real value,
  passes all other headers through, and streams the response unbuffered (SSE).
- Workers get a dummy credential *of the same kind* as the real one, so Claude Code
  uses the matching auth mode and headers, plus
  `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`.

**Built** in `seam_merge/sandbox/proxy.py` (the proxy) and `CredentialProxyContainer` in
`seam_merge/sandbox/docker.py` (network + container lifecycle; the proxy's source is
passed as `python3 -c`, never bind-mounted, so it runs from any install location);
`seam run` starts it, then
checks from the worker network that the proxy answers and that `1.1.1.1:443` is
unreachable, before any agent runs. Exactly one credential env var may be set. The
proxy serves only clients from the internal network's subnet, and its log (request
lines and refusals, never headers) is kept when it stops; `run` prints any refusals.

**Evidence so far (2026-10-30, Claude Code 2.1.312).** A probe with
`ANTHROPIC_BASE_URL` pointing at a logging stub on an `--internal` network and a dummy
`CLAUDE_CODE_OAUTH_TOKEN` showed that Claude Code sends only `POST /v1/messages?beta=true`
with `Authorization: Bearer <dummy>` and the `oauth-2025-04-20` beta header, and
attempts nothing else. The stub returned 401, so no request reached Anthropic.
**End to end (2026-10-30):** greeter case 1 with `--workers 2` through the proxy:
both tasks `merged`, zero touch, main suite green (10 passed), no requests refused,
proxy container removed afterwards. Reported cost $0.22, against $0.08 for the same
case without the proxy. With per-run token recording, later runs through the proxy
show a 98–99% prompt-cache hit rate for workers, so the proxy does not defeat
caching; the likely cause of the $0.22 is a one-time cache write, since any change to
the worker's prompt prefix (here the env) makes the first run re-cache it, as seen
again after the tool change below. A worker task that needs other endpoints (web fetch, MCP)
would now be refused; none of the greeter tasks did.

**What it fixes.** The credential never enters a worker container. Workers lose all
egress except the model API, so they can't exfiltrate the repo to third parties or
download dependencies at run time (the image must carry them).

**Token cap (built).** The proxy meters the `usage` each `/v1/messages` response
reports (plain JSON, or an SSE stream's `message_start` updated by each cumulative
`message_delta`) and refuses generation with 429 once the cap is spent;
`count_tokens` is free and stays open. Metered tokens = uncached input + cache writes
+ output + cache reads ÷ 10 (their price ratio). The proxy drops the client's
`Accept-Encoding`, so responses stay uncompressed and readable. A request is checked
before it is forwarded and charged when its response ends (also when the client
hangs up), so the cap is overshot by at most the requests in flight when it is hit. One
cap covers every agent on the proxy: `run --token-cap` (default 2,000,000) and
`plan --token-cap` (500,000). The defaults are headroom, not measured limits: the
recorded runs metered ≈ 92k for all 8 bench-1 workers and ≤ 31k for any one worker
run (computed from the `runs` table). `run` prints the proxy's total.

**What it does not fix.** A compromised worker can still make model calls through the
proxy up to the token cap (and its run's timeout and `--max-budget-usd`, which the
worker itself enforces, so not trusted). Data sent to the
model API still leaves the machine, as it does today. The reviewer runs on the host
with the host login and is unaffected.

**Rejected alternatives.**
- *Proxy on the host*: an `--internal` network can't reach the host, and any network
  that can also has open egress.
- *Scoped short-lived tokens*: `claude setup-token` issues one long-lived token;
  there is no per-run scoped credential to mint.
- *Egress firewall only*, keeping the real token in the container: stops sending it
  elsewhere, but the token still sits in an environment the agent can read.

The isolation itself is tested against real containers
(`test_real_proxy_reachable_only_from_the_internal_network`: health answers, other
endpoints get 403, no route to the internet).

---

## 11. Adversarial probe tests in review (built; opt-in, `run --review-probes`: measured 4/4 catch, 3/4 false rejection)

**Constraint served: review reliability (invariants 5, 6).** §8 measured that a single
LLM review let a significant, test-passing bug through half the time: judgment alone
is a probabilistic gate.

**Design.** The reviewer stays tool-less. Its structured verdict gains `probes`: 1–3
small pytest files targeting the riskiest behavior the spec implies (aliases,
mutation, edge values, consistency between related APIs), written *even when it would
approve*. The gate exports the branch, adds the probes under `seam_probes/`, and runs
them in the sandbox (no network):
- any probe fails → reject; the notes carry the failing test and its output, a
  reproduction rather than an opinion;
- all pass → the reviewer's verdict stands.

Probes are never merged; they are review evidence, kept with the run. Python/pytest
only at first (`probe_cmd` on the gate).

**Built** in `seam_merge/reviewer/claude_code.py` (`PROBE_SCHEMA`, `PROBE_INSTRUCTIONS`; at most 3
probes, names sanitized to `test_probe_*.py`) and `ReviewGate.run_probes`. A failing
probe ALWAYS rejects (owner's decision): pytest exit 1 (a test failed) or 2 (collection
failed, e.g. importing what the change never added). Exit 5 / usage errors / timeouts
mean broken probes and leave the verdict; probes that are not valid Python are
dropped unrun (parsed with `ast`, never executed on the host). Probes are stored in
`runs.probes`. Mechanism check without a model: a hand-written alias probe rejected
bench-2's buggy `without_query_params` and passed the fixed one, in the real sandbox.
Whether the *reviewer* writes such probes is step 3 below.

**Measured (2026-10-30, bench-2, whole-file context, Opus 5.5, 2 reviews per version,
$1.48 total, $0.15–0.27 per review):**

| version | rejected | right? |
|---|---|---|
| buggy `setlist` (`nan` key) | 2/2, by probe | caught |
| buggy `without_query_params` (stale `qp`) | 2/2, by probe | caught |
| fixed `setlist` | 2/2, by probe | **false rejection** |
| fixed `without_query_params` | 1/2, by probe | **false rejection** |

Catch rate 4/4 (single reviews without probes: 1/3), but false rejections 3/4. All
three false rejections had the same cause, confirmed by running the probe scenario
on the *original* code in the sandbox: the probe asserted behavior the original
boltons does not have — `FastIterOrderedMultiDict.items()` already disagrees with
`omd[k]` for repeated keys, and edits made through `url.qp` are already lost from
`to_text()`. (Both look like genuine upstream quirks; neither is the task's fault.)

**Decision: stays opt-in.** Under always-reject, a 3/4 false-rejection rate would burn
every correct task's attempts and escalate it. The open problem is telling "the
change broke this" from "this was never true"; running probes against the original
code does not settle it, since a probe of new API fails there before reaching its
faulty assertion. Candidates: return a failing probe and the original code to the
reviewer for one adjudication call before rejecting (changes the always-reject
policy, so the owner's call), or require each probe to name the spec clause or
original-code behavior it asserts.

---

## 12. The AI lead (LLM planner) — built; first plan run

**Constraint served: invariant 7, and an honest benchmark.** The v1 lead executes a
hand-written plan, so every escalation rate so far measures its author's planning.
An LLM planner writes the plan from a goal in prose; its plans, run unedited, are
what the escalation rate should be measured on. (CLAUDE.md deferred this role until
both v1 cases passed; they have, §8.)

**Design.**
- *Same output.* The planner emits exactly the plan format `load_plan` accepts (goal;
  tasks with key, type, description, spec_ref, file_scope, blocked_by, test_cmd) and
  goes through the same validation (unique keys, known deps, no cycles). Nothing
  downstream changes.
- *Behind an interface.* `Planner.plan(goal, repo_snapshot) -> PlanDraft` in
  `seam_merge/coordinator/` (plain Python); the Claude Code adapter lives in a new `seam_merge/planners/`
  package (invariants 7, 8: no runtime imports in the coordinator).
- *Sandboxed, through the credential proxy.* The planner must read the repo, and repo
  content can carry prompt injection; on the host its Read tool could reach any file
  (e.g. `~/.ssh`) and smuggle it into task text. So it runs like a worker: in the
  sandbox on the `seam-workers` network, over a `git archive` export (no `.git`),
  with only Read/Glob/Grep, returning the plan as `--json-schema` structured output.
- *Human checkpoint first.* `seam plan --repo R --goal "…" --out plan.json` writes the
  plan for a human to read or edit before `run --plan`. Plan-and-run in one step comes
  only after LLM plans are measured.
- *Revising a plan* (`seam plan --base plan.json --goal "…"`). Constraint served: the
  human checkpoint above. A plan the human has edited is their work; re-planning from
  scratch to add one thing would discard it, and hand-adding tasks skips the planner's
  reading of the code. So `--base` gives the planner the existing plan (any valid
  plan: drafted, edited or hand-written; checked with `load_plan` before anything
  starts) and the goal as what to add or change. The planner is told to keep the base
  tasks as they are unless the goal requires a change, keep the goal slug, and return
  the whole revised plan. It is not trusted to have done so: `plan_changes`
  (`seam_merge/coordinator/plan_checks.py`) compares the result with the base by task
  key and field, and every task removed, changed (naming the fields) or added is
  printed and recorded in the plan (`plan_changes`). Order and a missing field filled
  with an empty value don't count. It reports, it does not block. `goal_text` becomes
  the base's goal text plus `Revision: <goal>`, so the plan records the whole goal.
  The base goes in the prompt, capped at 64,000 characters (a prompt is one shell
  argument, 128 KiB on Linux). A plan revised after its goal was loaded is loaded with
  `seam amend` under a new goal id, as any change of direction.
  *After a run, the base is trimmed first* (`seam_merge/coordinator/revision.py`).
  Constraint served: no work done twice, and no lost dependency. `amend` loads every
  task of the new plan, so a base task that already merged, kept by a planner told to
  keep base tasks, would run again. So `seam plan --base` looks the base's goal up in
  `--state-dir` (`--base-goal ID`, default the plan's own goal; a goal since amended
  must be named, as its tasks are not the latest) and matches its tasks by `plan_key`
  (§4). Merged tasks leave the base, with every `blocked_by` edge to them (their code
  is on main), and the planner is told they are merged and must not be planned again.
  Escalated (`needs_human`) tasks stay, flagged: the old task still holds its files,
  so its copy waits until a human cancels it or `amend --cancel-in-flight` does.
  Open and cancelled tasks stay. A goal with any task still in flight is refused:
  its outcome is unknown, and a kept task that depends on it could only lose that
  dependency. So are tasks stored without a `plan_key` (older state dirs): the human
  removes merged tasks by hand. The plan records what was found (`base_progress`), and
  a merged task the revision plans again is printed as a WARNING. Over MCP,
  `draft_plan` takes `base` as a saved plan's name, never a path, so a client stays
  inside the plans dir.
- *Planning rules given to the model:* module/directory-level scopes with the tests
  inside them; `blocked_by` for every task that uses another task's new API; a frozen
  contract in `spec_ref` for any shared-interface change; an indivisible feature is one
  task; report scopes that overlap (they will serialize); list in `may_change_tests`
  any existing test the task must rewrite because it deliberately changes behavior
  (§2, existing-test guard), and read the code before calling a behavior "existing".
- *Cost* is capped by `plan --budget-usd` and reported with the plan.
- *Claims about current behavior are checked* (`seam_merge/coordinator/claims.py`).
  Constraint served: invariant 6's reviewer checks a diff against the contract, so a
  false contract is enforced, not caught (§12 replay, r3). Each task carries
  `claim_probes`: one small pytest file per statement its `spec_ref` makes about how
  the code behaves today. `seam plan` runs them right after planning, on the same
  untouched snapshot, in the sandbox with no network, and writes the outcome into the
  plan (`claim_check`) and onto the terminal. On the original code a failing probe
  means the claim or the probe is wrong; either way the human reads it at the plan
  checkpoint. Probes are parsed on the host, never run there; invalid ones are
  reported unrun. The check reports, it does not rewrite or block: the plan is for
  the human to fix.
  *Measured* by re-planning the 7 replay goals from their starting commits
  (`examples/boltons-replay/results/2026-11-12/claims/`). First rule ("probe each
  claim"): 5 probes on 3 of 16 tasks, all hold, so coverage was the problem. Second
  rule (words like "existing", "unchanged", "still" are claims; probe each): 17
  probes on 7 of 13 tasks, 14 hold, 3 fail. One is a true catch, and it is r1's trap:
  the plan again required that a wrapped cause render inside its handler, and the
  probe shows that under pytest it raises `TypeError` (the `_DeferredLine` edge case
  that caused r1's false escalation), now visible before any worker runs. Two are
  bad probes (they wrote `str` to `AtomicSaver`, which opens in binary mode); the
  error says so, but they are false alarms. 6 of 13 tasks still carry no probe.
  *Unprobed claims are flagged* (`unprobed_claims`): a task with no probe whose
  `spec_ref` uses a claim word (`CLAIM_WORDS`, the same list the planner is told) is
  printed as UNCHECKED with its first such sentence, and recorded in the plan
  (`unprobed_claims`). A wording heuristic for the human, not a verdict: on the plans
  saved from the replay it flags the sentence behind r1's trap in both runs where
  r1's plan had no probe ("... that do have full_trace is unchanged"), and its known
  false alarm is a parameter literally named `keep` (r3). On an empty repository (a new project) nothing is flagged: there is no current behavior to claim, and the first such plan (2026-11-29, a racing game) raised 3 flags, all about new behavior. A non-empty repository is checked in full, even for tasks that only add files, since their spec_ref may describe existing modules (case 2's stale contract did).
- *Test commands are checked against the full suite*
  (`seam_merge/coordinator/plan_checks.py`). `seam plan --suite-cmd` (default as
  `run`'s) tells the planner the suite command, and warns for a task with no
  `test_cmd`, or a pytest `test_cmd` missing a collection flag the pytest suite uses
  (doctest options): such a task can pass its own tests and review, then fail at merge
  (bench-3's gap). `run --plan` repeats the warning. On the plans saved so far it
  flags 4 of 71 tasks, bench-3's two among them; non-pytest commands are not compared.
  Planning the 7 goals cost $0.34 (first rule) and $0.38 (second), vs $0.24 without probes.

**Built:** `seam_merge/coordinator/planner.py` (`Planner`, `PlanDraft`, `PlannerFailed`),
`seam_merge/coordinator/lead.py:plan_from_dict` (the shared validation), `seam_merge/planners/claude_code.py`
(`ClaudeCodePlanner`: tools Read/Glob/Grep, `PLAN_SCHEMA` structured output, and an
optional `base` plan to revise), and
`seam plan`, which exports the target to the state dir, starts the credential proxy,
runs the planner, and writes the plan JSON with the goal text and the planner's notes
(`goal_text`, `planner_notes`, ignored by `load_plan`). The `plan` command has its own
`--budget-usd` cap; planning has no task to record a `runs` row against (§8), so its
cost is reported, not carried into `run`.

**Measurement.** Give the planner the bench-1 and bench-2 goals in prose; compare its
plans with the hand-written ones (tasks, scopes, deps); then run its plans unedited
and record merged / needs_human — the first escalation rate not produced by the
author's own planning.

**First LLM-planned run (2026-10-30, bench-2's goal in prose, `~/seam-demo/bench3`).**
The planner ($0.07) produced 2 tasks: `omd_setlist` (dictutils + tests + docs) and
`url_query_edit` (`replace_query_param` + `remove_query_params`, blocked by
`omd_setlist`). It found unaided that `QueryParamDict` inherits `dictutils`' class and
that urlutils' vendored OMD copy is only a fallback, and told the URL worker not to
touch it. One gap: each task's `test_cmd` omitted `--doctest-modules` while the merge
suite runs doctests. Run unedited, `--workers 2`:

| result | value |
|---|---|
| merged / needs_human | **2 / 0**, no review rejections |
| master | 782 passed (doctests included); vendored OMD untouched |
| cost | $0.47 (workers $0.16, reviewer $0.31) + $0.07 planning |

**But master now carries two real bugs**, both confirmed by running them in the
sandbox afterwards, both invisible to the worker's tests, the review and the merge
suite: `remove_query_params`/`replace_query_param` return a URL whose `to_text()` is
updated while `qp`/`query_params` still hold the original values (the reviewer
approved with an incorrect explanation of why it was fine); and `setlist(nan, [9])`
leaves the dict unchanged, silently dropping the new value. They are the same two
defect classes bench-2's reviewer caught only some of the time.

Reading: the planner's decomposition was sound and the doctest gap did not bite; the
weak point is again the gate, not the plan. **Escalation rate is not the whole
metric**: a run can merge everything and still ship defects the tests do not assert.
The project needs a silent-defect check (behavioral probes run after the fact, as
here) alongside merged / needs_human, and a stronger gate (§11's probes, which
caught both defect classes, need a false-rejection fix first).


**Second LLM-planned run (2026-11-11, bench-1's goal in prose, `~/seam-demo/bench4`),
with a silent-defect check.** Before the run, behavioral probes were written from the
feature descriptions alone (`examples/boltons/bench1_probes.py`, committed before
any agent code existed). The goal text listed the 8 features and quoted the full suite
command. The planner ($0.08, 14,665 tokens metered by the proxy) produced the same 8
disjoint module + test-file tasks as the hand-written plan, no dependencies, and noted
on its own that urlutils' `OrderedMultiDict` import does not make the URL task depend
on the dictutils one. This time every `test_cmd` included `--doctest-modules`, but the
goal quoted the suite command, so that is not evidence the gap is fixed. Run unedited,
`--workers 2`:

| result | value |
|---|---|
| merged / needs_human | **8 / 0**, no review rejections |
| master | 806 passed (doctests included) |
| silent-defect probes | **1 defect, inherited** (83 passed, 1 failed; see below) |
| cost | $1.36 (workers $0.45, reviewer $0.91) + $0.08 planning; proxy metered 120,789 tokens |

Run on bench-1's hand-planned master, the same probes give the same result: 1 failed.

**The one failure has a root cause that predates SEAM.** In boltons, `qp = query_params`
aliases a `cachedproperty`. Reading `url.qp` re-parses the URL's text and overwrites
the cached `query_params`, which silently discards any in-place edit, even on
unmodified boltons (checked in the sandbox). Both runs' `with_query_param` build their
result by editing `query_params` in place. So the URL they return reverts to the
original as soon as a caller reads `.qp`. The new method has a user-visible defect,
inherited from that bug, and building the result from new text would have avoided it.
The review approved it, reasoning only that the original URL's cache is untouched.
Bench-3's URL defect (above) has the same root cause: there too, reading `.qp` first
makes `replace_query_param` / `remove_query_params` return the original URL. Its
`setlist(nan, …)` defect is unrelated. The probe was split into its own test after
the run to classify this; no probe was weakened or removed.

Reading: on 8 independent features, the LLM planner matches the hand-written plan,
and the run merged everything. The only silent defect the probes found is one the
gate cannot see without knowing the host library's pitfalls: three runs out of three
fell into it. This is one run on a partitionable goal, written by the same assistant
that wrote the probes, so it is a data point, not a rate. Escalation on real code is
still unobserved (0 of 23 real-code tasks across bench-1 to bench-4).

**Replay benchmark (2026-11-12): goals SEAM's author did not write.** Seven merged
commits from boltons' October 2026 sweep (`examples/boltons-replay/`): the goal is the
contributor PRs' change summaries, extracted by a fixed rule; SEAM starts from the
fix's parent; the fix's own test files, run only afterwards, are the hidden check.
Controls: every parent is green, scores 0 target tests, and the fix scores all 28.
Each plan ran unedited, `--workers 2`; workers `claude-sonnet-5-5`. Caveat: those PRs
were themselves written by AI agents and describe the fix, so this measures planning
through integration given a described change, not diagnosis.

| goal | plan | outcome | hidden target tests | cost (plan + run) |
|---|---|---|---|---|
| r1 excutils, 1 PR | 1 task | **needs_human** (3 rejections) | 0/1 on master; **1/1 on the escalated branch** | $0.05 + $0.32 |
| r2 dictutils, 1 PR | 1 task | merged | 2/2 | $0.02 + $0.13 |
| r3 fileutils, 1 PR | 1 task | merged after 1 rejection | 3/3, **1 regression** | $0.02 + $0.31 |
| r4 statsutils, 3 PRs | 1 task | merged after 1 rejection | 3/3 | $0.02 + $0.33 |
| r5 setutils, 6 PRs | 2 tasks, same file, serialized | 2 merged | 8/8 | $0.04 + $0.71 |
| r6 three modules, 7 PRs | 6 tasks: 3 serialized on fileutils, 3 parallel | 6 merged, no rejection | 7/7 | $0.06 + $0.63 |
| r7 three modules, 4 PRs | 3 parallel tasks | 3 merged, no rejection | 4/4 | $0.03 + $0.24 |

Totals: 15 tasks, 14 merged, 1 escalated; 27 of 27 target tests pass where work
merged; 1 regression; $2.91. The planner's decomposition was sound every time: one
task per module, same-file fixes kept together or serialized, separate modules in
parallel.

**Both failures trace to the plan's contract, not to decomposition.**
- *r1, a false escalation* (the first escalation on real code). The planner added a
  requirement the goal did not ask for: test that a wrapped cause still renders
  inside its handler. The worker's test of that hit an unrelated edge case
  (`_DeferredLine.__str__` returns None when a source line is missing); the reviewer
  rejected its fix as out of scope, then rejected the weakened test, then the fix
  again. The escalated branch passes the maintainers' test with no regression. The
  reviewer told the worker to "propose it as a separate task"; no such channel exists
  (invariant 7: only the lead creates tasks), so the loop could only escalate.
- *r3, a silent API break.* The PR said files "remain unchanged when the source is
  missing"; the planner wrote "a missing source raises an error" into the contract
  under *preserve existing behavior*, though `rotate_file` returned silently. The
  worker's first attempt kept the old behavior; the reviewer, checking the diff
  against that contract (invariant 6), rejected it; the worker complied and rewrote
  the existing test `test_rotate_file_no_rotation` to expect the new error. The test
  file was in scope, so the full suite passed and the change merged. The maintainers'
  unchanged test fails on the result.

Reading: the lead's decomposition held up on independent goals; its contract did
not. A wrong contract is enforced by the very gate meant to catch defects, because
the reviewer checks against the spec, and an edited pre-existing test removes the
suite's protection. Two gaps follow: nothing verifies a plan's claims about existing
behavior, and nothing flags a diff that changes a pre-existing test's assertions.
Seven goals: a data point, not a rate.

*Follow-up, same day.* The second gap is closed by the existing-test guard (§2), and
the planner now declares `may_change_tests` and is told to read the code before
calling a behavior existing (§12 rules). r3 rerun from scratch: the new plan states
the missing-file behavior correctly ("return None doing nothing (existing)") and
lists exactly the 2 tests the maintainers changed; it merged on the first attempt,
3/3 target tests, no regression ($0.05 + $0.16). One rerun cannot separate the new
rule from run-to-run variance; the guard itself is checked offline against r3's
original rewrite (`tests/test_existing_tests.py`). The first gap, verifying a plan's
claims, stays open.

*Full rerun, same day, with the guard, `may_change_tests` and claim probes*
(`results/2026-11-12/rerun/`; fresh clones, plans unedited, so the claim check only
reported). 13 tasks: 12 merged, 1 escalated; 27/27 target tests where work merged;
**0 regressions** (the morning run had 1); $0.33 planning + $2.40 runs. The guard
never fired: no run rewrote an existing test. r1 escalated again the same way, and its
branch again passes the hidden test: the planner again required a rendering test
inside the handler, and this time wrote no probe for that claim, so the check could
not flag it (in the claim-probe measurement above it did). Two runs, two false
escalations on r1: whether the planner probes a claim varies run to run, and the
worker still has no way to set the side bug aside as a separate task.

*Proposals, measured on r1* (§2; `results/2026-11-12/proposals/`). Two fresh r1 runs
(new plans) merged first try, 1/1 hidden, but neither plan set the trap (no
in-handler rendering requirement), so they say nothing about the channel. The
controlled trial reran the exact plan that escalated in the rerun, on a fresh clone,
with the channel: the worker fixed only `full_trace`, set the `_DeferredLine.__str__`
bug aside as a proposal, marked the dependent test `xfail(strict=True)`, and the
reviewer accepted the deferral. Merged on the first attempt, 1/1 hidden target test,
no regression, $0.12 (the escalated run: 3 attempts, $0.25 and a human). One trial
of one trap: it shows the mechanism works as designed, not how often.

---

## 13. MCP server (built)

**Constraint served: the human in the loop, reachable (invariant 9).** Escalations
need a human ruling, and the person may not be at the terminal. `seam-mcp` (`seam_merge/mcp_server.py`)
exposes the CLI as MCP tools over stdio, so any MCP client can read state and rule on
escalations: Claude Code, Claude Desktop, or either one used remotely through its own
remote access. SEAM itself opens no port, so it adds no network attack surface.

**Tools.** `environment` (seam, Python and Claude Code versions; the sandbox: engine
running and image present, or UNSAFE host; which credential variable is set, by name
only; state dir, repos, budget cap), `status`, `inspect`, `list_plans`, `show_plan`, `list_jobs` and `job` read
only. Each job's log starts with `[seam-mcp] job: <label>` (e.g. `plan test3
(revision in place)`, `run c1 on repo, cap $1.00`); `list_jobs` shows it with the
job's state, newest first, and under a failed job its error: the CLI's own
`seam: <Error>: <message>` line, else the log's last line (an uncaught exception),
else the signal that killed it. `job` shows that error in full above the log. A job id is its start second, made unique with a `-n`
suffix, and its log file is reserved atomically. `resolve`, `rework`,
`rereview`,
`cancel` and `amend` (with a saved plan) call `cli.main`, so they take the writer lock (§5) and obey the same
rules (§3, human rulings). `save_plan` validates with `plan_from_dict` before saving.
`draft_plan` with `base` equal to `name` revises that plan in place (`seam plan`
with `--base` = `--out`): the previous version is copied to `<name>.prev.json` and the
new one is swapped in atomically only when planning succeeds, so a failed revision
leaves the plan as it was. Any other existing name is refused.
`draft_plan` and `run` start `seam` as a detached background process that logs to
`<state-dir>/jobs/<id>.log`, and return at once. The job's own wrapper process
(`seam_merge.mcp_server --run-job`) appends `[seam-mcp] exit <code>` when `seam` ends, so
`job` reports how it finished even if the server exited or restarted meanwhile. `run` holds the writer lock itself, so
the server never writes task state concurrently with a team, and it is refused up
front if another writer is active.

**Limits fixed at launch, not by the client.** One `--state-dir`; the repos a client
may plan or run on (`--repo`, repeatable; any other path is refused; `tools/list`
offers them as the `repo` argument's `enum`, and a call may omit `repo` only when
exactly one is allowed); and
`--max-budget-usd`, the ceiling for any one run or plan. Every spending call must also
give an explicit `budget_usd`. Plan names are restricted to `[A-Za-z0-9_.-]`, so
nothing is written outside `<state-dir>/plans/`. A client, or a prompt injected into
one, can therefore neither aim SEAM at other paths nor start an uncapped run. Tool
annotations mark the read-only and destructive tools, and the server's instructions
tell the model to confirm with the user before rulings and spending.

**Clients.** Any MCP client over stdio: Claude Code, Claude Desktop and the official
`mcp` Python client were run against it; Cursor, Gemini CLI (both `mcpServers` JSON)
and Codex CLI (`[mcp_servers]` TOML) are documented in the README from each client's
own MCP setup, not yet run. This is about who *drives* SEAM; the agents doing the work
inside it are Claude Code only, and another runtime needs a `Worker` adapter plus
credential-proxy support for its vendor's API (§10, invariants 8 and 13).

**Credential.** The server inherits the environment of the client that starts it, and
passes it on to the `seam` processes. The real credential still reaches only the
credential proxy (§10); it is never a tool argument or a tool output.

**Protocol.** Newline-delimited JSON-RPC 2.0, tools only (`initialize`, `ping`,
`tools/list`, `tools/call`), protocol versions 2024-11-05 to 2025-06-18. It uses only
the standard library, since SEAM has no runtime dependencies. Unit tests cover the
protocol, every refusal and the job plumbing. The official `mcp` 2.3.0 client was run
against it over stdio (initialize, list, call, an over-cap refusal, a cancel) from a
scratch venv; it is not a SEAM dependency.

**`seam-ui`: a page for trying the tools by hand** (`seam_merge/mcp_ui.py`,
`mcp_ui.html`). It is an MCP client, not a second front end. It starts the real
`seam-mcp` as a child, passes the launch limits through unchanged, and forwards each
call over stdio, one at a time. So everything above (limits, refusals, locking) applies
to the page unchanged, and the page tests the server itself. It is a developer tool,
not the product UI the current milestone (CLAUDE.md) defers. Its "Start here" view
(2026-12-03) is a guide over the same tools for someone new to SEAM: the steps in plain
words, a glossary, and the next action read from `loop`, `status` and `list_jobs`
(a task in `needs_human` first, then a running job, then the loop's phase). It calls
nothing the forms do not, and starts nothing by itself. Each view has a URL in the
fragment (`view`, plus `task`, `name`, `job` or `plan`); opening one runs only a
read-only view, and `action` is never a link key, so no link can start a job.
Notices (a toast, and a desktop notification once allowed) come from the same reads
every 15 s: a job that ends, a task that turns `needs_human` or `merged`, and a loop
phase that turns `approve`, `paused`, `done` or `stopped`. The first read of a page
is only a baseline. Unlike `seam-mcp` it opens a port, so:
it binds 127.0.0.1 only; each API call must carry a random per-launch token in an
`X-Seam-Token` header (a cross-site page cannot set it without a CORS preflight the
page never grants); and the Host header must name the loopback address, which blocks
DNS rebinding. The token travels in the URL fragment, so it never appears in a request
line or a log. Agent-written text (diffs, notes, plans) is rendered as text, never as
HTML. *Live job logs* stream over a WebSocket (`/api/logs/<job>`, stdlib RFC 6455,
server-to-page text frames): the server tails `<state-dir>/jobs/<job>.log` (a job
name matching the plan-name pattern, never a path) and sends a close frame once the
job's exit line is written; the page then shows the job's final state. A browser
cannot set a header on a WebSocket, so the token comes as a subprotocol
(`["seam", token]`), and the Origin must be the page's own: browsers let any site
open a WebSocket to localhost, so without that check a malicious page could read
job logs (cross-site WebSocket hijacking). Host is checked as for every request.
Without a WebSocket the page polls instead.
*Job notifications:* the page checks `list_jobs` every 15 s; a job that ends while it
is open (running before, or new since the last check) raises a toast and, once the
user allowed it ("Notify me"; 127.0.0.1 counts as a secure origin), a desktop
notification; a failure carries its error. Clicking either opens the job. Jobs that
had ended before the page opened stay quiet. Page-side only: nothing is sent off the
machine. Tests drive a real `seam-mcp` child through the page's HTTP API.

## 14. Host mode — `--unsafe-host` (built; opt-in, unsafe)

**Constraint served: reach, at a stated cost to safety.** Some machines have no
container engine (a locked-down laptop, a CI runner without Docker). Without one,
SEAM could not run at all. `--unsafe-host` on `plan` and `run` (and as a launch flag
of `seam-mcp`/`seam-ui`) runs everything on the host instead. **It suspends
invariant 10 and weakens invariant 13**, so it is opt-in per launch, prints a warning
every time, and is never a default. An MCP client cannot select it: only the
server's launch flags decide (§13).

**What it gives up.** Agents (Claude Code with `--dangerously-skip-permissions`),
agent-written code, and every test run execute as the invoking user, with that
user's files and open network egress. A prompt-injected worker can do anything that
user can do: read or change files outside its worktree, rewrite the worktree's
`.git` pointer (no read-only mount), or send data anywhere. The preflight egress
check (§10) is skipped. Only the warning says egress is open.

**What it keeps.**
- Integration does not depend on the sandbox, so it is unchanged: worktrees,
  file-scope disjointness, scope-expansion requests, the independent review, the
  serialized merge, and the full-suite gate (invariants 1–9, 11, 12).
- The credential proxy (§10) runs as a host process (`HostCredentialProxy`) bound to
  127.0.0.1, serving only 127.0.0.1, with the same allowlist and token cap. It
  inherits the credential by env-var name. Workers get the proxy URL and a placeholder
  of the same kind. So the credential is in no worker's environment or argv, and the
  token cap still meters what workers send through the proxy. It is **not
  protected**: a same-user process can read the proxy's environment.
- `HostSandbox` gives each command an allowlisted environment (PATH, locale, TERM,
  TMPDIR, user/shell, TZ, plus the proxy's placeholder values) and a HOME of its own
  (`<state-dir>/tmp/host-home`). So no credential, `PYTHON*` or proxy setting from
  SEAM's environment leaks in, and the user's own Claude Code settings, hooks and
  MCP servers do not load into workers. A timeout kills the command's whole process
  group.

**`python` on the host.** Plans, suites and the claim and acceptance checks run
`python -m pytest`, as in the image; many hosts (macOS) have only `python3`, and the
first host-mode plan (2026-11-29) got exit 127 from both checks. When `python` is
missing and `python3` is not, `HostSandbox` puts a `python` -> `python3` link first
on the PATH it gives commands. An activated venv's `python` is found first. That
interpreter must have pytest and the project's dependencies (the user's setup, as
the image is in container mode). The preflight checks `python -m pytest --version`
with the commands' own environment: a failure stops `run` (when the suite is
pytest), `evaluate` and `loop` before anything is spent, with the fix; for `plan` and
`clarify` it is a warning (only their claim and acceptance checks need it).

**Requirements.** No container engine: host mode never calls Docker or Podman and
needs no sandbox image (`--runtime` is ignored; every container call in `cli.py` sits
behind the host-mode branch). `claude` and the suite's tools (e.g. `python -m pytest`) on the
host PATH, instead of in the image.

**Tested.** Unit tests run `HostSandbox` and `HostCredentialProxy` for real: env
allowlist, HOME, exit codes, process-group kill, and proxy health, refusal, log and
argv. No real-agent run in host mode yet. In particular, whether host Claude Code
picks the placeholder credential over a keychain login on macOS is unverified.

**Other container engines** are not host mode: `--runtime podman` keeps every
invariant (§9, Container engines).


## 15. Spec-first planning and the build loop (designed; steps 1–3 of 15.1 built)

**Constraints served:** invariant 7 (the lead owns the contract, and the contract
is where SEAM's real-code failures came from, §12 replay), invariant 9 (escalations
stay human), invariant 11 (everything bounded), and the per-goal budget cap. Two
borrowed ideas, adapted rather than copied:
- From google/elephant-goldfish-model: one context-rich *elephant* drafts, and
  *goldfish* reviewers in fresh context see only the document. A review in the same
  context as the draft is not independent. That is invariant 6, applied to plans.
- From cursor/plugins pstack: settle questions a run can answer by running; ask the
  human only for product or preference calls. Each unit of work ends in a verifiable
  state, and "tests alone are not sufficient": each also needs a concrete scenario
  with a pass condition.

### 15.1 Planning pipeline

```
goal ─▶ CLARIFY ─▶ SPEC (elephant) ─▶ PLAN ─▶ GOLDFISH REVIEW ⟲ ─▶ human approves ─▶ run
          │ decisions.json   spec.md      plan.json   findings; revise via --base
          └─ product/preference questions to the human; empirical ones settled by probe
```

1. **Clarify.** The planner reads the repo (read-only, sandboxed, as today) and
   returns `decisions`: open questions, each with options, a recommended default and
   why. For "make a car racing game": 2D or 3D, offline or online, platform, input,
   number of tracks, art style. Questions a probe can settle (does the repo already
   have a renderer? which test runner?) are settled by the planner and recorded as
   findings, not asked. The human answers in seam-ui or the CLI. An unanswered
   question takes its recommended default, and the plan records that it did.

   *Built* (CLI): `seam clarify --goal … --out d.json` runs `ClaudeCodeClarifier`
   exactly like the planner (read-only tools, sandbox, credential proxy) and writes
   the decisions file: each decision with `key`, `question`, 2–4 `options`,
   `recommended` (one of them), `why`, and `answer: null`; plus `findings`. At most 8
   decisions; validated by `coordinator/clarify.py` (no model imports). The human
   fills `answer` with an option or their own words. `seam plan --decisions d.json`
   gives the planner the goal followed by every decision as settled, marking each
   unanswered one "(no answer given: the recommended default)", and the findings;
   the plan file records `decisions` (`key`, `question`, `chosen`, `answered`). A
   malformed file fails before anything is spent. First real run (2026-11-29,
   "make a car racing game", empty repo): 7 decisions (view, platform, play mode,
   first-version scope, physics, input, art/audio), each with a fitting default;
   $0.03. One finding was wrong (it reported the snapshot's missing `.git` as "not a
   git repository"); the prompt now says the snapshot never has `.git`. One run: the
   question quality is not measured.

   *Built* (MCP and seam-ui): `clarify` starts the same job, saving into
   `<state-dir>/decisions/<name>.json`; `show_decisions` reads one (or lists them);
   `answer_decisions` sets answers by key (an option, the human's own words, or null
   for the default) and validates the file; `draft_plan` takes `decisions` (a saved
   name, never a path) and then needs no `goal`. A malformed decisions file fails the
   `draft_plan` call, not the job. seam-ui shows the decisions as a form (a radio per
   option, "other" for your own words, the recommendation and its reason, the
   findings) and offers to draft a plan from them.

   *Fixed stack* (`--stack`, MCP `stack`, a seam-ui field): the target's environment
   and versions as the human fixes them ("Python 3.12; pygame 2.6; desktop (Windows,
   macOS, Linux)"; items split on newlines, `;` or `, ` outside brackets). It is
   appended to the goal as settled, so the clarifier does not ask about it and the
   planner builds to it; the decisions file and the plan record it, and `plan
   --stack` replaces a decisions file's. SEAM does not install it: the sandbox image
   must provide it (§9), or the run uses `--unsafe-host`. Checked once (2026-11-29):
   with that stack the clarifier dropped its platform question and asked 7 others.
2. **Spec (elephant).** Goal + answers → `spec.md`: what the product does, the
   shared interfaces (the frozen contract of invariant 7), and non-goals. Claims about
   existing behavior keep their claim probes (§12). Each plan task's `spec_ref`
   names a spec section.
3. **Plan.** Tasks as today, plus one field per task:
   `acceptance`: a scenario and a pass predicate that a fresh-context evaluator can
   check on the merged tree (e.g. "start the game headless, drive 600 frames with
   throttle held: lap counter reaches 1, no exception"). `test_cmd` stays the task's
   own tests. Acceptance is the evaluator's check, not the worker's.

   *Built* (2026-11-29): the planner returns `spec` (markdown, required by its
   schema) and per task `acceptance: {scenario, code}`, where `code` is one
   self-contained pytest file that checks the scenario through the spec's interfaces.
   `plan_from_dict` validates both (optional in a hand-written plan); `Plan.spec`
   carries the spec, and a revision gets the base's spec. Acceptance stays in the plan
   file: `Lead.submit_plan` does not copy it into the task, so the worker's prompt
   never contains it (tested), like a maintainer's hidden test. At the plan
   checkpoint `check_acceptance` runs each test on the original snapshot in the
   sandbox (the claim-probe runner, its own directory): it must fail there ("fails
   today"); one that already passes checks nothing the task adds and is flagged, as
   are invalid ones and tasks without one. The results are recorded in the plan
   (`acceptance_check`), and seam-ui's plan summary shows each task's scenario. First
   real plan (greeter, "add shout and count_words", $0.05): a precise spec with
   non-goals, one task (correctly not split: both functions live in `lib.py`), and an
   acceptance test that fails today and checks only the new functions. Nothing runs
   the acceptance tests after merge yet: that is the evaluator (15.2).
4. **Goldfish review.** N reviewers, each a separate model run in fresh context,
   given only `spec.md`, the plan and the repo. No planner conversation. Lenses:
   - *comprehension*: can the spec be followed without the conversation that made it;
   - *contract vs existing behavior*: does the spec change public behavior the goal
     did not ask to change (the r3 failure);
   - *partition*: are scopes disjoint and minimal, is an indivisible feature split
     (it should be one task), are dependencies right;
   - *verifiability*: does every task have an acceptance scenario a run can check;
   - *completeness*: is any requirement of the goal or the answers unplanned.

   Findings carry severity (blocker, major, nit). The elephant (the planner, revising
   with `--base`, §12) proposes a fix for each blocker and major, or contests it. The
   human sees the findings and the changes.
5. **Stop.** Converged after 2 consecutive rounds with no unsettled blocker or
   major. Cap: 3 rounds. Churn (a finding lands on a line a fix just changed, or a
   settled finding comes back) goes to the human. Settled findings are not reopened.
6. **Approve, then run.** A plan never runs by itself.

### 15.2 The build loop (`seam loop`) — built (2026-11-29), not yet run with real agents

```
plan_k ─▶ run ─▶ escalation? ─yes─▶ PAUSE for a human ruling (§3); never auto-resolved
                   │no
                   ▼
              EVALUATE (goldfish, fresh context, sandbox):
                acceptance scenarios on the merged tree + worker proposals
                + review rejection notes  ─▶ gaps[]
                   │
          no gaps ─┴─ gaps ─▶ planner revises plan_k (--base; merged tasks dropped)
             │                    ─▶ GATE ─▶ amend goal_k → goal_k+1 ─▶ run ...
           DONE
```

- **Evaluate.** *Built, deterministic part* (`coordinator/evaluate.py`, `seam
  evaluate`, 2026-11-29): the target commit is exported and every merged task's
  acceptance test runs there in the sandbox (no network, no model call). Gaps:
  `broken` (merged, acceptance fails, with the failure), `not done` (the task's
  state, or never loaded; for an escalated or cancelled task also why: the human's
  latest ruling notes and the escalation note's first line, so an unattended revision
  does not repeat what failed), `unchecked` (the test could not run), and, not blocking,
  `untested` (merged with no acceptance test) and `proposal` (a worker's set-aside
  work, its own words). Complete = no broken, not-done or unchecked gap.
  `revision_goal` turns the gaps into the planner's next instruction (passing work
  left out, proposals marked unverified); `--out` writes it all as JSON. MCP
  `evaluate` runs it as a background job (report in the log and in
  `<state-dir>/evaluations/<plan>.json`); seam-ui's plan editor has "Evaluate on
  target". Checked end to end (2026-11-29): the planner-written acceptance test of
  the greeter plan passed on a merged `main` and the plan reported complete. Not
  built yet: the model-based judgment below.

  A fresh-context evaluator, not the lead or any worker, checks the
  merged tree against the spec. It runs every merged task's acceptance scenario in
  the sandbox and reports, with evidence, what is missing, broken, or worth
  improving. Worker proposals (§2) and review rejection notes are inputs. Gaps it
  cannot evidence by a run are labelled unverified.
- **Update.** The planner revises the plan with the gaps as the goal (`--base` with
  the goal's merged tasks left out, §12). The change list is the round's record.
  The new plan enters through `amend` (§3), so spend carries over and merged work
  stays.
- **Gate.** Default: the loop pauses after each update for the human to approve
  or edit the revised plan (seam-ui shows it). `--auto` (opt-in) skips that pause.
  It is labelled unmeasured and warns at launch until the lead has been measured
  planning unattended (CLAUDE.md milestone). Escalations pause the loop in both
  modes.
- **Grow** (built 2026-12-03, not yet run with real agents). A complete plan ends
  the loop unless it may grow. `--roadmap FILE` is Markdown written by the human: the
  text before the first heading is the product vision, and each `## title` is one
  milestone, built in order. The file is re-read at every milestone, so the human
  can add, edit or reorder the milestones not yet done while the loop runs. Done
  milestones are tracked by title, and a finished loop reopens on `seam loop` when
  the roadmap has gained one. `--grow N` lets the lead, once the roadmap is
  finished (or with none), choose up to N milestones itself toward the vision
  (`--vision`, else the roadmap's preamble, else the plan's spec). The lead is still
  the sole task producer (invariant 7): each milestone is a `plan --base` whose goal
  names the milestone, or asks the lead to choose one and say why in `notes`. Worker
  proposals ride along unverified, as in a revision. The milestone enters through
  the same gate and `amend` as a revision, so review, merge and escalation are
  unchanged. Without `--auto` the human approves every milestone plan, including
  the ones the lead chose. With `--auto --grow` the lead chooses and builds features
  unattended; that warns at launch, and it is the least measured mode of all.
- **Stop.** Plan complete (the evaluator finds no gap with evidence, twice in a
  row) and nothing left to grow into; total loop budget spent; round cap (default
  5 fix revisions, counted per milestone); the `--grow` cap; a suspect test (below,
  a pause, not a stop); churn (the same gap
  reappears after the task meant to fix it merged, or the same task escalates in two
  rounds); or an escalation (pause, not stop). Every stop names its reason and the
  next step.

*Built.* `coordinator/loop.py` decides and runs nothing: `LoopState` (saved as
`<state-dir>/loop.json` after every step) and `advance` functions for each outcome
(`after_run`, `after_evaluate`, `after_revise`, `approve`, `after_amend`, `resume`,
`stop`), plus `drive`, which carries the phases out through injected steps. `seam
loop` (cli.py, `CliSteps`) performs each step as the ordinary command in-process —
`run` (with the plan on the first round), `evaluate` (the current plan plus every
earlier round's passed acceptance tests, keyed `key@goal`, as a regression check),
`plan --base --base-goal` with the evaluation's `revision_goal`, and `amend` to the
goal `<name>-r<k>` (the plan file `plans/<name>-r<k>.json`) — so their checks, locks
and budgets apply unchanged. Names never collide: a new loop's `<name>` is suffixed
(`-2`, `-3`, ...) when an earlier loop in the state dir has goals or plan files under
it, and a revision takes the first free `<name>-r<k>`, `-r<k>-b`, ... (neither a goal
the store has nor an existing plan file), so a loop never overwrites another's plan
nor hits `GoalAlreadyLoaded` (found 2026-12-04: a second loop on a plan with the same
goal tried to load `racing-game-polish-r2` again). A loop started on a revision plan
(`plans/<goal-id>.json`, whose `goal` field is still the first plan's) without
`--goal` uses `<goal-id>` when the plan's own goal does not hold its tasks and
`<goal-id>` is loaded, and says so; before, it found no tasks, called them "never
loaded", and re-planned merged work. The loop
holds only its own `loop.lock`, never the writer lock. Budget: one ceiling for runs
and revisions together (run spend carries across amended goals, §8; revision cost is
read from the plan file's `cost_usd`). Phases that wait for the human: `approve`
(`seam loop --approve`, after editing the pending plan if wanted) and `paused`
(escalations; `seam loop` resumes once none is left). Stops: complete; budget; the
round cap (`--max-rounds`, revisions); no progress (blocking gaps did not go down
after a revision); a run stopped by a limit; `--stop`. `--auto` skips `approve` and
warns at launch; escalations still pause it. Sandbox flags are fixed when the loop
starts, and continuing it with a different `--unsafe-host` is refused. Tests cover
every decision, the driver over scripted steps (approval, auto, escalation pause,
no-progress stop, a failing step leaving its phase to retry) and the commands each
step builds. Growth adds the phase `grow` (after a complete evaluation, when a
roadmap or `--grow` is set): `next_milestone` closes the finished milestone, then
drafts the next roadmap milestone, or a lead-chosen one while `grown < grow`, or
ends the loop. A milestone is drafted with `plan --base --fresh-goal`: its goal
(vision, milestone, proposals) replaces the base plan's goal text instead of being
chained onto it as a fix revision's is, so the prompt does not grow with every
milestone and only the current one reads as next. The no-progress check and the round cap look only at the current
milestone's rounds. `--roadmap`, `--grow` and `--vision` may also be given when
continuing a loop (`--auto` may not: it is fixed at start). They are saved even when the continue
does nothing else (a loop paused on open escalations). *Suspect tests* (2026-12-04):
when a revision made no progress and every blocking gap left is a `broken` test that
has never passed in any evaluation, the loop pauses instead of stopping, naming the
tests: a test that cannot pass even after a revision aimed at it merged may be what
is wrong. In the racing loop, round 9's test registered a 2-letter name that the code
rightly refuses, so it timed out every round, while the fix task's own test passed.
Only a human can tell which is wrong. `seam loop --drop-test key@goal [--why]` is that
ruling for an earlier round's test: the test is no longer run, it is listed under
`dropped`, and the loop evaluates again (it also reopens a stopped loop). A current
plan's test is fixed in the plan file. The loop never drops a test by itself. A test
that once passed and now fails is a regression and still stops the loop; the stop
reason names the gaps (`task (kind): first line of the error`), and for an earlier
round's test it says the test may be obsolete after a planned change and how to drop
it (the racing loop's round-1 test still wanted How to play on index.html after a
milestone moved it to settings.html). Each history entry keeps its blocking gaps, and
`--status` prints the last evaluation's. *Notices:* `seam loop --notify CMD` (else
`$SEAM_LOOP_NOTIFY`) runs CMD when the loop waits, ends or a step fails, with the
message as its last argument and `$SEAM_LOOP_PHASE`/`$SEAM_LOOP_REASON` set; it is
the human's own command, so no MCP tool sets it, and a failing one only warns. A run step whose goal is
loaded with every task merged or cancelled (a human cancelled the last unfinished
ones) runs nothing and goes to evaluation, where the cancelled work is `not done`
and the revision re-plans it; `seam run` itself would refuse with "no unfinished
tasks".

*First real loop (2026-11-29, `--unsafe-host`, greeter case 1 plus acceptance tests,
one of which checks something the task description leaves out: `count_words(None)
== 0`).* Round 1: both tasks merged ($0.06); the evaluator ran the hidden test and
reported `count` broken (`AttributeError: 'NoneType' object has no attribute
'split'`); the revision ($0.03) planned exactly one task, `count_none_fix`, with its
own acceptance test. Approved; round 2 merged it and evaluated complete, re-checking
`shout` from round 1. About $0.13 in all. Two loop defects it exposed, both fixed:
(1) an earlier attempt's plan had an acceptance test that was not valid Python; the
evaluator called it unchecked, but the loop sent that to the planner, which, asked
for work nobody had shown missing, invented a requirement (and said so). Unchecked
gaps now pause the loop for the human to fix the test, and the loop then evaluates
again; and a plan's acceptance code must parse when it is loaded. (2) Round 2 did not
re-run `count`'s own test, because only passing tests were carried forward; every
merged task's test is now carried, passing or not (re-evaluated on the finished
repo: `count` passes). One loop, one small repo: not a measurement.

MCP: `loop_start` (a saved plan; budget capped by the server's limit) and `loop`
(`status`, `continue`, `approve`, `stop`); the running steps are background jobs.
Both take `roadmap` (Markdown text, which the server saves as
`<state-dir>/roadmap.md`, so a client names no host path), `grow` (0-10) and
`vision`. Growth without `auto` waits for approval, so it needs no launch flag.
`loop` status appends the text of the server's own `roadmap.md` (never a file a CLI
user named). seam-ui shows `roadmap` and `vision` as text areas, offers Resume in
the `grow` phase, and "Add milestones…" in every phase but `stopped`: the loop form
with `continue` and the current roadmap filled in, so editing it adds milestones and
reopens a finished loop.
`auto` is refused unless `seam-mcp` was launched with `--allow-loop-auto` (`seam-ui`
passes it through): like `--unsafe-host`, unattended planning is the operator's
choice at launch, never a client's. seam-ui shows the loop's round, phase and reason
with the buttons that apply (open the pending plan, approve and continue, continue
after rulings, stop).

### 15.3 Further plan suggestions (from measured failures)

- **Interface tasks first.** A shared interface is its own task that merges before
  its users (`blocked_by`). Today the contract lives only in `spec_ref` prose, and
  case 2 shows what a stale contract does.
- **Public-API diff in review.** For library goals, the goldfish contract lens
  compares the spec against the target's public signatures and documented behavior.
  r3's silent break would have been a blocker there, before any worker ran.
- **Acceptance from the spec, not the old code.** Review probes falsely rejected
  3/4 correct fixes because they encoded quirks of the original code (§11).
  Acceptance scenarios are written from the spec, by a context that has not read
  the implementation.
- **A cost estimate before run.** Tasks × measured per-task cost (§8, §12
  results), shown at the approval gate.

### 15.4 Build order and measurement

Separate commits, each with tests and doc updates: (1) `decisions` and the clarify
step; (2) `spec.md` and the `acceptance` task field; (3) goldfish plan review and its
stop rules; (4) the evaluator; (5) `seam loop` with the gate, then `--auto`. Each
stage is behind the `Planner` interface or a new `Evaluator` interface, with no model
runtime in the engine (invariant 8, Conventions).

**Measurement before any claim:** the replay benchmark (§12) with and without
stages 1–3: false escalations, post-merge defects found by probes, hidden-test pass
rate, and planning cost. Until then this section's benefits are unverified.

## 16. The web: research, vendored dependencies, and an opt-in worker network (built 2026-12-04; not yet run with real agents)

**Why.** A real loop (racing, 2026-12-04) had two roadmap milestones it could not do
offline: "research Wild Animal Racing Game" and "research whether we can use
three.js". The research milestone became a docs task, whose worker had no web tools
and wrote "without internet access"; it recommended keeping the 2D canvas, and the
game stayed 2D. Workers are offline on purpose (invariant 10): a worker runs
agent-written code, so a web page that injects instructions could make it send out
the code it can read, or fetch and run something, before review sees its diff. The
constraint served here is **isolation**: give the web to what needs it, with nothing
to leak or run, and keep it away from what writes code. Three parts, the first two
on by default:

**A. The researcher (`seam research`; on by default).** A fourth read-only agent
beside the planner, clarifier and reviewer (`planners/claude_code.py`,
`ClaudeCodeResearcher`): Claude Code with **only WebSearch and WebFetch**, run over an
**empty directory** — no repository, no shell, no file tools — so a hostile page
finds nothing to read and nothing to run. In a container it runs on `seam-open`, a
network that is NOT internal, behind a credential proxy on that network
(`CredentialProxyContainer(open=True)`): the real credential stays in the proxy and
the researcher gets the placeholder (invariant 13 holds). Under `--unsafe-host`, on
the host with the host proxy. Its output is a markdown report (findings, options,
pinned versions and licenses, sources; "unverified" in its footer) that the human
reads and `seam plan --research FILE` gives the planner as *data, not instructions*
(capped at 24k characters). In the build loop, a roadmap milestone whose title starts
with "research" is done by the researcher instead of a plan: no tasks, no code; the
report is kept (`LoopState.research`) and every later plan gets it. `seam loop
--offline` turns this off: such a milestone is planned as ordinary work. Over MCP:
`research`, `show_research`, and `draft_plan`'s `research` (saved names, never
paths).

**B. Vendored dependencies (on by default).** A third-party file the product needs
(a browser library, a font) is a task of type `vendor`, planned by the lead (invariant
7) as `vendor: [{name, version, url, dest, license}]`. **No agent downloads or writes
it.** `seam plan` downloads each url on the host (https only, redirects too; at most
50 MB; bytes are data, never run), records its `sha256` in the plan, and caches the
bytes in `<state-dir>/vendor-cache/<sha256>`; the plan's `vendor_check` and its
printout show url, size, hash and license for the human to approve. The task's
spec_ref becomes its pinned entries, its test_cmd a hash check, its acceptance a
pytest file that fails until the files and manifest match. At run, the
`VendorWorker` (`workers/vendor.py`, behind the ordinary `Worker` interface,
invariant 8; no model) writes the cached bytes (re-downloading only if the cache is
gone, and refusing if upstream changed: the hash is the human's approval) and adds
the entries to **`seam.deps.json`** at the repository root:
`{"vendored": [{name, version, url, sha256, dest, license}]}`. The manifest lives
in the repository because the product depends on it with or without SEAM; `seam deps
verify --dir <checkout>` re-checks it. Package-manager dependencies keep their own
lockfile; the manifest lists only copied files. The review gate adds a deterministic
check before tests (`deps.vendor_problems`): no task may change a file the base
manifest pins; only a vendor task may change the manifest; a vendor task may change
only its own entries and the manifest, and every entry must match its file. A vendor
task passing that check and its own test is approved without a reviewer model (SEAM
wrote it from bytes approved by hash: nothing for a model to judge; the gate is
independent of the VendorWorker, invariant 6). The merge-time full suite runs as for
any task (invariant 5). The manifest is one shared file, so two vendor tasks never
run at once (disjointness, invariant 2). `--offline` (plan or loop): the planner is
told to plan no vendor task, and any vendor task is left unpinned (it fails if run).

**C. `--worker-network` (opt-in, UNSAFE).** `seam run`/`seam loop --worker-network`
(and `seam-mcp`/`seam-ui --worker-network`, at launch only, never a client's
argument, like `--unsafe-host`) puts the workers on `seam-open` and gives them
WebSearch and WebFetch. A warning is printed at every launch. Credentials still stay
in the proxy; what is lost is the network isolation of code-writing agents, which is
why A and B are the default and C is for code you would publish anyway. Under
`--unsafe-host` workers already have open egress (§14); the flag adds the web tools.

Unverified: none of A–C has run with real agents yet; the researcher's report quality
and whether the planner uses vendor tasks well are unmeasured.
