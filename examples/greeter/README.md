# greeter: the two v1 cases, run with real agents

A four-file repo (`lib.greet`, an app, two tests) and two plans:

| plan | tasks | expected outcome |
|---|---|---|
| `case1.json` | `shout.py` and `wordcount.py`, disjoint scopes | both `merged`, zero human touch |
| `case2.json` | rename `lib.greet` to `welcome` + a new `farewell.py` that still calls `greet` | one `merged`, the other `needs_human` (caught by the merge-time full suite) |

Case 2's plan is *deliberately* faulty: the lead hands one task a contract change and
the other the stale contract. The scopes are disjoint, so the claim lets them run in
parallel and each passes its own tests; only the merged tree breaks. The point is that
SEAM catches it and escalates instead of merging a broken main.

This is a toy repo. Passing here shows the mechanism works end to end; it is **not**
the escalation-rate benchmark, which needs a real codebase.

## Run it

Commands assume `seam` is on PATH (`pipx install seam-merge`; from a dev checkout,
`.venv/bin/seam`). Run them from the root of this repository.

```sh
# 0. once: a Docker daemon and the sandbox image (python + pytest + Claude Code)
colima start
seam image build

# 1. auth for the workers. Set exactly ONE of these, by env var only. It is handed
#    to SEAM's credential proxy; worker containers only ever see a placeholder.
claude setup-token                      # prints a long-lived token
read -s "CLAUDE_CODE_OAUTH_TOKEN?token: " && export CLAUDE_CODE_OAUTH_TOKEN
#    (or ANTHROPIC_API_KEY; the reviewer runs on the host with tools disabled,
#    using your normal login)

# 2. paths must live under $HOME: colima shares only $HOME with containers
examples/greeter/make_repo.sh ~/seam-demo/case1
seam run --repo ~/seam-demo/case1 --plan examples/greeter/case1.json \
    --state-dir ~/seam-demo/case1-state --budget-usd 3

examples/greeter/make_repo.sh ~/seam-demo/case2
seam run --repo ~/seam-demo/case2 --plan examples/greeter/case2.json \
    --state-dir ~/seam-demo/case2-state --budget-usd 3

# 3. look at what happened
seam status  --state-dir ~/seam-demo/case2-state
seam inspect --state-dir ~/seam-demo/case2-state --task 2
git -C ~/seam-demo/case1 log --oneline --graph main
```

## Grow it with a roadmap (`seam loop`)

`roadmap.md` adds two milestones after case 1, and `--grow 1` lets the lead choose
one more itself. Each milestone plan waits for `seam loop --approve`. Not yet run
with real agents.

```sh
examples/greeter/make_repo.sh ~/seam-demo/grow
seam loop --repo ~/seam-demo/grow --plan examples/greeter/case1.json \
    --state-dir ~/seam-demo/grow-state --budget-usd 3 \
    --roadmap examples/greeter/roadmap.md --grow 1
seam loop --repo ~/seam-demo/grow --state-dir ~/seam-demo/grow-state --approve  # each milestone
```

Add a `## title` section to the roadmap at any time: the loop reads it at every
milestone, and `seam loop` reopens a finished loop that has one left.

Each goal loads once per state dir: re-running `run --plan` there is refused. To
resume an interrupted run, call `run` without `--plan`; to start over, delete the repo
and state dirs and run `make_repo.sh` again.
