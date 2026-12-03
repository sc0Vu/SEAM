"""The vendor worker (doc §16): SEAM itself, not an agent, adds pinned third-party
files to a task's worktree.

It runs no model and no downloaded code: it takes each entry's bytes from the cache
`seam plan` filled (or downloads them again over https), checks them against the
sha256 the human approved in the plan, writes them to their `dest`, and adds the
entries to `seam.deps.json`. Behind the ordinary `Worker` interface (invariant 8),
so the review gate and the merge-time full suite apply as to any task.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from seam_merge.deps import (
    MANIFEST,
    VENDOR_TYPE,
    VendorError,
    cache_get,
    cache_put,
    download,
    entries,
    merged_manifest,
    read_manifest,
    sha256,
)
from seam_merge.engine.scope import path_in_scope
from seam_merge.engine.task import Task
from seam_merge.workers.base import WorkerFailed, WorkerResult


class VendorWorker:
    """`Worker` for tasks of type `vendor`."""

    type = VENDOR_TYPE

    def __init__(self, cache: Path, id: str = "vendor-1",
                 fetch: Callable[[str], bytes] = download) -> None:
        self.id = id
        self.cache = Path(cache)
        self.fetch = fetch

    def _bytes(self, e: dict) -> bytes:
        data = cache_get(self.cache, e["sha256"])
        if data is None:
            data = self.fetch(e["url"])
            if sha256(data) != e["sha256"]:
                raise VendorError(f"{e['url']} now has sha256 {sha256(data)}, not the "
                                  f"pinned {e['sha256']}: the file changed upstream")
            cache_put(self.cache, data)
        return data

    def run(self, task: Task, worktree: Path) -> WorkerResult:
        try:
            pinned = entries(task.spec.spec_ref)
            unpinned = [e["name"] for e in pinned if "sha256" not in e]
            if unpinned:
                raise VendorError(f"{unpinned} have no sha256: re-plan with downloads on "
                                  "(not --offline)")
            for e in pinned:
                if not path_in_scope(e["dest"], task.spec.file_scope):
                    raise VendorError(f"{e['dest']} is outside file_scope")
            if not path_in_scope(MANIFEST, task.spec.file_scope):
                raise VendorError(f"{MANIFEST} is outside file_scope")
            root = Path(worktree)
            for e in pinned:
                dest = root / e["dest"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(self._bytes(e))
            manifest = root / MANIFEST
            current = read_manifest(manifest.read_bytes() if manifest.exists() else None)
            manifest.write_text(json.dumps(merged_manifest(current, pinned), indent=2) + "\n")
        except VendorError as e:
            raise WorkerFailed(str(e)) from None
        names = ", ".join(f"{e['name']} {e['version']}" for e in pinned)
        return WorkerResult(diff=f"vendored {names}")
