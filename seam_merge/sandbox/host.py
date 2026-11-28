"""UNSAFE host mode: run agents and tests directly on the host, with no container.

Opt-in only (`--unsafe-host`), for machines with no container engine. It gives up
invariant 10: agent-written code, the agents themselves (Claude Code with
`--dangerously-skip-permissions`), and every test run execute as the invoking user,
with that user's files and open network egress. A prompt-injected worker can do
anything that user can.

What it still keeps:
- Workers get an allowlisted environment (no credential env var, no PYTHON* or
  proxy settings from the host) and a HOME of their own under the state dir, so the
  user's Claude Code settings, hooks and MCP servers do not load into workers.
- The real credential is held only by the credential proxy, here a host process on
  127.0.0.1 (`HostCredentialProxy`); workers get a placeholder, and the token cap is
  still metered there. This keeps the credential out of the worker's environment and
  argv; it does NOT protect it, since a process running as the same user can read
  the proxy's memory/environment (invariant 13 is weakened, not kept).
- Worktree isolation, file-scope disjointness, the review gate, the serialized merge
  and the full-suite gate are unchanged: they never depended on the sandbox.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from seam_merge.sandbox.base import RunResult
from seam_merge.sandbox.docker import PROXY_SCRIPT, ProxyError
from seam_merge.sandbox.proxy import CREDENTIAL_KINDS, HEALTH_PATH

WARNING = (
    "WARNING: --unsafe-host: agents and their tests run on THIS machine as you, with "
    "no container (invariant 10 off). A prompt-injected worker can read and change "
    "your files and reach the network. Use a throwaway machine or account.")

# Host env vars a command may see; everything else (credentials, PYTHONPATH, proxy
# settings, cloud tokens) is dropped.
ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR", "USER", "LOGNAME",
             "SHELL", "TZ")


class HostSandbox:
    """`Sandbox` that runs `sh -c cmd` on the host (UNSAFE: see the module doc).

    Each call gets an allowlisted environment plus `env_values`, with HOME set to
    `home`; on timeout the command's whole process group is killed.
    """

    def __init__(self, home: Path, env_values: dict[str, str] | None = None) -> None:
        self.home = Path(home)
        self.env_values = dict(env_values or {})

    def env(self) -> dict[str, str]:
        env = {k: os.environ[k] for k in ENV_ALLOW if k in os.environ}
        env["HOME"] = str(self.home)
        shim = self._python_shim(env.get("PATH", os.defpath))
        if shim:
            env["PATH"] = f"{shim}{os.pathsep}{env.get('PATH', os.defpath)}"
        env.update(self.env_values)
        return env

    def _python_shim(self, path: str) -> Path | None:
        """A directory with `python` -> `python3`, when the host has only `python3`.
        Plans, suites and the claim and acceptance checks say `python -m pytest`, as
        the sandbox image does; many hosts (macOS) have no `python`. Which interpreter
        it is, and whether it has pytest and the project's dependencies, stays the
        user's choice: an activated venv's `python` is found first and needs no shim."""
        if shutil.which("python", path=path):
            return None
        python3 = shutil.which("python3", path=path)
        if not python3:
            return None
        shim = self.home / ".seam-bin"
        shim.mkdir(parents=True, exist_ok=True)
        link = shim / "python"
        if not link.exists() or os.path.realpath(link) != os.path.realpath(python3):
            link.unlink(missing_ok=True)
            link.symlink_to(python3)
        return shim

    def run(self, cmd: str, workdir: Path, timeout: float,
            log: Path | None = None) -> RunResult:
        """Run `cmd`; with `log`, its output goes to that file as it is produced."""
        self.home.mkdir(parents=True, exist_ok=True)
        sink = None
        if log is not None:
            Path(log).parent.mkdir(parents=True, exist_ok=True)
            sink = Path(log).open("w")
        try:
            proc = subprocess.Popen(["sh", "-c", cmd], cwd=Path(workdir), env=self.env(),
                                    stdin=subprocess.DEVNULL,
                                    stdout=sink if sink else subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True,
                                    start_new_session=True)
        except OSError as e:
            if sink:
                sink.close()
            return RunResult(exit_code=127, output=f"cannot start sh: {e}")
        timed_out = False
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            out, _ = proc.communicate()
            timed_out = True
        if sink:
            sink.close()
            out = Path(log).read_text(errors="replace")
        return RunResult(exit_code=-1 if timed_out else proc.returncode, output=out or "",
                         timed_out=timed_out)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class HostCredentialProxy:
    """The credential proxy (doc §10) as a host process on 127.0.0.1, for host mode.

    Same proxy code, allowlist and token cap as `CredentialProxyContainer`; it
    inherits the real credential by env-var name from SEAM's own environment, and
    serves only 127.0.0.1. Use as a context manager so it stops even on Ctrl-C.
    """

    network = None  # no container network in host mode

    def __init__(self, credential_env: str, token_cap: int | None = None,
                 script: Path = PROXY_SCRIPT, python: str = sys.executable,
                 startup_timeout: float = 10.0) -> None:
        if credential_env not in CREDENTIAL_KINDS:
            raise ProxyError(f"unknown credential {credential_env!r}")
        self.kind = CREDENTIAL_KINDS[credential_env]
        self.token_cap = token_cap
        self.script = Path(script)
        self.python = python
        self.startup_timeout = startup_timeout
        self.port = 0
        self.log = ""
        self._proc: subprocess.Popen | None = None
        self._log_file = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def health_url(self) -> str:
        return self.base_url + HEALTH_PATH

    def worker_env(self) -> dict[str, str]:
        """The proxy URL and a placeholder credential of the real one's kind."""
        return {
            "ANTHROPIC_BASE_URL": self.base_url,
            self.kind.env_name: self.kind.placeholder,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }

    def argv(self) -> list[str]:
        argv = [self.python, "-I", str(self.script), "--credential-env", self.kind.env_name,
                "--port", str(self.port), "--listen", "127.0.0.1",
                "--allow", "127.0.0.1/32"]
        if self.token_cap is not None:
            argv += ["--token-cap", str(self.token_cap)]
        return argv

    def start(self) -> None:
        self.port = free_port()
        self._log_file = tempfile.TemporaryFile(mode="w+")
        self._proc = subprocess.Popen(self.argv(), stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=self._log_file,
                                      start_new_session=True)
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                self.stop()
                raise ProxyError(f"credential proxy exited: {self.log.strip()[-300:]}")
            try:
                urllib.request.urlopen(self.health_url, timeout=1).read()
                return
            except OSError:
                time.sleep(0.1)
        self.stop()
        raise ProxyError("credential proxy did not answer on 127.0.0.1")

    def stop(self) -> None:
        """Stop the process, keeping its log (request lines and refusals only)."""
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait()
            self._proc = None
        if self._log_file is not None:
            self._log_file.seek(0)
            self.log = self._log_file.read()
            self._log_file.close()
            self._log_file = None

    def refused(self) -> list[str]:
        return [ln for ln in self.log.splitlines() if "refused" in ln]

    def metered(self) -> int | None:
        totals = re.findall(r"\(total (\d+) of ", self.log)
        return int(totals[-1]) if totals else None

    def __enter__(self) -> HostCredentialProxy:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()
