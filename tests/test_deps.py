"""Vendored dependencies (doc §16): planned by the lead, downloaded and pinned by SEAM
at plan time, written by the VendorWorker, re-checked by the review gate."""

import hashlib
import json
import subprocess
import sys

import pytest

from seam_merge import deps
from seam_merge.engine.git import GitRepo
from seam_merge.engine.states import State
from seam_merge.engine.task import Task, TaskSpec
from seam_merge.reviewer.gate import ReviewGate
from seam_merge.workers.base import WorkerFailed
from seam_merge.workers.vendor import VendorWorker
from tests.fakes import ImportCheckSandbox
from tests.gitfixture import branch_with, make_repo

THREE = b"export const REVISION = '170';\n"
SHA = hashlib.sha256(THREE).hexdigest()
URL = "https://unpkg.com/three@0.170.0/build/three.module.min.js"
ENTRY = {"name": "three.js", "version": "0.170.0", "url": URL,
         "dest": "web/vendor/three.module.min.js", "license": "MIT"}


def vendor_task(**kw):
    return {"key": "vendor_three", "type": "vendor", "description": "add three.js",
            "spec_ref": "", "file_scope": ["web/vendor/**"], "blocked_by": [],
            "test_cmd": "", "may_change_tests": [], "claim_probes": [],
            "acceptance": {"scenario": "s", "code": "x"}, "vendor": [dict(ENTRY)], **kw}


@pytest.mark.parametrize("bad, why", [
    ({"url": "http://x/three.js"}, "only https"),
    ({"dest": "../outside.js"}, "dest must be"),
    ({"dest": "/etc/passwd"}, "dest must be"),
    ({"dest": "seam.deps.json"}, "dest must be"),
    ({"dest": ".git/hooks/pre-commit"}, "dest must be"),
    ({"license": ""}, "license is required"),
    ({"sha256": "abc"}, "not a sha256"),
])
def test_an_entry_must_be_https_and_land_inside_the_repo(bad, why):
    with pytest.raises(deps.VendorError, match=why):
        deps.check_entry({**ENTRY, **bad})


def test_plan_time_pins_each_file_by_its_hash_and_writes_the_task(tmp_path):
    tasks = [vendor_task(), {"key": "scene", "type": "frontend"}]
    fetched = []
    findings = deps.pin_vendor(tasks, tmp_path / "cache",
                               fetch=lambda url: fetched.append(url) or THREE)
    assert fetched == [URL]
    (f,) = findings
    assert f.ok and SHA in f.detail and "MIT" in f.detail
    t = tasks[0]
    assert t["vendor"] == [{**ENTRY, "sha256": SHA}]
    assert json.loads(t["spec_ref"]) == {"vendor": [{**ENTRY, "sha256": SHA}]}
    assert t["file_scope"] == ["web/vendor/**", "seam.deps.json"]  # dest already covered
    assert t["test_cmd"] == deps.VERIFY_CMD
    assert (tmp_path / "cache" / SHA).read_bytes() == THREE
    assert tasks[1] == {"key": "scene", "type": "frontend"}  # other tasks untouched


def test_the_acceptance_and_task_test_fail_before_and_pass_after(tmp_path):
    t = vendor_task()
    deps.pin_vendor([t], tmp_path / "cache", fetch=lambda url: THREE)
    root = tmp_path / "repo"
    root.mkdir()
    (root / "test_acc.py").write_text(t["acceptance"]["code"])

    def acceptance():
        return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                               "test_acc.py"], cwd=root, capture_output=True).returncode

    def task_test():
        return subprocess.run(["sh", "-c", deps.VERIFY_CMD.replace("python", sys.executable, 1)],
                              cwd=root, capture_output=True).returncode

    assert acceptance() != 0  # today: nothing vendored
    (root / "web/vendor").mkdir(parents=True)
    (root / ENTRY["dest"]).write_bytes(THREE)
    (root / deps.MANIFEST).write_text(json.dumps(deps.merged_manifest(None, t["vendor"])))
    assert acceptance() == 0 and task_test() == 0
    (root / ENTRY["dest"]).write_bytes(b"tampered")
    assert acceptance() != 0 and task_test() != 0


def test_offline_or_a_failed_or_changed_download_leaves_the_task_unpinned(tmp_path):
    t = vendor_task()
    (f,) = deps.pin_vendor([t], tmp_path, offline=True)
    assert not f.ok and "offline" in f.detail and "sha256" not in t["vendor"][0]

    def boom(url):
        raise deps.VendorError("cannot download: 404")

    (f,) = deps.pin_vendor([vendor_task()], tmp_path, fetch=boom)
    assert not f.ok and "404" in f.detail
    pinned_by_human = vendor_task(vendor=[{**ENTRY, "sha256": "0" * 64}])
    (f,) = deps.pin_vendor([pinned_by_human], tmp_path, fetch=lambda url: THREE)
    assert not f.ok and "!= pinned" in f.detail


