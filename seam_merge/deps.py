"""Vendored dependencies (doc §16): third-party files copied into the repository,
each pinned by sha256 in the repository's `seam.deps.json`.

No agent downloads or writes a vendored file. The planner only proposes one (a task
of type `vendor` with `vendor: [{name, version, url, dest, license}]`); `seam plan`
downloads it on the host over https, records its sha256 in the plan (`pin_vendor`)
for the human to approve, and caches the bytes; the `VendorWorker` writes the cached
bytes and the manifest into the task's worktree; the review gate re-checks every
hash and rejects any other task that changes a vendored file or the manifest
(`vendor_problems`). Then the merge-time full suite runs as for any task.

The manifest lives in the repository, not the state dir: the product depends on it
with or without SEAM, so a fresh clone can re-check it (`seam deps verify`).
Package-manager dependencies keep their own lockfile; this lists only copied files.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from seam_merge.engine.errors import SeamError
from seam_merge.engine.scope import path_in_scope

MANIFEST = "seam.deps.json"
VENDOR_TYPE = "vendor"
MAX_BYTES = 50 * 1024 * 1024
FIELDS = ("name", "version", "url", "dest", "license")

# The task's own test: every manifest entry's file matches its hash. Plain python,
# so it runs in the sandbox image with nothing installed.
VERIFY_CMD = (
    "python -c \"import hashlib,json,sys; "
    f"d=json.load(open('{MANIFEST}')); "
    "bad=[e['dest'] for e in d['vendored'] "
    "if hashlib.sha256(open(e['dest'],'rb').read()).hexdigest()!=e['sha256']]; "
    "sys.exit('sha256 mismatch: %s' % bad if bad else 0)\"")


class VendorError(SeamError):
    """A vendored dependency is malformed, could not be fetched, or does not match."""


@dataclass(frozen=True)
class Finding:
    """A plan-time result for one vendor entry, kept in the plan for the human."""

    task: str
    name: str
    ok: bool
    detail: str


def check_entry(e: dict) -> dict:
    """A vendor entry with every field a non-empty string, an https url, and a dest
    that is a plain relative path inside the repository. Raises `VendorError`."""
    if not isinstance(e, dict):
        raise VendorError(f"a vendor entry must be an object, not {e!r}")
    out = {}
    for k in FIELDS:
        v = e.get(k)
        if not isinstance(v, str) or not v.strip():
            raise VendorError(f"vendor entry {e.get('name', '?')!r}: {k} is required")
        out[k] = v.strip()
    if not out["url"].startswith("https://"):
        raise VendorError(f"vendor {out['name']!r}: only https urls ({out['url']})")
    dest = posixpath.normpath(out["dest"])
    if dest.startswith(("/", "../")) or dest in (".", "..", MANIFEST) or "\\" in dest \
            or dest.split("/")[0] == ".git":
        raise VendorError(f"vendor {out['name']!r}: dest must be a file path in the "
                          f"repository, not {out['dest']!r}")
    out["dest"] = dest
    if "sha256" in e:
        sha = str(e["sha256"]).lower()
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise VendorError(f"vendor {out['name']!r}: sha256 is not a sha256")
        out["sha256"] = sha
    return out


def download(url: str, max_bytes: int = MAX_BYTES, timeout: float = 60) -> bytes:
    """GET an https url (redirects must stay https), at most `max_bytes`."""
    if not url.startswith("https://"):
        raise VendorError(f"only https urls: {url}")

    class HttpsOnly(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not newurl.startswith("https://"):
                raise VendorError(f"{url} redirects to a non-https url: {newurl}")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(HttpsOnly)
    req = urllib.request.Request(url, headers={"User-Agent": "seam-vendor"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = resp.read(max_bytes + 1)
    except OSError as e:
        raise VendorError(f"cannot download {url}: {e}") from None
    if len(data) > max_bytes:
        raise VendorError(f"{url} is larger than {max_bytes} bytes")
    return data


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def cache_put(cache: Path, data: bytes) -> str:
    digest = sha256(data)
    cache.mkdir(parents=True, exist_ok=True)
    (cache / digest).write_bytes(data)
    return digest


def cache_get(cache: Path, digest: str) -> bytes | None:
    """The cached bytes for `digest`, re-checked; None if absent or corrupted."""
    path = cache / digest
    if not path.exists():
        return None
    data = path.read_bytes()
    return data if sha256(data) == digest else None


def entries(task: dict | str) -> list[dict]:
    """A vendor task's entries: from a plan task dict, or from a stored spec_ref."""
    if isinstance(task, str):
        try:
            data = json.loads(task)
        except ValueError:
            raise VendorError("a vendor task's spec_ref is not its JSON entries") from None
        raw = data.get("vendor") if isinstance(data, dict) else None
    else:
        raw = task.get("vendor")
    if not isinstance(raw, list) or not raw:
        raise VendorError("a vendor task needs a non-empty `vendor` list")
    return [check_entry(e) for e in raw]


def acceptance_code(pinned: list[dict]) -> str:
    """A pytest file passing only once every entry is in the manifest and its file
    matches the pinned hash (so it fails on today's code, as acceptance must)."""
    want = {e["dest"]: e["sha256"] for e in pinned}
    return (
        "import hashlib, json\n\n"
        f"WANT = {json.dumps(want, indent=1)}\n\n\n"
        "def test_vendored_files_match_their_pins():\n"
        f"    manifest = json.load(open('{MANIFEST}'))\n"
        "    listed = {e['dest']: e['sha256'] for e in manifest['vendored']}\n"
        "    for dest, sha in WANT.items():\n"
        "        assert listed.get(dest) == sha\n"
        "        assert hashlib.sha256(open(dest, 'rb').read()).hexdigest() == sha\n")


