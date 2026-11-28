"""Readable worker transcripts from Claude Code's `--output-format stream-json`.

A worker run with a log directory writes every event as it happens (one JSON object
per line): what the agent read, ran and edited, what came back, what it said, and
the final result with its cost. `render_event` turns one event into a line or two
for a human; the CLI, MCP and seam-ui all use it, so a transcript reads the same
everywhere.

Everything here is agent-written or tool output: untrusted text. It is rendered as
plain text and never interpreted. Lines and results are cut short (a test run can
print thousands of lines); the full event stays in the log file.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

MAX_RESULT_LINES = 8
MAX_CHARS = 600


def _cut(text: str, lines: int = MAX_RESULT_LINES, chars: int = MAX_CHARS) -> str:
    rows = str(text).splitlines() or [""]
    out = "\n".join(rows[:lines])
    if len(out) > chars:
        out = out[:chars] + " ..."
    elif len(rows) > lines:
        out += f"\n... ({len(rows) - lines} more lines)"
    return out


# A task's worktree (host mode) or the container's mount point: noise in every path.
_WORKTREE = re.compile(r"(?:[^\s'\"]*/worktrees/task-\d+|(?<![\w.])/work)/")


def _short(text: str) -> str:
    return _WORKTREE.sub("", text)


def _indent(text: str, prefix: str) -> str:
    return "\n".join(prefix + row for row in text.splitlines())


def _tool_call(name: str, args: dict) -> str:
    """The one thing a reader needs to know about a tool call."""
    if not isinstance(args, dict):
        return f"-> {name}"
    if name == "Bash":
        return f"-> Bash: {_cut(args.get('command', ''), 3, 300)}"
    if name in ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit"):
        return f"-> {name} {args.get('file_path', '')}"
    if name in ("Glob", "Grep"):
        where = f" in {args['path']}" if args.get("path") else ""
        return f"-> {name} {args.get('pattern', '')!r}{where}"
    return f"-> {name} {_cut(json.dumps(args), 1, 160)}"


def render_event(event: dict) -> str | None:
    """One stream-json event as readable text, or None for events with nothing to
    show (hooks, rate-limit notices). Paths are shown relative to the worktree."""
    shown = _render_event(event)
    return _short(shown) if shown else None


def _render_event(event: dict) -> str | None:
    if not isinstance(event, dict):
        return None
    kind = event.get("type")
    if kind == "system" and event.get("subtype") == "init":
        return f"== session: model {event.get('model', '?')}, tools " \
               f"{', '.join(event.get('tools') or []) or '?'}"
    if kind in ("assistant", "user"):
        content = (event.get("message") or {}).get("content") or []
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        out = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and part.get("text", "").strip():
                out.append(_indent(_cut(part["text"], 12, 1200), "   "))
            elif part.get("type") == "tool_use":
                out.append(_tool_call(part.get("name", "?"), part.get("input") or {}))
            elif part.get("type") == "tool_result":
                body = part.get("content")
                if isinstance(body, list):
                    body = "\n".join(b.get("text", "") for b in body if isinstance(b, dict))
                mark = "<- ERROR " if part.get("is_error") else "<- "
                out.append(_indent(_cut(body or "(empty)"), "   ").replace("   ", mark, 1))
        return "\n".join(out) or None
    if kind == "result":
        cost = event.get("total_cost_usd")
        cost = f"${cost:.3f}" if isinstance(cost, int | float) else "cost ?"
        head = (f"== {event.get('subtype', 'result')}: {event.get('num_turns', '?')} turns, "
                f"{cost}" + (" (error)" if event.get("is_error") else ""))
        # The result repeats the agent's last message, already shown; an error's
        # text is the error, so that one is shown.
        text = str(event.get("result") or "").strip() if event.get("is_error") else ""
        return head + ("\n" + _indent(_cut(text, 12, 1200), "   ") if text else "")
    return None


def render(text: str) -> str:
    """A whole transcript (stream-json lines; anything else is kept as-is)."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            shown = render_event(json.loads(line))
        except ValueError:
            shown = line  # not an event: docker or shell output around the run
        if shown:
            out.append(shown)
    return "\n".join(out)


LOG_NAME = re.compile(r"^task-(\d+)-[0-9-]+-[A-Za-z0-9_.-]+\.jsonl$")


def task_logs(log_dir: Path, task_id: int) -> list[Path]:
    """A task's worker transcripts, oldest first (the name starts with the time)."""
    if not Path(log_dir).is_dir():
        return []
    return sorted(p for p in Path(log_dir).glob(f"task-{task_id}-*.jsonl")
                  if LOG_NAME.match(p.name))


def is_result(line: str) -> bool:
    """Whether a transcript line is the run's final `result` event."""
    try:
        return json.loads(line).get("type") == "result"
    except (ValueError, AttributeError):
        return False
