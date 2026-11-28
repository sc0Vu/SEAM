"""Clarify before planning (doc §15.1, step 1): the decisions a goal leaves open.

A goal in prose ("make a car racing game") leaves choices open that change what gets
built: 2D or 3D, offline or online, which platform. A planner that guesses them
silently writes a contract nobody chose, and every worker then builds to it (the
§12 replay showed a wrong contract is enforced, not caught). So a clarifier reads
the repository first and returns:

- `decisions`: product or preference questions only a human can answer, each with
  options, a recommended default and why;
- `findings`: facts it settled by reading the repository (language, test runner,
  existing modules), so they are not asked.

The human answers in a decisions file. An unanswered question takes its recommended
default, and the goal given to the planner says so, so a default is never mistaken
for a choice. Plain Python: the clarifier runtime lives behind `Clarifier`
(invariant 8), as the planner's does.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from seam_merge.engine.errors import SeamError
from seam_merge.engine.usage import Usage

MAX_DECISIONS = 8
_KEY = re.compile(r"^[a-z][a-z0-9_]{0,47}$")


class ClarifyError(SeamError):
    """A clarification or a decisions file is malformed."""


class ClarifyFailed(SeamError):
    """The clarifier produced no valid clarification. Carries what the run cost."""

    def __init__(self, message: str, cost_usd: float = 0.0) -> None:
        super().__init__(message)
        self.cost_usd = cost_usd


@dataclass(frozen=True)
class Decision:
    """One open question. `answer` is the human's (an option or free text), or None
    while unanswered, in which case `recommended` applies."""

    key: str
    question: str
    options: tuple[str, ...]
    recommended: str
    why: str
    answer: str | None = None

    @property
    def chosen(self) -> str:
        return self.answer if self.answer is not None else self.recommended


@dataclass(frozen=True)
class Clarification:
    """What a clarifier returned: the open decisions and the settled findings."""

    decisions: tuple[Decision, ...]
    findings: tuple[str, ...] = ()
    stack: tuple[str, ...] = ()  # the human's fixed environment and versions
    cost_usd: float = 0.0
    usage: Usage | None = field(default=None, compare=False)


def _text(value, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ClarifyError(f"{what} must be non-empty text")
    return value.strip()


def decision_from_dict(d: dict, answered: bool = False) -> Decision:
    """Validate one decision. With `answered`, an `answer` field is read too: absent,
    null or blank means unanswered; otherwise any text (an option or the human's own)."""
    if not isinstance(d, dict):
        raise ClarifyError("each decision must be an object")
    key = d.get("key")
    if not isinstance(key, str) or not _KEY.match(key):
        raise ClarifyError(f"decision key {key!r} must be short snake_case")
    question = _text(d.get("question"), f"{key}: question")
    options = d.get("options")
    if not isinstance(options, list) or len(options) < 2:
        raise ClarifyError(f"{key}: options must list at least 2 choices")
    options = tuple(_text(o, f"{key}: an option") for o in options)
    if len(set(options)) != len(options):
        raise ClarifyError(f"{key}: options repeat")
    recommended = _text(d.get("recommended"), f"{key}: recommended")
    if recommended not in options:
        raise ClarifyError(f"{key}: recommended {recommended!r} is not one of its options")
    why = _text(d.get("why"), f"{key}: why")
    answer = None
    if answered:
        raw = d.get("answer")
        if raw is not None and not isinstance(raw, str):
            raise ClarifyError(f"{key}: answer must be text or null")
        answer = raw.strip() if raw and raw.strip() else None
    return Decision(key, question, options, recommended, why, answer)


def clarification_from_dict(data: dict, cost_usd: float = 0.0,
                            usage: Usage | None = None) -> Clarification:
    """Validate a clarifier's output: unique keys, at most `MAX_DECISIONS`."""
    if not isinstance(data, dict):
        raise ClarifyError("a clarification must be an object")
    raw = data.get("decisions")
    if not isinstance(raw, list):
        raise ClarifyError("decisions must be a list (it may be empty)")
    if len(raw) > MAX_DECISIONS:
        raise ClarifyError(f"{len(raw)} decisions; at most {MAX_DECISIONS}: ask only "
                           "what changes what gets built")
    decisions = tuple(decision_from_dict(d) for d in raw)
    keys = [d.key for d in decisions]
    if len(set(keys)) != len(keys):
        raise ClarifyError(f"decision keys repeat: {keys}")
    findings = data.get("findings") or []
    if not isinstance(findings, list):
        raise ClarifyError("findings must be a list")
    return Clarification(decisions, tuple(_text(f, "a finding") for f in findings),
                         cost_usd=cost_usd, usage=usage)


def parse_stack(text: str | None) -> tuple[str, ...]:
    """The target's fixed environment and versions, as items: one per line, or
    separated by `;` or `, `, but never inside brackets, so a range like
    `>=3.11,<3.13` and `desktop (Windows, macOS)` each stay one item."""
    if not text:
        return ()
    items, cur, depth = [], [], 0
    for i, ch in enumerate(text):
        depth += (ch in "([{") - (ch in ")]}")
        depth = max(depth, 0)
        comma_split = ch == "," and i + 1 < len(text) and text[i + 1].isspace()
        if depth == 0 and (ch in "\n;" or comma_split):
            items.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    items.append("".join(cur))
    return tuple(i.strip() for i in items if i.strip())


def with_stack(goal: str, stack: tuple[str, ...]) -> str:
    """`goal` followed by the fixed stack, phrased as settled: the clarifier must not
    ask about it and the planner must build with exactly it."""
    if not stack:
        return goal.strip()
    return (goal.strip() + "\n\nEnvironment and versions (fixed by the human: build "
            "with exactly these; do not ask about or change them):\n"
            + "\n".join(f"- {s}" for s in stack))


def decisions_to_json(clarification: Clarification, goal_text: str,
                      stack: tuple[str, ...] = ()) -> str:
    """The decisions file the human answers: each decision with `answer: null`, and
    the fixed `stack` it was clarified under."""
    return json.dumps({
        "goal_text": goal_text,
        "stack": list(stack),
        "decisions": [{"key": d.key, "question": d.question, "options": list(d.options),
                       "recommended": d.recommended, "why": d.why, "answer": d.answer}
                      for d in clarification.decisions],
        "findings": list(clarification.findings),
    }, indent=2) + "\n"


def load_decisions(path: str | Path) -> tuple[str, Clarification]:
    """Read a (possibly answered) decisions file: its goal text and decisions."""
    try:
        data = json.loads(Path(path).read_text())
    except OSError as e:
        raise ClarifyError(f"cannot read {path}: {e}") from None
    except ValueError as e:
        raise ClarifyError(f"{path} is not valid JSON: {e}") from None
    if not isinstance(data, dict):
        raise ClarifyError(f"{path}: expected an object")
    goal_text = _text(data.get("goal_text"), "goal_text")
    raw = data.get("decisions")
    if not isinstance(raw, list):
        raise ClarifyError(f"{path}: decisions must be a list")
    decisions = tuple(decision_from_dict(d, answered=True) for d in raw)
    keys = [d.key for d in decisions]
    if len(set(keys)) != len(keys):
        raise ClarifyError(f"{path}: decision keys repeat: {keys}")
    findings = data.get("findings") or []
    if not isinstance(findings, list):
        raise ClarifyError(f"{path}: findings must be a list")
    stack = data.get("stack") or []
    if not isinstance(stack, list):
        raise ClarifyError(f"{path}: stack must be a list")
    return goal_text, Clarification(decisions, tuple(_text(f, "a finding") for f in findings),
                                    tuple(_text(s, "a stack item") for s in stack))


def decided_goal(goal_text: str, clarification: Clarification) -> str:
    """The goal the planner gets: the prose goal and the fixed stack, then every
    decision as settled (marking the ones that took the recommended default), then
    the findings."""
    parts = [with_stack(goal_text, clarification.stack)]
    if clarification.decisions:
        lines = []
        for d in clarification.decisions:
            how = "" if d.answer is not None else " (no answer given: the recommended default)"
            lines.append(f"- {d.question} {d.chosen}{how}")
        parts.append("Decisions, settled before planning; build to these:\n" + "\n".join(lines))
    if clarification.findings:
        parts.append("Facts found in the repository:\n"
                     + "\n".join(f"- {f}" for f in clarification.findings))
    return "\n\n".join(parts)


def decisions_record(clarification: Clarification) -> list[dict]:
    """The decisions as the plan file records them: what was asked and what applied."""
    return [{"key": d.key, "question": d.question, "chosen": d.chosen,
             "answered": d.answer is not None} for d in clarification.decisions]


@runtime_checkable
class Clarifier(Protocol):
    """A clarifier runtime. Like a planner, it only reads `repo_snapshot`."""

    id: str

    def clarify(self, goal: str, repo_snapshot: Path) -> Clarification: ...
