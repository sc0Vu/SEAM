"""Worker transcripts (seam_merge/workers/transcript.py): Claude Code's stream-json
events rendered for a human, written live by the sandbox, read by `seam logs`, and
streamed to seam-ui. Synthetic events in the shape of a real run (2026-11-29)."""

import json

from seam_merge import cli
from seam_merge.sandbox.base import RunResult
from seam_merge.sandbox.host import HostSandbox
from seam_merge.workers.claude_code import ClaudeCodeWorker
from seam_merge.workers.transcript import is_result, render, render_event, task_logs

EVENTS = [
    {"type": "system", "subtype": "hook_started", "hook_name": "x"},
    {"type": "system", "subtype": "init", "model": "claude-sonnet-5-5", "tools": ["Read", "Bash"]},
    {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "I'll read the module first."},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "wordcount.py"}}]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "content": "def count_words(t):\n    return len(t.split())"}]}},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": "python -m pytest -q"}}]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "is_error": True,
         "content": [{"type": "text", "text": "\n".join(f"line {i}" for i in range(20))}]}]}},
    {"type": "rate_limit_event", "rate_limit_info": {}},
    {"type": "result", "subtype": "success", "num_turns": 4, "total_cost_usd": 0.0421,
     "is_error": False, "result": "Done: None now counts as 0."},
]
JSONL = "\n".join(json.dumps(e) for e in EVENTS) + "\n"


def test_events_render_as_a_readable_transcript():
    text = render(JSONL)
    assert "== session: model claude-sonnet-5-5, tools Read, Bash" in text
    assert "   I'll read the module first." in text
    assert "-> Read wordcount.py" in text and "<- def count_words(t):" in text
    assert "-> Bash: python -m pytest -q" in text
    assert "<- ERROR line 0" in text and "... (12 more lines)" in text  # long output cut
    assert "== success: 4 turns, $0.042" in text
    assert "Done: None now counts as 0." not in text  # repeats the last message
    failed = render_event({"type": "result", "subtype": "error_max_turns", "is_error": True,
                           "num_turns": 9, "result": "budget exceeded"})
    assert "(error)" in failed and "budget exceeded" in failed
    assert "hook" not in text and "rate_limit" not in text  # nothing to show
    assert render("docker: pulling...\n") == "docker: pulling..."  # non-events kept
    assert render_event("nope") is None and is_result(json.dumps(EVENTS[-1]))


def test_paths_are_shown_relative_to_the_worktree():
    host = render_event({"type": "assistant", "message": {"content": [{"type": "tool_use",
        "name": "Write", "input": {"file_path": "/tmp/s/worktrees/task-2/pkg/w.py"}}]}})
    docker = render_event({"type": "assistant", "message": {"content": [{"type": "tool_use",
        "name": "Bash", "input": {"command": "cat /work/pkg/w.py /usr/work/x"}}]}})
    assert host == "-> Write pkg/w.py" and docker == "-> Bash: cat pkg/w.py /usr/work/x"


def test_host_sandbox_writes_output_live_to_the_log(tmp_path):
    log = tmp_path / "logs" / "x.jsonl"
    res = HostSandbox(tmp_path / "home").run("echo one; echo two >&2", tmp_path, 30, log=log)
    assert res.ok and log.read_text() == res.output and "one" in res.output and "two" in res.output


class LoggingSandbox:
    def __init__(self):
        self.calls = []

    def run(self, cmd, workdir, timeout, log=None):
        self.calls.append((cmd, log))
        if log:
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(JSONL)
        return RunResult(0, JSONL)


