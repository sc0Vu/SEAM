---
name: seam-build
description: Drive SEAM to build or grow a product in a repository: clarify a goal, plan it, run the build loop, add features with a roadmap (`--roadmap`, `--grow`), and bring escalations to the human. Use when the user asks to build something "with SEAM", start or continue `seam loop`, add features to a running loop, or asks why the loop stopped.
---

# Building with SEAM

SEAM runs a team of agents on one repository: a lead plans file-scoped tasks,
workers build them in parallel worktrees, and an independent reviewer plus a
serialized merge engine integrate them. Your job is to operate it for the user,
not to do the workers' job.

## Rules (do not bend)

- **Run on a dedicated clone.** SEAM moves the target branch itself. If the
  user points at their working copy, make or ask for a separate clone.
- **Never rule on an escalation.** A task in `needs_human` is the user's call.
  Show it (`seam inspect --task N`), explain it, and ask. Do not run
  `resolve`, `rework`, `rereview` or `cancel` unless the user tells you which.
- **Do not add `--auto` or `--unsafe-host` on your own.** Both are opt-in. Use
  them only when the user asks, and repeat the warning SEAM prints.
- **Always set a budget** (`--budget-usd`). Ask the user for the ceiling if they
  gave none. A game or app with several milestones needs far more than the
  default of 5 USD.
- **Do not add `--worker-network` on your own.** It gives code-writing agents
  the internet; only the user opts in. Research and vendored files need no flag.
- Secrets come from env vars only (`CLAUDE_CODE_OAUTH_TOKEN` or
  `ANTHROPIC_API_KEY`). Never write one into a file or a command line.

## 1. Clarify and plan

```sh
seam clarify --repo <clone> --goal "<prose>" --stack "<e.g. Python 3.12; pygame 2.6>" --out d.json
# show the user each decision; write their answers into "answer" in d.json
seam plan --repo <clone> --decisions d.json --out plan.json
```

Show the user the plan (tasks, file scopes, acceptance tests) before running.
An indivisible feature is one task, not a team.

Research first when the goal needs facts from the web (another product, a library
to choose): `seam research --question "<what to find out>" --context "<the
product>" --out r.md`, show the user the report, then plan with `--research r.md`.
The researcher sees no code. A plan may include a `vendor` task: SEAM downloads
the file and prints its url, hash and license; point those out to the user
before they approve.

## 2. Write a roadmap when the product is bigger than one plan

The loop stops when the plan is complete. To keep building, write a roadmap:
Markdown, with the vision before the first heading and one `## title` per
milestone, in build order.

```markdown
A 3D kart racing game where animals race each other.

## Track
One oval track with laps and a finish line.

## Animals
Three animal racers with different speed and handling.
```

A milestone whose title starts with "research" (e.g. `## research 3D engines`) is
done by the web researcher, not by workers; its report goes to every later plan.

Write a roadmap this way:
- Make each milestone small enough for one round: a few tasks, testable.
- Give each milestone a distinct title. Titles are how finished milestones
  are tracked.
- Describe what the user can see or do, not how to code it.

## 3. Run the loop

```sh
seam loop --repo <clone> --plan plan.json --budget-usd <N> \
    --roadmap road.md [--grow K]
```

- `--roadmap`: after the plan is complete, build each milestone in order.
- `--grow K`: once the roadmap is finished, the lead chooses up to K more
  milestones itself toward the vision. Say so plainly to the user: the lead
  picks those features.
- `--vision "<text>"`: sets the vision when there is no roadmap preamble.

The loop runs until it needs the human. Check where it is:

```sh
seam loop --repo <clone> --status
```

| phase | what to do |
|---|---|
| `approve` | Show the user the pending plan (path in the reason). After they approve or edit it: `seam loop --repo <clone> --approve` |
| `paused` (escalation) | `seam status`, `seam inspect --task N`; explain; the user rules; then `seam loop --repo <clone>` |
| `paused` (acceptance test could not run) | Fix that test in the plan file it names, then `seam loop --repo <clone>` |
| `paused` (test(s) "never passed") | Read the named test against the code and explain to the user which looks wrong. Only on their ruling: `seam loop --repo <clone> --drop-test key@goal --why "<why>"`, or fix the code |
| `done` | Complete. To build more, add a `## milestone` to the roadmap and run `seam loop --repo <clone>` again |
| `stopped` | Read the reason (budget, round cap, no progress, grow cap) and tell the user. A no-progress stop names the failing tests; if one is an earlier round's test that a planned change made obsolete, explain that, and only on the user's ruling run `--drop-test key@goal --why "…"` (it reopens the loop). Otherwise a new loop needs `--plan` |

## 4. Add features while it runs

- Append a `## title` section to the roadmap file. The loop re-reads the file
  at every milestone, so the new milestone gets built after the ones before it.
- To attach or replace a roadmap, or raise the grow cap, on a running or
  finished loop: `seam loop --repo <clone> --roadmap road.md --grow K`.
  (`--auto` cannot be added this way: it is fixed when the loop starts.)
- Workers' set-aside ideas: `seam proposals --out ideas.txt`. Show them to the
  user; they are unverified, and only the user decides which go into the
  roadmap.
- To change direction instead of adding to it: `seam plan --base <plan>
  --base-goal <goal> --goal "<change>" --out new.json`, then
  `seam amend --from-goal <goal> --plan new.json`.

## Reporting

- Tell the user what merged, what is waiting on them, and the spend so far
  (`seam status`).
- Do not call anything measured that SEAM has not measured. The lead's
  unattended planning (`--auto`, `--grow`) is unmeasured.
- Over MCP the same loop is `loop_start` and `loop`, with `roadmap` given as
  text, plus `grow` and `vision`.
