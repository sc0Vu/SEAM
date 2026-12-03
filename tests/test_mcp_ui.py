"""`seam-ui` (seam_merge/mcp_ui.py): the page drives a REAL `seam-mcp` child over stdio,
and its HTTP side refuses calls without the launch token or from a foreign Host.
No model calls: only read-only and refused tools are exercised."""

import http.client
import json
import sys
import threading
from http.server import ThreadingHTTPServer

import pytest

from seam_merge import mcp_ui as U
from tests.test_cli import _escalated_store

TOKEN = "test-token"


@pytest.fixture
def ui(tmp_path):
    """A running page on a free loopback port, backed by a real seam-mcp child."""
    state = tmp_path / "state"
    _escalated_store(str(state))
    repo = tmp_path / "repo"
    repo.mkdir()
    client = U.McpClient([sys.executable, "-I", "-m", "seam_merge.mcp_server",
                          "--state-dir", str(state), "--repo", str(repo),
                          "--max-budget-usd", "2"])
    port_ref = [0]
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), U.make_handler(client, TOKEN, port_ref))
    port_ref[0] = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield port_ref[0], repo
    httpd.shutdown()
    httpd.server_close()
    client.close()


def request(port, method, path, body=None, token=TOKEN, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    headers = {"Host": host or f"127.0.0.1:{port}"}
    if token is not None:
        headers["X-Seam-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=data, headers=headers)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    return r.status, raw


def call(port, _tool, **args):
    status, raw = request(port, "POST", "/api/call", {"name": _tool, "arguments": args})
    assert status == 200, raw
    return json.loads(raw)


def test_page_is_served(ui):
    port, _ = ui
    status, raw = request(port, "GET", "/", token=None)
    assert status == 200 and b"SEAM Console" in raw


def test_tools_come_from_the_real_server(ui):
    port, _ = ui
    status, raw = request(port, "GET", "/api/tools")
    body = json.loads(raw)
    assert status == 200
    names = {t["name"] for t in body["tools"]}
    assert {"status", "inspect", "draft_plan", "run", "resolve", "cancel"} <= names
    assert body["server"]["serverInfo"]["name"] == "seam"


def test_every_tool_has_a_plain_label_and_no_label_names_a_missing_tool(ui):
    """The "Start here" page and the nav speak plain words (LABELS); a tool added to
    the server without one would show only its code name to a newcomer."""
    import re
    port, _ = ui
    page = request(port, "GET", "/", token=None)[1].decode()
    block = re.search(r"const LABELS = \{(.*?)\};", page, re.S).group(1)
    labelled = set(re.findall(r"(\w+): \"", block))
    names = {t["name"] for t in json.loads(request(port, "GET", "/api/tools")[1])["tools"]}
    assert labelled <= names, labelled - names
    assert names - labelled == set(), names - labelled
    assert "Start here" in page


def test_a_link_opens_only_read_only_views_and_never_carries_an_action(ui):
    """Views have URLs (#token=…&view=inspect&task=32). Opening one may run a read,
    never a tool that spends or rules, and `action` (loop continue/approve) is not a
    link key, so a link cannot start a job."""
    import re
    port, _ = ui
    page = request(port, "GET", "/", token=None)[1].decode()
    keys = set(re.findall(r'"(\w+)"', re.search(r"const LINK_KEYS = \[(.*?)\]", page).group(1)))
    assert keys == {"task", "name", "job", "plan"}
    auto = set(re.findall(r'"(\w+)"', re.search(r"const READ_ONLY = new Set\(\[(.*?)\]\)",
                                                page, re.S).group(1)))
    spends = set(re.findall(r'"(\w+)"', re.search(r"const SPENDS = new Set\(\[(.*?)\]\)",
                                                  page).group(1)))
    rulings = set(re.findall(r'"(\w+)"', re.search(r"const RULINGS = new Set\(\[(.*?)\]\)",
                                                   page).group(1)))
    assert not auto & (spends | rulings | {"save_plan", "answer_decisions", "loop_start"})


def test_every_task_in_status_gets_an_inspect_button_newest_first(ui):
    """The racing state dir (2026-12-04): task 41 had no button, because the links
    stopped at the 40th id. Runs the page's own taskLinks in node."""
    import re
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("node not installed")
    port, _ = ui
    page = request(port, "GET", "/", token=None)[1].decode()
    fn = re.search(r"function taskLinks\(text, extra\) \{.*?\n\}\n", page, re.S).group(0)
    status = "\n".join(f"task  {i:2}  merged  att=0  t{i}" for i in range(1, 46))
    js = (fn + "const el = (tag, props, kids = []) => ({ ...props, kids });\n"
          "const out = []; taskLinks(" + json.dumps(status) + ", { append: (r) => out.push(r) });\n"
          "console.log(JSON.stringify(out[0].kids.slice(1).map((b) => b.textContent)));")
    shown = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True,
                                      check=True).stdout)
    assert shown == [f"#{i}" for i in range(45, 0, -1)]


def test_status_reaches_the_state_dir(ui):
    port, _ = ui
    res = call(port, "status")
    assert not res["isError"]
    assert "ESCALATED task 1" in res["text"]


def test_server_limits_still_apply_through_the_page(ui):
    port, repo = ui
    res = call(port, "run", repo=str(repo), budget_usd=50)  # over the launch cap of $2
    assert res["isError"] and "exceeds this server's cap" in res["text"]
    res = call(port, "draft_plan", repo="/etc", goal="x", name="p", budget_usd=1)
    assert res["isError"] and "not allowed" in res["text"]


def test_tool_errors_are_reported_not_raised(ui):
    port, _ = ui
    res = call(port, "inspect", task=0)
    assert res["isError"] and "positive integer" in res["text"]


