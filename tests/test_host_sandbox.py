"""UNSAFE host mode (seam_merge/sandbox/host.py): what it still keeps, checked for real
on this machine. No model calls; the proxy is started with a dummy credential."""

import argparse
import http.client
import shutil
import time
from pathlib import Path

import pytest

from seam_merge import cli
from seam_merge.sandbox.base import Sandbox
from seam_merge.sandbox.docker import CredentialProxyContainer, DockerSandbox, ProxyError
from seam_merge.sandbox.host import HostCredentialProxy, HostSandbox


@pytest.fixture
def box(tmp_path):
    return HostSandbox(tmp_path / "home", {"FIXED": "v"})


def test_satisfies_the_sandbox_protocol(box):
    assert isinstance(box, Sandbox)


def test_runs_in_the_workdir_and_reports_the_exit_code(box, tmp_path):
    (tmp_path / "f.txt").write_text("hi")
    res = box.run("cat f.txt; echo err >&2; exit 3", tmp_path, timeout=30)
    assert res.exit_code == 3 and "hi" in res.output and "err" in res.output


def test_env_is_allowlisted_and_home_is_its_own(box, tmp_path, monkeypatch):
    """No credential or interpreter settings leak from SEAM's environment."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "real-secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "real-token")
    monkeypatch.setenv("PYTHONPATH", "/evil")
    res = box.run("env", tmp_path, timeout=30)
    assert "real-secret" not in res.output and "real-token" not in res.output
    assert "PYTHONPATH" not in res.output
    assert f"HOME={tmp_path / 'home'}" in res.output and "FIXED=v" in res.output
    assert (tmp_path / "home").is_dir()


def test_missing_command_is_an_env_failure(box, tmp_path):
    assert box.run("no-such-command-seam", tmp_path, timeout=30).env_failure


def test_timeout_kills_the_whole_process_group(box, tmp_path):
    t0 = time.monotonic()
    res = box.run("sleep 30 & sleep 30", tmp_path, timeout=1)
    assert res.timed_out and not res.ok
    assert time.monotonic() - t0 < 10  # the background child did not hold the pipe open


def _get(proxy, method, path):
    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
    conn.request(method, path)
    r = conn.getresponse()
    r.read()
    conn.close()
    return r.status


def test_host_proxy_serves_health_refuses_the_rest_and_keeps_its_log(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-for-this-test")
    with HostCredentialProxy("ANTHROPIC_API_KEY", token_cap=99) as proxy:
        assert proxy.base_url == f"http://127.0.0.1:{proxy.port}"
        assert _get(proxy, "GET", "/seam-proxy/health") == 200
        assert _get(proxy, "GET", "/v1/models") == 403
        argv = proxy.argv()
    assert "dummy-for-this-test" not in " ".join(argv)  # by env name, never in argv
    assert argv[argv.index("--listen") + 1] == "127.0.0.1"
    assert argv[argv.index("--token-cap") + 1] == "99"
    assert any("/v1/models" in line for line in proxy.refused())
    env = proxy.worker_env()
    assert env["ANTHROPIC_API_KEY"].endswith("placeholder")
    assert env["ANTHROPIC_BASE_URL"] == proxy.base_url


def test_host_proxy_without_its_credential_fails_to_start(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ProxyError, match="not set"):
        HostCredentialProxy("ANTHROPIC_API_KEY").start()


def _args(tmp_path, unsafe):
    return argparse.Namespace(unsafe_host=unsafe, state_dir=tmp_path, image="img",
                              runtime="docker", token_cap=5)


def test_cli_picks_containers_unless_unsafe_host_is_given(tmp_path):
    safe, unsafe = _args(tmp_path, False), _args(tmp_path, True)
    assert isinstance(cli.sandbox_for(safe), DockerSandbox)
    assert isinstance(cli.proxy_for(safe, "ANTHROPIC_API_KEY"), CredentialProxyContainer)
    host = cli.sandbox_for(unsafe, {"K": "v"}, network="seam-workers", readonly=(".git",))
    assert isinstance(host, HostSandbox) and host.env_values == {"K": "v"}
    assert host.home == Path(tmp_path) / "tmp" / "host-home"
    assert isinstance(cli.proxy_for(unsafe, "ANTHROPIC_API_KEY"), HostCredentialProxy)


def test_unsafe_host_preflight_warns_and_needs_claude(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_host_pytest", lambda args: None)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/claude")
    cli.preflight_sandbox(_args(tmp_path, True), None)
    assert "--unsafe-host" in capsys.readouterr().err
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    with pytest.raises(cli.PreflightError, match="claude"):
        cli.preflight_sandbox(_args(tmp_path, True), None)


def test_python_resolves_on_a_host_that_only_has_python3(tmp_path, monkeypatch):
    """macOS hosts often have no `python`; suites and checks say `python -m pytest`."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    py3 = bin_ / "python3"
    py3.write_text("#!/bin/sh\necho shimmed-python3 \"$@\"\n")
    py3.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    if shutil.which("python", path="/usr/bin:/bin"):
        pytest.skip("this host has a system `python`; the shim is not needed")
    res = HostSandbox(tmp_path / "home").run("python -m pytest -q", tmp_path, timeout=30)
    assert res.output.strip() == "shimmed-python3 -m pytest -q"


def test_an_existing_python_wins_over_the_shim(tmp_path, monkeypatch):
    bin_ = tmp_path / "venv"
    bin_.mkdir()
    for name in ("python", "python3"):
        exe = bin_ / name
        exe.write_text(f"#!/bin/sh\necho {name}\n")
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    assert HostSandbox(tmp_path / "home").run("python", tmp_path, 30).output.strip() == "python"



def _no_pytest_host(tmp_path, monkeypatch):
    """A host whose `python` has no pytest."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    py = bin_ / "python"
    py.write_text("#!/bin/sh\necho 'No module named pytest' >&2\nexit 1\n")
    py.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")


def test_a_host_without_pytest_is_refused_before_anything_is_spent(tmp_path, monkeypatch):
    _no_pytest_host(tmp_path, monkeypatch)
    args = argparse.Namespace(unsafe_host=True, state_dir=tmp_path / "s",
                              suite_cmd="python -m pytest -q", func=cli.cmd_run)
    (tmp_path / "s" / "tmp").mkdir(parents=True)
    with pytest.raises(cli.PreflightError, match="(?s)No module named pytest.*venv"):
        cli._host_pytest(args)
    args.suite_cmd, args.func = "go test ./...", cli.cmd_loop  # the loop judges acceptance
    with pytest.raises(cli.PreflightError):
        cli._host_pytest(args)


def test_without_pytest_a_non_pytest_command_only_warns(tmp_path, monkeypatch, capsys):
    _no_pytest_host(tmp_path, monkeypatch)
    (tmp_path / "s" / "tmp").mkdir(parents=True)
    cli._host_pytest(argparse.Namespace(state_dir=tmp_path / "s", func=cli.cmd_clarify))
    assert "claim and acceptance checks will not run" in capsys.readouterr().err
