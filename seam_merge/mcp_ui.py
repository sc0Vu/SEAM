"""`seam-ui`: a local web page that drives `seam-mcp`, for trying its tools by hand.

    seam-ui --state-dir ~/seam-demo/x-state --repo ~/seam-demo/x [--max-budget-usd 3]

It starts the real `seam-mcp` as a child process and talks MCP to it over stdio, the
same way Claude Code or Claude Desktop would. So the page exercises the server itself
(its tool list, argument checks, refusals and launch limits) instead of a copy of it.
The launch flags are passed straight through to `seam-mcp`; the page cannot widen them.

Safety, since this opens a port where `seam-mcp` itself opens none:
- it binds 127.0.0.1 only;
- every API call must carry the per-launch random token (printed in the URL) in an
  `X-Seam-Token` header, which a cross-site page cannot send without a CORS preflight
  this server never grants;
- the Host header must name the loopback address, which defeats DNS rebinding.

Job logs stream live over a WebSocket (`/api/logs/<job>`): the page cannot set a
header on a WebSocket, so it offers the token as a subprotocol (`["seam", token]`),
and the Origin must be this page's own, since browsers let any site open a WebSocket
to localhost. The server tails `<state-dir>/jobs/<job>.log` (a job name, never a
path) and closes when the job's exit line appears. Read-only; stdlib only.

Stdlib only, as SEAM has no runtime dependencies. The page is `mcp_ui.html`.
"""

from __future__ import annotations

import argparse
import base64
import codecs
import hashlib
import json
import re
import secrets
import select
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path

from seam_merge import __version__
from seam_merge.engine.errors import SeamError
from seam_merge.workers.transcript import LOG_NAME, is_result, render_event

PROTOCOL_VERSION = "2025-06-18"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"  # RFC 6455
WS_PROTOCOL = "seam"
_JOB = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_JOB_EXIT = re.compile(rb"\[seam-mcp\] exit -?\d+\s*$")
POLL_S = 0.3  # how often a streamed log is checked for new output
CHUNK = 32_000
MAX_BODY = 1_000_000  # a plan is the largest thing a call sends
TOKEN_HEADER = "X-Seam-Token"


class McpClientError(SeamError):
    """The `seam-mcp` child failed: exited, or answered outside the protocol."""


class McpClient:
    """A minimal MCP client for one `seam-mcp` child over stdio.

    Calls are serialized with a lock: one pipe carries one request at a time, so
    replies always match their requests.
    """

    def __init__(self, argv: list[str]) -> None:
        self._proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      text=True, bufsize=1)
        self._lock = threading.Lock()
        self._next_id = 0
        init = self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "seam-ui", "version": __version__}})
        self.server_info = init
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _send(self, msg: dict) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write(json.dumps(msg) + "\n")
        self._proc.stdin.flush()

    def request(self, method: str, params: dict | None = None) -> dict:
        """Send one request and return its `result`; a JSON-RPC error raises."""
        with self._lock:
            if self._proc.poll() is not None:
                raise McpClientError(f"seam-mcp exited with code {self._proc.returncode}")
            self._next_id += 1
            mid = self._next_id
            try:
                self._send({"jsonrpc": "2.0", "id": mid, "method": method,
                            "params": params or {}})
                assert self._proc.stdout is not None
                line = self._proc.stdout.readline()
            except (BrokenPipeError, OSError) as e:
                raise McpClientError(f"seam-mcp pipe failed: {e}") from None
            if not line:
                raise McpClientError("seam-mcp closed its output")
            reply = json.loads(line)
            if reply.get("id") != mid:
                raise McpClientError(f"reply id {reply.get('id')!r} does not match {mid}")
            if "error" in reply:
                raise McpClientError(reply["error"].get("message", "error"))
            return reply["result"]

    def close(self) -> None:
        if self._proc.stdin:
            self._proc.stdin.close()
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._proc.kill()