@pytest.mark.parametrize("token", [None, "", "wrong"])
def test_api_refuses_a_missing_or_wrong_token(ui, token):
    port, _ = ui
    assert request(port, "GET", "/api/tools", token=token)[0] == 403
    assert request(port, "POST", "/api/call", {"name": "status"}, token=token)[0] == 403


def test_foreign_host_is_refused(ui):
    """DNS rebinding: a page on evil.example resolving to 127.0.0.1 sends its own Host."""
    port, _ = ui
    assert request(port, "GET", "/", host=f"evil.example:{port}")[0] == 403
    assert request(port, "GET", "/api/tools", host=f"evil.example:{port}")[0] == 403


def test_malformed_call_is_rejected(ui):
    port, _ = ui
    assert request(port, "POST", "/api/call", {"arguments": {}})[0] == 400
    assert request(port, "POST", "/api/nope", {"name": "status"})[0] == 404


def test_dead_child_is_reported(tmp_path):
    client = U.McpClient([sys.executable, "-I", "-m", "seam_merge.mcp_server",
                          "--state-dir", str(tmp_path / "s")])
    client._proc.kill()
    client._proc.wait()
    with pytest.raises(U.McpClientError):
        client.request("tools/list")


# -- live job logs over a WebSocket ---------------------------------------------------

import base64  # noqa: E402
import os  # noqa: E402
import socket  # noqa: E402
import time  # noqa: E402


@pytest.fixture
def logs_ui(tmp_path):
    """A page whose `/api/logs/<job>` tails tmp_path/jobs (no seam-mcp needed)."""
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    port_ref = [0]
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), U.make_handler(None, TOKEN, port_ref, jobs))
    httpd.daemon_threads = True
    port_ref[0] = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield port_ref[0], jobs
    httpd.shutdown()
    httpd.server_close()


def ws_open(port, job, protocols=("seam", TOKEN), origin="self", host=None):
    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    key = base64.b64encode(os.urandom(16)).decode()
    lines = [f"GET /api/logs/{job} HTTP/1.1", f"Host: {host or f'127.0.0.1:{port}'}",
             "Upgrade: websocket", "Connection: Upgrade", f"Sec-WebSocket-Key: {key}",
             "Sec-WebSocket-Version: 13"]
    if protocols:
        lines.append("Sec-WebSocket-Protocol: " + ", ".join(protocols))
    if origin:
        lines.append(f"Origin: {f'http://127.0.0.1:{port}' if origin == 'self' else origin}")
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
    head = b""
    while b"\r\n\r\n" not in head:
        head += sock.recv(1)
    status = int(head.split()[1])
    if status == 101:
        assert f"Sec-WebSocket-Accept: {U.ws_accept(key)}".encode() in head
        assert b"Sec-WebSocket-Protocol: seam" in head
    return sock, status


def ws_read(sock):
    """(opcode, payload) of one server frame."""
    head = sock.recv(2, socket.MSG_WAITALL)
    n = head[1] & 0x7F
    if n == 126:
        n = int.from_bytes(sock.recv(2, socket.MSG_WAITALL), "big")
    elif n == 127:
        n = int.from_bytes(sock.recv(8, socket.MSG_WAITALL), "big")
    return head[0] & 0x0F, sock.recv(n, socket.MSG_WAITALL) if n else b""


def test_a_job_log_streams_live_and_closes_when_the_job_ends(logs_ui):
    port, jobs = logs_ui
    log = jobs / "run-1.log"
    log.write_text("[seam-mcp] job: run c1\nchecking the suite...\n")
    sock, status = ws_open(port, "run-1")
    assert status == 101
    got = ""
    while "checking the suite" not in got:
        got += ws_read(sock)[1].decode()
    with log.open("a") as f:  # the job writes more while the page watches
        f.write("task 1 merged ✓\n")
    got = ""
    while "merged ✓\n" not in got:  # the whole line: a read may split the write
        got += ws_read(sock)[1].decode()  # utf-8 survives being split across reads
    with log.open("a") as f:
        f.write("\n[seam-mcp] exit 0\n")
    frames = [ws_read(sock)]
    while frames[-1][0] != 0x8:
        frames.append(ws_read(sock))
    assert "exit 0" in "".join(p.decode() for op, p in frames if op == 0x1)
    assert frames[-1] == (0x8, (1000).to_bytes(2, "big"))
    sock.close()


@pytest.mark.parametrize("kw, job, status", [
    ({"protocols": None}, "run-1", 403),
    ({"protocols": ("seam", "wrong")}, "run-1", 403),
    ({"protocols": (TOKEN,)}, "run-1", 403),  # the token alone, without "seam"
    ({"origin": "https://evil.example"}, "run-1", 403),  # cross-site WebSocket hijacking
    ({"host": "evil.example"}, "run-1", 403),  # DNS rebinding
    ({}, "..%2Fseam.sqlite", 404),
    ({}, "nope", 404),
])
def test_log_stream_refusals(logs_ui, kw, job, status):
    port, jobs = logs_ui
    (jobs / "run-1.log").write_text("x\n")
    sock, got = ws_open(port, job, **kw)
    sock.close()
    assert got == status


def test_the_page_closing_ends_the_stream(logs_ui):
    port, jobs = logs_ui
    (jobs / "run-2.log").write_text("running\n")
    sock, _ = ws_open(port, "run-2")
    ws_read(sock)
    mask = os.urandom(4)
    payload = bytes(b ^ mask[i % 4] for i, b in enumerate((1000).to_bytes(2, "big")))
    sock.sendall(bytes([0x88, 0x80 | 2]) + mask + payload)  # a masked client close
    deadline = time.time() + 5
    while time.time() < deadline:
        op, _ = ws_read(sock)
        if op == 0x8:
            break
    assert op == 0x8
    sock.close()