def test_a_worker_with_a_log_dir_streams_its_transcript(tmp_path):
    from seam_merge.coordinator.lead import Budget, Lead, plan_from_dict
    from seam_merge.store import TaskStore
    store = TaskStore(tmp_path / "s.sqlite")
    task = Lead(store, "g", Budget(0)).submit_plan(plan_from_dict({"goal": "g", "tasks": [
        {"key": "count", "type": "backend", "description": "d", "file_scope": ["w.py"]}]}))["count"]
    box = LoggingSandbox()
    worker = ClaudeCodeWorker("backend-1", "backend", box, log_dir=tmp_path / "logs")
    assert "--output-format stream-json --verbose" in worker.command(task)
    try:
        worker.run(task, tmp_path)
    except Exception:  # the fake makes no change; only the log matters here
        pass
    (log,) = task_logs(tmp_path / "logs", task.id)
    assert box.calls[0][1] == log and log.name.endswith("-backend-1.jsonl")
    plain = ClaudeCodeWorker("backend-1", "backend", box)
    assert "--output-format json" in plain.command(task)  # no log dir: as before


def test_seam_logs_shows_the_latest_run_or_all(tmp_path, capsys):
    logs = tmp_path / "s" / "logs"
    logs.mkdir(parents=True)
    (logs / "task-3-20261129-010000-backend-1.jsonl").write_text(JSONL)
    (logs / "task-3-20261129-020000-backend-1.jsonl").write_text(
        json.dumps({"type": "result", "subtype": "success", "num_turns": 1,
                    "total_cost_usd": 0.01, "result": "second"}) + "\n")
    (logs / "task-30-20261129-010000-backend-1.jsonl").write_text("x\n")  # another task
    assert cli.main(["logs", "--task", "3", "--state-dir", str(tmp_path / "s")]) == 0
    out = capsys.readouterr().out
    assert "020000" in out and "== success: 1 turns, $0.010" in out and "010000" not in out
    assert cli.main(["logs", "--task", "3", "--all", "--state-dir", str(tmp_path / "s")]) == 0
    out = capsys.readouterr().out
    assert out.index("010000") < out.index("020000") and "-> Read wordcount.py" in out
    assert cli.main(["logs", "--task", "9", "--state-dir", str(tmp_path / "s")]) == 0
    assert "no worker logs" in capsys.readouterr().out


def test_the_ui_streams_a_worker_log_rendered(tmp_path):
    """Over the same WebSocket as job logs: rendered lines, closed at `result`."""
    import threading
    from http.server import ThreadingHTTPServer

    from seam_merge import mcp_ui as U
    from tests.test_mcp_ui import TOKEN, ws_open, ws_read
    (tmp_path / "jobs").mkdir()
    (tmp_path / "logs").mkdir()
    name = "task-3-20261129-010000-backend-1.jsonl"
    half = "\n".join(json.dumps(e) for e in EVENTS[:3]) + "\n"
    (tmp_path / "logs" / name).write_text(half)
    port_ref = [0]
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), U.make_handler(None, TOKEN, port_ref,
                                                                 tmp_path / "jobs"))
    httpd.daemon_threads = True
    port_ref[0] = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        import base64
        import os
        import socket
        s = socket.create_connection(("127.0.0.1", port_ref[0]), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((f"GET /api/worker-logs/{name} HTTP/1.1\r\nHost: 127.0.0.1:{port_ref[0]}\r\n"
                   f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                   f"Sec-WebSocket-Protocol: seam, {TOKEN}\r\n"
                   f"Origin: http://127.0.0.1:{port_ref[0]}\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            head += s.recv(1)
        assert b" 101 " in head
        got = ""
        while "-> Read wordcount.py" not in got:
            got += ws_read(s)[1].decode()
        assert "session: model" in got and '"type"' not in got  # rendered, not raw JSON
        with (tmp_path / "logs" / name).open("a") as f:
            f.write("\n".join(json.dumps(e) for e in EVENTS[3:]) + "\n")
        frames = [ws_read(s)]
        while frames[-1][0] != 0x8:
            frames.append(ws_read(s))
        assert "== success: 4 turns" in "".join(p.decode() for op, p in frames if op == 1)
        s.close()
        _, bad = ws_open(port_ref[0], "../seam.sqlite")
        assert bad == 404
    finally:
        httpd.shutdown()
        httpd.server_close()
