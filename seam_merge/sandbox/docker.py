"""Container sandbox: one throwaway container per command (invariant 10).

Docker by default; any docker-compatible engine described by an `Engine` (Podman)
works the same way, since every call goes through that engine's CLI.

The container gets the work directory mounted at /work and nothing else from the
host: no capabilities, no privilege escalation, capped memory/pids, and by default no
network. Worker runs need the model API: they run on the internal `seam-workers`
network, whose only reachable host is the credential proxy (`CredentialProxyContainer`,
doc §10), with a placeholder credential. The real credential reaches only the proxy,
by env-var NAME (`-e NAME`), so it never appears in argv or logs and never enters a
worker container (invariant 13).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from seam_merge.engine.errors import SeamError
from seam_merge.sandbox.base import RunResult
from seam_merge.sandbox.proxy import CREDENTIAL_KINDS, HEALTH_PATH

DEFAULT_IMAGE = "seam-sandbox"  # built by `seam image build` from DOCKERFILE
DOCKERFILE = Path(__file__).with_name("Dockerfile")  # package data
WORKER_NETWORK = "seam-workers"  # --internal: no route out except via the proxy
# Not internal: for agents a human has chosen to give the internet (the web
# researcher, and workers under --worker-network). They still reach the model only
# through the proxy, with a placeholder credential (invariant 13).
OPEN_NETWORK = "seam-open"
PROXY_PORT = 8080
# Its source is passed to `python3 -c`, not mounted: a bind mount only works from a
# host path the Docker VM shares (colima shares just $HOME), and the installed
# package may live anywhere. The source holds no secret.
PROXY_SCRIPT = Path(__file__).with_name("proxy.py")
CONTAINER_HOME = "/tmp"  # writable for any uid; HOME when running as the host user


@dataclass(frozen=True)
class Engine:
    """A docker-compatible container CLI, and the few places it differs from docker.

    Every isolation flag SEAM relies on (`--network none`/`--internal`, `--cap-drop
    ALL`, `no-new-privileges`, memory/pids caps, `--pull never`) means the same in each
    engine listed here; what differs is how the host user is mapped, which network
    gives the proxy egress, and how a build reads a Dockerfile from stdin.
    """

    name: str
    exe: str
    egress_network: str  # a normal (non-internal) network the proxy joins for egress
    create_egress: bool  # SEAM creates `egress_network` if it is missing
    keep_id: bool  # Linux: map the host uid with `--userns keep-id`, not `--user`
    start_hint: str  # shown when the engine is not reachable

    def user_args(self, platform: str = sys.platform) -> dict[str, str | None]:
        """`DockerSandbox` keyword args that let a container write the host's work
        dirs: docker runs as the host uid on Linux (`host_user`); rootless Podman
        instead maps the host uid into the container with `--userns keep-id` (a plain
        `--user` there maps to a subordinate uid that cannot write the bind mount).
        macOS engines map ownership in their file sharing, so nothing is needed."""
        if not platform.startswith("linux"):
            return {"user": None, "userns": None}
        if self.keep_id:
            return {"user": None, "userns": "keep-id"}
        return {"user": host_user(platform), "userns": None}


ENGINES = {
    "docker": Engine("docker", "docker", "bridge", False, False,
                     "is the docker daemon running (colima start?)"),
    "podman": Engine("podman", "podman", "seam-egress", True, True,
                     "is podman set up (podman machine start, on macOS)?"),
}
DEFAULT_ENGINE = "docker"
ENGINE_ENV = "SEAM_CONTAINER_RUNTIME"  # default for --runtime


def engine(name: str | None = None) -> Engine:
    """The engine named `name`, else `$SEAM_CONTAINER_RUNTIME`, else docker."""
    name = name or os.environ.get(ENGINE_ENV) or DEFAULT_ENGINE
    if name not in ENGINES:
        raise SeamError(f"unknown container runtime {name!r}; one of {sorted(ENGINES)}")
    return ENGINES[name]


def host_user(platform: str = sys.platform) -> str | None:
    """The `--user` for containers that write the host's work dirs, or None to keep
    the image's user (`node`, uid 1000).

    On Linux a bind mount keeps host ownership, so a container user with another uid
    cannot write the worktree (and git refuses it as dubious ownership): run as the
    host uid:gid instead. macOS (Colima, Docker Desktop) maps ownership in its file
    sharing, so the image's user already works there and is left alone.
    """
    if platform.startswith("linux"):
        return f"{os.getuid()}:{os.getgid()}"
    return None


class DockerSandbox:
    """`Sandbox` backed by `docker run --rm`. Each call is a fresh container.

    Images are never pulled implicitly (`--pull never`): the image must already be
    built or pulled. An implicit pull would download whatever the name resolves to at
    that moment, and docker's pull progress would land in the command's output (the
    task tests' output the reviewer reads, the merge-suite tail in escalation notes).
    """

    def __init__(
        self,
        image: str = DEFAULT_IMAGE,
        memory: str = "2g",
        pids_limit: int = 512,
        docker: str = "docker",
        network: str = "none",
        env_names: tuple[str, ...] = (),
        readonly: tuple[str, ...] = (),
        user: str | None = None,
        env_values: dict[str, str] | None = None,
        userns: str | None = None,
    ) -> None:
        """`readonly`: paths under the work dir re-mounted read-only (e.g. a worktree's
        `.git` file, so a worker cannot repoint host git at a hostile config).
        `env_names` pass host env vars through by name; `env_values` set fixed values,
        which appear in argv, so they must never be secrets (placeholders, URLs).
        `user`: run as this uid:gid (see `host_user`); HOME then defaults to a
        directory any uid can write, since that uid has no home in the image.
        `userns`: a user-namespace mode (`keep-id` for rootless Podman), which, like
        `user`, makes HOME such a directory.
        `docker`: the engine's executable (`Engine.exe`)."""
        self.image = image
        self.memory = memory
        self.pids_limit = pids_limit
        self.docker = docker
        self.network = network
        self.env_names = env_names
        self.readonly = readonly
        self.user = user
        self.env_values = dict(env_values or {})
        self.userns = userns

    def command(self, cmd: str, workdir: Path, name: str) -> list[str]:
        """The full `docker run` argv for `cmd` (exposed so the flags are testable)."""
        root = Path(workdir).resolve()
        argv = [
            self.docker, "run", "--rm", "--pull", "never", "--name", name,
            "--network", self.network,
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--memory", self.memory,
            "--pids-limit", str(self.pids_limit),
            "-v", f"{root}:/work",
        ]
        for rel in self.readonly:
            if (root / rel).exists():
                argv += ["-v", f"{root / rel}:/work/{rel}:ro"]
        for env_name in self.env_names:
            argv += ["-e", env_name]
        for k, v in self.env_values.items():
            argv += ["-e", f"{k}={v}"]
        if self.user:
            argv += ["--user", self.user]
        if self.userns:
            argv += ["--userns", self.userns]
        if (self.user or self.userns) and "HOME" not in self.env_values:
            argv += ["-e", f"HOME={CONTAINER_HOME}"]
        return [*argv, "-w", "/work", self.image, "sh", "-c", cmd]

    def run(self, cmd: str, workdir: Path, timeout: float,
            log: Path | None = None) -> RunResult:
        """Run `cmd` in a fresh container. With `log`, the output goes to that file
        as it is produced (stdout and stderr together) and is read back after."""
        name = f"seam-{uuid.uuid4().hex[:12]}"
        if log is not None:
            return self._run_logged(cmd, workdir, timeout, Path(log), name)
        try:
            proc = subprocess.run(
                self.command(cmd, workdir, name),
                capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            subprocess.run([self.docker, "kill", name], capture_output=True)
            # TimeoutExpired carries bytes even with text=True.
            out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            return RunResult(exit_code=-1, output=out, timed_out=True)
        return RunResult(exit_code=proc.returncode, output=proc.stdout + proc.stderr)

    def _run_logged(self, cmd: str, workdir: Path, timeout: float, log: Path,
                    name: str) -> RunResult:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("w") as f:
            try:
                proc = subprocess.run(self.command(cmd, workdir, name), stdout=f,
                                      stderr=subprocess.STDOUT, timeout=timeout)
            except subprocess.TimeoutExpired:
                subprocess.run([self.docker, "kill", name], capture_output=True)
                return RunResult(-1, log.read_text(errors="replace"), timed_out=True)
        return RunResult(proc.returncode, log.read_text(errors="replace"))


class ImageBuildFailed(SeamError):
    """The image build failed; its output was already shown."""


def build_image_argv(tag: str = DEFAULT_IMAGE, claude_code_version: str | None = None,
                     eng: Engine | None = None, empty_dir: str | None = None) -> list[str]:
    """Build argv for the sandbox image. The Dockerfile is fed on stdin with no build
    context (docker's `-`), or for engines without that form `-f -` with `empty_dir`
    as the context, so nothing from the host directory is sent to the builder."""
    eng = eng or ENGINES[DEFAULT_ENGINE]
    argv = [eng.exe, "build", "-t", tag]
    if claude_code_version:
        argv += ["--build-arg", f"CLAUDE_CODE_VERSION={claude_code_version}"]
    if eng.name == "docker":
        return [*argv, "-"]
    if empty_dir is None:
        raise ValueError("empty_dir is required for this engine")
    return [*argv, "-f", "-", empty_dir]


def build_image(tag: str = DEFAULT_IMAGE, claude_code_version: str | None = None,
                eng: Engine | None = None) -> None:
    """Build the sandbox image locally from the packaged Dockerfile. Built on the
    user's machine, never pulled: SEAM runs containers with `--pull never`."""
    eng = eng or ENGINES[DEFAULT_ENGINE]
    with DOCKERFILE.open("rb") as dockerfile, tempfile.TemporaryDirectory() as empty:
        if subprocess.run(build_image_argv(tag, claude_code_version, eng, empty),
                          stdin=dockerfile).returncode:
            raise ImageBuildFailed(f"{eng.name} build of {tag!r} failed (output above)")


class ProxyError(SeamError):
    """The credential proxy or its network could not be set up."""


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class CredentialProxyContainer:
    """Lifecycle of the credential proxy (doc §10): the internal worker network and
    one proxy container that is the only holder of the real credential.

    The proxy starts on the internal network, is then connected to `bridge` for its
    own egress, and serves only clients from the internal network's subnet. Use as a
    context manager so the container is removed even on Ctrl-C.
    """

    def __init__(
        self,
        credential_env: str,
        image: str = DEFAULT_IMAGE,
        network: str = WORKER_NETWORK,
        docker: str = "docker",
        script: Path = PROXY_SCRIPT,
        runner: Runner = subprocess.run,
        token_cap: int | None = None,
        eng: Engine | None = None,
        open: bool = False,
    ) -> None:
        """`token_cap`: metered tokens the proxy forwards before it refuses
        generation (None = no cap); it covers every agent that uses this proxy.
        `eng`: the container engine; its executable overrides `docker`.
        `open`: serve agents on `OPEN_NETWORK`, which is NOT internal: they have the
        internet. Only for an agent a human gave it (doc §16); the default keeps
        agents on the internal network with no route out but the proxy."""
        if credential_env not in CREDENTIAL_KINDS:
            raise ProxyError(f"unknown credential {credential_env!r}")
        self.kind = CREDENTIAL_KINDS[credential_env]
        self.image = image
        self.open = open
        self.network = OPEN_NETWORK if open else network
        self.engine = eng or ENGINES[DEFAULT_ENGINE]
        self.docker = self.engine.exe if eng else docker
        self.script = Path(script).resolve()
        self.runner = runner
        self.token_cap = token_cap
        self.name = f"seam-proxy-{uuid.uuid4().hex[:8]}"
        self.started = False
        self.log = ""

    @property
    def base_url(self) -> str:
        return f"http://{self.name}:{PROXY_PORT}"

    @property
    def health_url(self) -> str:
        return self.base_url + HEALTH_PATH

    def worker_env(self) -> dict[str, str]:
        """Env for worker containers: the proxy URL and a placeholder credential of
        the real one's kind (so Claude Code picks the matching auth mode). No secrets."""
        return {
            "ANTHROPIC_BASE_URL": self.base_url,
            self.kind.env_name: self.kind.placeholder,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }

    def _docker(self, *args: str) -> subprocess.CompletedProcess[str]:
        return self.runner([self.docker, *args], capture_output=True, text=True)

    def _network_info(self, name: str) -> tuple[bool, list[str]] | None:
        """(internal, subnets) of network `name`, or None if it does not exist.

        Read from `network inspect`'s JSON, whose shape differs by engine: docker
        has `Internal` and `IPAM.Config[].Subnet`, Podman `internal` and
        `subnets[].subnet`."""
        info = self._docker("network", "inspect", name)
        if info.returncode != 0:
            return None
        try:
            data = json.loads(info.stdout)
            net = data[0] if isinstance(data, list) else data
        except (ValueError, IndexError, KeyError) as e:
            raise ProxyError(f"cannot read network {name}: {e}") from None
        internal = bool(net.get("Internal", net.get("internal", False)))
        configs = (net.get("IPAM") or {}).get("Config") or net.get("subnets") or []
        subnets = [c.get("Subnet") or c.get("subnet") for c in configs]
        return internal, [s for s in subnets if s]

    def _ensure_network(self) -> list[str]:
        if self._network_info(self.network) is None:
            made = self._docker("network", "create",
                                *(() if self.open else ("--internal",)), self.network)
            if made.returncode != 0:
                raise ProxyError(f"cannot create network {self.network}: {made.stderr}")
        info = self._network_info(self.network)
        if info is None:
            raise ProxyError(f"network {self.network} vanished after creating it")
        internal, subnets = info
        if internal != (not self.open):
            raise ProxyError(f"network {self.network} exists but is "
                             + ("--internal, so it gives no internet" if self.open
                                else "not --internal") +
                             f"; remove it ({self.docker} network rm {self.network})")
        if not subnets:
            raise ProxyError(f"network {self.network} has no subnet")
        return subnets

    def _ensure_egress(self) -> str:
        """The network that gives the proxy (and only the proxy) a route out."""
        name = self.engine.egress_network
        if self.engine.create_egress:
            info = self._network_info(name)
            if info is None:
                made = self._docker("network", "create", name)
                if made.returncode != 0:
                    raise ProxyError(f"cannot create network {name}: {made.stderr}")
            elif info[0]:
                raise ProxyError(f"network {name} is --internal, so it gives no egress; "
                                 f"remove it ({self.docker} network rm {name})")
        return name

    def argv(self, subnets: list[str]) -> list[str]:
        """The proxy's `docker run` argv (exposed so its flags are testable)."""
        argv = [
            self.docker, "run", "-d", "--rm", "--pull", "never", "--name", self.name,
            "--network", self.network,
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--memory", "256m", "--pids-limit", "64",
            "-e", self.kind.env_name,  # by name: the value never enters argv
            self.image, "python3", "-c", self.script.read_text(),
            "--credential-env", self.kind.env_name, "--port", str(PROXY_PORT),
        ]
        for subnet in subnets:
            argv += ["--allow", subnet]
        if self.token_cap is not None:
            argv += ["--token-cap", str(self.token_cap)]
        return argv

    def start(self) -> None:
        subnets = self._ensure_network()
        ran = self._docker(*self.argv(subnets)[1:])
        if ran.returncode != 0:
            raise ProxyError(f"cannot start proxy: {ran.stderr}")
        self.started = True
        if self.open:
            return  # its network already routes out
        try:
            egress = self._ensure_egress()
        except ProxyError:
            self.stop()
            raise
        linked = self._docker("network", "connect", egress, self.name)
        if linked.returncode != 0:
            self.stop()
            raise ProxyError(f"cannot give proxy egress: {linked.stderr}")

    def stop(self) -> None:
        """Remove the container, keeping its log (request lines and refusals only)."""
        if self.started:
            logs = self._docker("logs", self.name)
            self.log = (logs.stdout or "") + (logs.stderr or "")
            self._docker("rm", "-f", self.name)
            self.started = False

    def refused(self) -> list[str]:
        """Requests the proxy refused, from the log kept by `stop()`."""
        return [ln for ln in self.log.splitlines() if "refused" in ln]

    def metered(self) -> int | None:
        """Total metered tokens from the log kept by `stop()` (None: none recorded)."""
        totals = re.findall(r"\(total (\d+) of ", self.log)
        return int(totals[-1]) if totals else None

    def __enter__(self) -> CredentialProxyContainer:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()