def ws_accept(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()


def ws_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    """One unmasked, final server frame (text by default; 0x8 close)."""
    n = len(payload)
    if n < 126:
        head = bytes([0x80 | opcode, n])
    elif n < 1 << 16:
        head = bytes([0x80 | opcode, 126]) + n.to_bytes(2, "big")
    else:
        head = bytes([0x80 | opcode, 127]) + n.to_bytes(8, "big")
    return head + payload


def page() -> bytes:
    return resources.files("seam_merge").joinpath("mcp_ui.html").read_bytes()


def make_handler(client: McpClient, token: str, port_ref: list[int],
                 jobs_dir: Path | None = None):
    """The HTTP handler: the page at `/`, `/api/*` forwarded to `client`, and
    `/api/logs/<job>` streaming a job's log from `jobs_dir` over a WebSocket."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "seam-ui"

        def log_message(self, fmt, *args):  # quiet: stderr only on errors
            pass

        def _host_ok(self) -> bool:
            port = port_ref[0]
            return self.headers.get("Host") in {f"127.0.0.1:{port}", f"localhost:{port}"}

        def _reply(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._reply(code, json.dumps(obj).encode(), "application/json")

        def _authorized(self) -> bool:
            if not self._host_ok():
                self._json(403, {"error": "bad Host header"})
                return False
            if not secrets.compare_digest(self.headers.get(TOKEN_HEADER, ""), token):
                self._json(403, {"error": "missing or wrong token"})
                return False
            return True

        def _origin_ok(self) -> bool:
            """A browser always sends Origin on a WebSocket: it must be this page."""
            origin = self.headers.get("Origin")
            port = port_ref[0]
            return origin is None or origin in {f"http://127.0.0.1:{port}",
                                                f"http://localhost:{port}"}

        def _stream_log(self, name: str, worker: bool = False) -> None:
            if not self._host_ok() or not self._origin_ok():
                return self._json(403, {"error": "bad Host or Origin"})
            offered = [p.strip() for p in self.headers.get("Sec-WebSocket-Protocol", "").split(",")]
            if WS_PROTOCOL not in offered or not any(
                    secrets.compare_digest(p, token) for p in offered):
                return self._json(403, {"error": "missing or wrong token"})
            key = self.headers.get("Sec-WebSocket-Key")
            if self.headers.get("Upgrade", "").lower() != "websocket" or not key:
                return self._json(400, {"error": "expected a WebSocket upgrade"})
            if worker:  # a worker transcript in <state-dir>/logs, sent rendered
                logs = jobs_dir.parent / "logs" if jobs_dir is not None else None
                if logs is None or not LOG_NAME.match(name):
                    return self._json(404, {"error": "no such log"})
                log = logs / name
            else:
                if jobs_dir is None or not _JOB.match(name):
                    return self._json(404, {"error": "no such job"})
                log = jobs_dir / f"{name}.log"
            if not log.is_file():
                return self._json(404, {"error": "no such log"})
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", ws_accept(key))
            self.send_header("Sec-WebSocket-Protocol", WS_PROTOCOL)
            self.end_headers()
            self.close_connection = True
            try:
                self._tail(log, worker)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass  # the page went away

        def _tail(self, log: Path, worker: bool = False) -> None:
            """Send the log as it grows; close (1000) once it ends (a job's exit
            line, or a worker run's `result` event), or when the page closes its
            side. A worker transcript is sent rendered, a whole line at a time."""
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            offset, sock, partial = 0, self.connection, ""
            while True:
                with log.open("rb") as f:
                    f.seek(offset)
                    data = f.read()
                if data:
                    offset += len(data)
                    text, ended = decoder.decode(data), False
                    if worker:
                        partial += text
                        *lines, partial = partial.split("\n")
                        shown = []
                        for line in lines:
                            try:
                                out = render_event(json.loads(line))
                            except ValueError:
                                out = line.strip() or None  # output around the run
                            if out:
                                shown.append(out + "\n")
                            ended = ended or is_result(line)
                        text = "".join(shown)
                    for i in range(0, len(text), CHUNK):
                        self.wfile.write(ws_frame(text[i:i + CHUNK].encode()))
                    self.wfile.flush()
                    if not worker:
                        with log.open("rb") as f:
                            f.seek(max(0, offset - 200))
                            ended = bool(_JOB_EXIT.search(f.read()))
                    if ended:
                        self.wfile.write(ws_frame((1000).to_bytes(2, "big"), 0x8))
                        self.wfile.flush()
                        return
                readable, _, _ = select.select([sock], [], [], POLL_S)
                if readable and self._client_closed():
                    return

        def _client_closed(self) -> bool:
            """Read one client frame; True if it is a close (or the socket ended).
            Pings and text from the page are read and ignored."""
            head = self.rfile.read(2)
            if len(head) < 2:
                return True
            opcode, n = head[0] & 0x0F, head[1] & 0x7F
            if n == 126:
                n = int.from_bytes(self.rfile.read(2), "big")
            elif n == 127:
                n = int.from_bytes(self.rfile.read(8), "big")
            self.rfile.read((4 if head[1] & 0x80 else 0) + n)
            if opcode == 0x8:
                self.wfile.write(ws_frame(b"\x03\xe8", 0x8))
                self.wfile.flush()
                return True
            return False

        def do_GET(self):  # noqa: N802 (http.server's naming)
            path = self.path.split("?", 1)[0]
            if path.startswith("/api/logs/"):
                return self._stream_log(path[len("/api/logs/"):])
            if path.startswith("/api/worker-logs/"):
                return self._stream_log(path[len("/api/worker-logs/"):], worker=True)
            if path == "/":
                if not self._host_ok():
                    return self._json(403, {"error": "bad Host header"})
                return self._reply(200, page(), "text/html; charset=utf-8")
            if path == "/api/tools":
                if not self._authorized():
                    return
                try:
                    tools = client.request("tools/list")["tools"]
                except McpClientError as e:
                    return self._json(502, {"error": str(e)})
                return self._json(200, {"tools": tools, "server": client.server_info})
            self._json(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            if self.path != "/api/call":
                return self._json(404, {"error": "not found"})
            if not self._authorized():
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY:
                return self._json(400, {"error": "body required, at most 1 MB"})
            try:
                body = json.loads(self.rfile.read(length))
                name, args = body["name"], body.get("arguments") or {}
                if not isinstance(name, str) or not isinstance(args, dict):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                return self._json(400, {"error": "expected {name, arguments}"})
            try:
                result = client.request("tools/call", {"name": name, "arguments": args})
            except McpClientError as e:
                return self._json(502, {"error": str(e)})
            text = "\n".join(c.get("text", "") for c in result.get("content", []))
            self._json(200, {"text": text, "isError": bool(result.get("isError"))})

    return Handler


def serve(mcp_argv: list[str], port: int = 0, open_browser: bool = True,
          jobs_dir: Path | None = None) -> None:
    """Start `seam-mcp` and the page; run until interrupted."""
    client = McpClient(mcp_argv)
    token = secrets.token_urlsafe(24)
    port_ref = [port]
    httpd = ThreadingHTTPServer(("127.0.0.1", port),
                                make_handler(client, token, port_ref, jobs_dir))
    httpd.daemon_threads = True  # a streaming log never keeps the server from exiting
    port_ref[0] = httpd.server_address[1]
    url = f"http://127.0.0.1:{port_ref[0]}/#token={token}"
    print(f"seam-ui: {url}\n(Ctrl-C to stop; the token is in the URL fragment, so it is "
          "never sent in a request line or logged)", file=sys.stderr)
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        client.close()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="seam-ui", description=__doc__.splitlines()[0])
    p.add_argument("--state-dir", required=True, type=lambda s: str(Path(s).expanduser()))
    p.add_argument("--repo", action="append", default=[],
                   type=lambda s: str(Path(s).expanduser()),
                   help="a repo clone the page may plan or run on (repeatable)")
    p.add_argument("--max-budget-usd", type=float, default=5.0,
                   help="the most one run or plan may spend (enforced by seam-mcp)")
    p.add_argument("--runtime", help="container engine for plan/run jobs (passed to seam-mcp)")
    p.add_argument("--unsafe-host", action="store_true",
                   help="UNSAFE: plan/run jobs run on this machine, no container "
                        "(passed to seam-mcp)")
    p.add_argument("--allow-loop-auto", action="store_true",
                   help="let the page start `seam loop --auto` (passed to seam-mcp)")
    p.add_argument("--worker-network", action="store_true",
                   help="UNSAFE: run/loop workers can reach the internet (passed to "
                        "seam-mcp; doc §16)")
    p.add_argument("--port", type=int, default=0, help="default: any free port")
    p.add_argument("--no-browser", action="store_true", help="only print the URL")
    a = p.parse_args(argv)
    mcp_argv = [sys.executable, "-I", "-m", "seam_merge.mcp_server",
                "--state-dir", a.state_dir, "--max-budget-usd", str(a.max_budget_usd)]
    for repo in a.repo:
        mcp_argv += ["--repo", repo]
    if a.runtime:
        mcp_argv += ["--runtime", a.runtime]
    if a.unsafe_host:
        mcp_argv.append("--unsafe-host")
    if a.allow_loop_auto:
        mcp_argv.append("--allow-loop-auto")
    if a.worker_network:
        mcp_argv.append("--worker-network")
    serve(mcp_argv, a.port, not a.no_browser, Path(a.state_dir).resolve() / "jobs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
