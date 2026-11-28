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
