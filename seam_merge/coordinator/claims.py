"""Check a plan's claims about existing behavior against the code (doc §12).

A task's contract often states what the code does today ("a missing file is
ignored", "keep < 1 raises ValueError"). If such a claim is wrong, every later gate
enforces it: in the boltons replay (§12, r3) the plan said a missing file raised,
the reviewer rejected the worker's correct code for not raising, and a behavior
change merged. So the planner backs each claim with a probe, a small pytest test
asserting it, and the probes run on the untouched snapshot before any work starts.

On the original code a failing probe is unambiguous evidence: either the claim is
false or the probe is. Either way a human looks before `run` (the plan checkpoint).
Probes are agent-written code: they are parsed on the host, never executed there,
and run only in the sandbox (invariant 10).
"""

from __future__ import annotations

import ast
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from seam_merge.sandbox.base import Sandbox

CLAIMS_DIR = "seam_claims"
ACCEPTANCE_DIR = "seam_acceptance"
_REPORT = ".claims-junit.xml"
# Words that mark a statement about how the code behaves today. The planner is told
# to probe each one (planners/claude_code.py); `unprobed_claims` flags the misses.
CLAIM_WORDS = ("existing", "unchanged", "still", "keep", "preserve", "currently")
_CLAIM_RE = re.compile(r"\b(existing|unchanged|still|keeps?|preserv\w*|currently)\b", re.I)


@dataclass(frozen=True)
class ClaimResult:
    """One probe's outcome: `holds` (passed), `false` (failed or did not import),
    `invalid` (not Python; not run) or `not run` (the sandbox could not run pytest)."""

    task: str
    name: str
    outcome: str
    detail: str = ""


@dataclass(frozen=True)
class UnprobedClaim:
    """A task whose spec_ref states current behavior but carries no probe: nothing
    checked those statements. `sentences` counts them; `excerpt` is the first."""

    task: str
    sentences: int
    excerpt: str


def unprobed_claims(tasks: list[dict], snapshot: Path | None = None) -> list[UnprobedClaim]:
    """Tasks with no `claim_probes` whose spec_ref uses a claim word (CLAIM_WORDS).
    A wording heuristic for the human at the plan checkpoint, not a verdict: it can
    flag a sentence about new behavior that happens to say "keep", and a task that
    has some probes is never flagged, since probes cannot be matched to sentences.

    Given the `snapshot` the plan was drafted from, an empty one (a new project: no
    files) flags nothing: there is no current behavior for a sentence to claim, so
    every hit would be a false alarm. A non-empty repository is checked in full,
    including tasks that only create new files, since their spec_ref may still state
    how other, existing modules behave."""
    if snapshot is not None and not any(p.is_file() for p in Path(snapshot).rglob("*")):
        return []
    out = []
    for t in tasks:
        if t.get("claim_probes"):
            continue
        sentences = [s.strip() for s in re.split(r"(?<=[.;])\s+|\n+", t.get("spec_ref", ""))]
        hits = [s for s in sentences if _CLAIM_RE.search(s)]
        if hits:
            out.append(UnprobedClaim(t["key"], len(hits), hits[0][:200]))
    return out


def _module(task: str, name: str) -> str:
    return "test_" + re.sub(r"\W", "_", f"{task}__{name}")


def check_claims(tasks: list[dict], snapshot: Path, sandbox: Sandbox,
                 timeout: float = 300) -> list[ClaimResult]:
    """Run every task's `claim_probes` on `snapshot` (the original code) in the
    sandbox; one result per probe, in plan order."""
    probes = [(t["key"], p["name"], p["code"]) for t in tasks
              for p in t.get("claim_probes", [])]
    return run_probes(probes, snapshot, sandbox, CLAIMS_DIR, timeout)


@dataclass(frozen=True)
class AcceptanceResult:
    """A task's acceptance test on the ORIGINAL code, before any work. It should
    fail there (`fails today`): it checks behavior the task adds. `passes already`
    means it tests nothing new; `invalid` (not Python) and `not run` as for claims."""

    task: str
    outcome: str
    detail: str = ""


def check_acceptance(tasks: list[dict], snapshot: Path, sandbox: Sandbox,
                     timeout: float = 300) -> list[AcceptanceResult]:
    """Run each task's `acceptance` test on `snapshot` (the original code) in the
    sandbox. A test that already passes cannot tell whether the task did its job,
    so the human hears about it at the plan checkpoint (doc §15.1)."""
    probes = [(t["key"], "acceptance", t["acceptance"]["code"]) for t in tasks
              if t.get("acceptance")]
    names = {"holds": "passes already", "false": "fails today"}
    return [AcceptanceResult(r.task, names.get(r.outcome, r.outcome), r.detail)
            for r in run_probes(probes, snapshot, sandbox, ACCEPTANCE_DIR, timeout)]


def run_probes(probes: list[tuple[str, str, str]], snapshot: Path, sandbox: Sandbox,
               directory: str, timeout: float = 300) -> list[ClaimResult]:
    """Write each `(task, name, code)` pytest file into `snapshot/directory` and run
    them all in one sandboxed pytest; one result per probe, in order. The code is
    agent-written: parsed on the host, never executed there (invariant 10)."""
    results: dict[str, ClaimResult] = {}
    runnable: dict[str, tuple[str, str]] = {}
    for key, name, code in probes:
        mod = _module(key, name)
        try:
            ast.parse(code)  # parsed, never executed on the host
        except SyntaxError as e:
            results[mod] = ClaimResult(key, name, "invalid", f"not valid Python: {e.msg}")
            continue
        runnable[mod] = (key, name)
        (snapshot / directory).mkdir(exist_ok=True)
        (snapshot / directory / f"{mod}.py").write_text(code)
    if runnable:
        (snapshot / _REPORT).unlink(missing_ok=True)
        run = sandbox.run(f"python -m pytest -q -p no:cacheprovider --junitxml={_REPORT} "
                          f"{directory}", snapshot, timeout)
        report = snapshot / _REPORT
        failed = _failed_modules(report.read_text(), directory) if report.exists() else None
        for mod, (key, name) in runnable.items():
            if failed is None:
                why = "timed out" if run.timed_out else f"exit {run.exit_code}"
                results[mod] = ClaimResult(key, name, "not run", f"pytest did not run ({why})")
            elif mod in failed:
                results[mod] = ClaimResult(key, name, "false", failed[mod])
            else:
                results[mod] = ClaimResult(key, name, "holds")
    return [results[_module(k, n)] for k, n, _ in probes]


def _failed_modules(junit: str, directory: str = CLAIMS_DIR) -> dict[str, str]:
    """`probe module -> first failure message` from pytest's JUnit report. A module
    that failed to import has no per-test cases, only one error entry naming it."""
    failed: dict[str, str] = {}
    for case in ET.fromstring(junit).iter("testcase"):
        where = f"{case.get('classname', '')}.{case.get('name', '')}"
        match = re.search(r"\b(test_\w+__\w+)\b", where.replace(f"{directory}.", " "))
        bad = [c for c in case if c.tag in ("failure", "error")]
        if match and bad:
            failed.setdefault(match.group(1), (bad[0].get("message") or "failed")[:300])
    return failed