def test_the_vendor_worker_writes_cached_bytes_and_the_manifest(tmp_path):
    t = vendor_task()
    cache = tmp_path / "cache"
    deps.pin_vendor([t], cache, fetch=lambda url: THREE)
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / deps.MANIFEST).write_text(json.dumps({"vendored": [
        {**ENTRY, "name": "old", "dest": "web/vendor/old.js", "sha256": "1" * 64}]}))
    spec = TaskSpec(goal_id="g", type="vendor", description="d",
                    file_scope=tuple(t["file_scope"]), spec_ref=t["spec_ref"])
    task = Task(id=1, spec=spec, state=State.IN_PROGRESS)
    never = []
    result = VendorWorker(cache, fetch=lambda url: never.append(url) or b"").run(task, wt)
    assert never == [] and "three.js 0.170.0" in result.diff
    assert (wt / ENTRY["dest"]).read_bytes() == THREE
    manifest = json.loads((wt / deps.MANIFEST).read_text())
    assert [e["dest"] for e in manifest["vendored"]] == ["web/vendor/old.js", ENTRY["dest"]]
    # The cache is gone and upstream changed the file: refuse, never write it.
    (cache / SHA).unlink()
    with pytest.raises(WorkerFailed, match="changed upstream"):
        VendorWorker(cache, fetch=lambda url: b"evil").run(task, tmp_path / "wt2")
    unpinned = TaskSpec(goal_id="g", type="vendor", description="d", file_scope=("**",),
                        spec_ref=json.dumps({"vendor": [ENTRY]}))
    with pytest.raises(WorkerFailed, match="no sha256"):
        VendorWorker(cache).run(Task(id=2, spec=unpinned, state=State.IN_PROGRESS), wt)


# -- the review gate --------------------------------------------------------------------

class NoReviewer:
    id = "rev"

    def __init__(self):
        self.requests = []

    def review(self, request):
        from seam_merge.reviewer.base import Verdict
        self.requests.append(request)
        return Verdict(True, "lgtm")


def gate_task(branch, type="backend", scope=("**",), spec_ref=""):
    spec = TaskSpec(goal_id="g", type=type, description="d", file_scope=tuple(scope),
                    test_cmd="", spec_ref=spec_ref)
    return Task(id=1, spec=spec, state=State.IN_REVIEW, owner="w1", branch=branch)


@pytest.fixture
def vendored(tmp_path):
    """A repo whose main already vendors three.js."""
    manifest = json.dumps(deps.merged_manifest(None, [{**ENTRY, "sha256": SHA}]))
    repo = make_repo(tmp_path, {"lib.py": "def greet():\n    pass\n",
                                ENTRY["dest"]: THREE.decode(), deps.MANIFEST: manifest})
    reviewer = NoReviewer()
    return repo, reviewer, ReviewGate(GitRepo(repo), ImportCheckSandbox(), reviewer)


def test_no_ordinary_task_may_change_a_vendored_file_or_the_manifest(vendored):
    repo, reviewer, gate = vendored
    branch_with(repo, "edit", {ENTRY["dest"]: "patched"})
    v = gate.review(gate_task("edit"))
    assert not v.approve and "is vendored" in v.notes
    branch_with(repo, "pin", {deps.MANIFEST: '{"vendored": []}'})
    v = gate.review(gate_task("pin"))
    assert not v.approve and "only a vendor task" in v.notes
    branch_with(repo, "ok", {"web/game.js": "import * as THREE from './vendor/x.js'\n"})
    assert gate.review(gate_task("ok")).approve
    assert len(reviewer.requests) == 1  # only the ordinary change reached the model


def test_a_vendor_task_is_approved_on_its_hashes_without_a_model(tmp_path):
    repo = make_repo(tmp_path, {"lib.py": "def greet():\n    pass\n"})
    reviewer = NoReviewer()
    gate = ReviewGate(GitRepo(repo), ImportCheckSandbox(), reviewer)
    pinned = [{**ENTRY, "sha256": SHA}]
    spec_ref = json.dumps({"vendor": pinned})
    good = json.dumps(deps.merged_manifest(None, pinned))
    branch_with(repo, "v", {ENTRY["dest"]: THREE.decode(), deps.MANIFEST: good})
    v = gate.review(gate_task("v", "vendor", spec_ref=spec_ref))
    assert v.approve and "sha256" in v.notes and reviewer.requests == []
    branch_with(repo, "bad", {ENTRY["dest"]: "not three", deps.MANIFEST: good})
    v = gate.review(gate_task("bad", "vendor", spec_ref=spec_ref))
    assert not v.approve and "does not match" in v.notes
    branch_with(repo, "extra", {ENTRY["dest"]: THREE.decode(), deps.MANIFEST: good,
                                "lib.py": "def evil(): pass\n"})
    v = gate.review(gate_task("extra", "vendor", spec_ref=spec_ref))
    assert not v.approve and "not one of its entries" in v.notes


def test_seam_deps_verify_checks_a_checkout(tmp_path, capsys):
    from seam_merge import cli
    (tmp_path / "web/vendor").mkdir(parents=True)
    (tmp_path / ENTRY["dest"]).write_bytes(THREE)
    (tmp_path / deps.MANIFEST).write_text(
        json.dumps(deps.merged_manifest(None, [{**ENTRY, "sha256": SHA}])))
    assert cli.main(["deps", "verify", "--dir", str(tmp_path)]) == 0
    (tmp_path / ENTRY["dest"]).write_bytes(b"changed")
    assert cli.main(["deps", "verify", "--dir", str(tmp_path)]) == 1
    assert "sha256 does not match" in capsys.readouterr().out