def pin_vendor(tasks: list[dict], cache: Path,
               fetch: Callable[[str], bytes] = download,
               offline: bool = False) -> list[Finding]:
    """Download and pin every vendor task's files, in place: each entry gains its
    sha256, the bytes go to `cache`, and the task gets the generated spec_ref,
    test_cmd and acceptance, with every dest and the manifest in its file_scope.
    An entry that already has a sha256 (a human pinned it) must match it. With
    `offline`, nothing is fetched and each vendor task is reported unpinned."""
    findings = []
    for t in tasks:
        if t.get("type") != VENDOR_TYPE:
            continue
        try:
            raw = entries(t)
        except VendorError as e:
            findings.append(Finding(t["key"], "?", False, str(e)))
            continue
        pinned = []
        for e in raw:
            if offline:
                findings.append(Finding(t["key"], e["name"], False,
                                        "offline: not downloaded, so not pinned"))
                pinned = None
                break
            try:
                data = fetch(e["url"])
            except VendorError as err:
                findings.append(Finding(t["key"], e["name"], False, str(err)))
                pinned = None
                break
            digest = cache_put(cache, data)
            if e.get("sha256") and e["sha256"] != digest:
                findings.append(Finding(t["key"], e["name"], False,
                                        f"downloaded sha256 {digest} != pinned {e['sha256']}"))
                pinned = None
                break
            pinned.append({**e, "sha256": digest})
            findings.append(Finding(t["key"], e["name"], True,
                                    f"{e['url']} -> {e['dest']} ({len(data)} bytes, "
                                    f"sha256 {digest}, {e['license']})"))
        if pinned is None:
            continue
        t["vendor"] = pinned
        t["spec_ref"] = json.dumps({"vendor": pinned}, indent=1)
        t["test_cmd"] = VERIFY_CMD
        t["may_change_tests"] = []
        t["claim_probes"] = []
        t["acceptance"] = {"scenario": "every vendored file is in seam.deps.json and "
                                       "matches its pinned sha256",
                           "code": acceptance_code(pinned)}
        scope = [s for s in t.get("file_scope", []) if s]
        for path in [e["dest"] for e in pinned] + [MANIFEST]:
            if not path_in_scope(path, scope):
                scope.append(path)
        t["file_scope"] = scope
    return findings


def merged_manifest(current: dict | None, pinned: list[dict]) -> dict:
    """The manifest with `pinned` added, replacing any entry with the same dest."""
    have = [e for e in (current or {}).get("vendored", [])
            if e.get("dest") not in {p["dest"] for p in pinned}]
    return {"vendored": sorted(have + pinned, key=lambda e: e["dest"])}


def read_manifest(text: str | bytes | None) -> dict:
    """A manifest's content; `{"vendored": []}` for none. Raises `VendorError`."""
    if text is None:
        return {"vendored": []}
    try:
        data = json.loads(text)
        items = data["vendored"]
        if not isinstance(items, list):
            raise TypeError
        for e in items:
            check_entry(e)
            if "sha256" not in e:
                raise VendorError(f"{MANIFEST}: {e.get('dest')} has no sha256")
    except (ValueError, KeyError, TypeError):
        raise VendorError(f"{MANIFEST} is not {{\"vendored\": [...]}}") from None
    return data


def vendor_problems(changed: list[str], base_manifest: str | bytes | None,
                    head_manifest: str | bytes | None,
                    read_head: Callable[[str], bytes | None], is_vendor_task: bool,
                    allowed: list[dict] = ()) -> list[str]:
    """What the review gate refuses (empty = fine).

    Any task: a file the base manifest lists may not change, nor be removed. A task
    that is not a vendor task may not touch the manifest. A vendor task may change
    only its own entries' files and the manifest; every manifest entry on the branch
    must match its file, and its own entries must be exactly the pinned `allowed`."""
    problems = []
    try:
        base = read_manifest(base_manifest)
        head = read_manifest(head_manifest)
    except VendorError as e:
        return [str(e)]
    own = {e["dest"]: e for e in allowed}
    for e in base["vendored"]:
        if e["dest"] in changed and e["dest"] not in own:
            problems.append(f"{e['dest']} is vendored (pinned in {MANIFEST}); no task may "
                            "change it")
    if not is_vendor_task:
        if MANIFEST in changed:
            problems.append(f"{MANIFEST} changed: only a vendor task (SEAM itself) may "
                            "change it")
        return problems
    for path in changed:
        if path != MANIFEST and path not in own:
            problems.append(f"a vendor task changed {path}, which is not one of its entries")
    listed = {e["dest"]: e for e in head["vendored"]}
    for dest, e in own.items():
        if listed.get(dest, {}).get("sha256") != e["sha256"]:
            problems.append(f"{MANIFEST} does not pin {dest} to {e['sha256']}")
    for dest, e in listed.items():
        data = read_head(dest)
        if data is None or sha256(data) != e["sha256"]:
            problems.append(f"{dest} does not match its pinned sha256")
    return problems


def verify(root: Path) -> list[str]:
    """Problems with the manifest in a checkout at `root` (empty = all match)."""
    path = Path(root) / MANIFEST
    if not path.exists():
        return []
    try:
        manifest = read_manifest(path.read_bytes())
    except VendorError as e:
        return [str(e)]
    out = []
    for e in manifest["vendored"]:
        f = Path(root) / e["dest"]
        if not f.is_file():
            out.append(f"{e['dest']}: missing")
        elif sha256(f.read_bytes()) != e["sha256"]:
            out.append(f"{e['dest']}: sha256 does not match")
    return out
