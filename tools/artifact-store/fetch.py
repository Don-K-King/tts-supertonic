#!/usr/bin/env python3
"""Local artefact store: the model and every Python wheel this service's image bakes, fetched ONCE.

The store directory (``<repo>/artifact-store/``, gitignored, never pushed) holds
each item of ``manifest.json`` at its pinned revision. Image builds read it as
named BuildKit contexts (``contexts`` below) and never contact Hugging Face,
GitHub, PyPI or the PyTorch index; only a MISSING file is downloaded, then
verified by size and sha256. A present file is never downloaded again - a wrong
one is an error. A file entry carries either the ``url`` it is downloaded from or
``built_from`` (our own wheel, built from a commit of this repository): such
a file is never downloaded and never built here - a missing one fails the run
with the command that builds it, after every downloadable file is fetched (the
build command reads its build tools from the same folder).

Standard library only: the host build daemon runs this with the system python,
from a commit export of this repository and with ``ARTIFACT_STORE`` naming the
store of the checkout (the export has none).
``pin-wheels`` alone (a maintainer step, never part of a build) also needs pip.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
MANIFEST_PATH = HERE / "manifest.json"
DEFAULT_STORE = REPO_ROOT / "artifact-store"
STATE_NAME = ".fetch-state.json"
SCHEMA_VERSION = 1
CHUNK = 1024 * 1024
TIMEOUT_S = 60
HEX40 = re.compile(r"^[0-9a-f]{40}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# wheelhouse: a flat directory of wheels for pip --find-links; each file is
# stored under the (percent-decoded) name its URL ends in, which carries the
# pinned version. A package that ships no wheel at all is stored as its sdist
# and named in the item's "sdists"; the image builds it from the same folder.
LAYOUTS = ("hf-cache", "plain", "wheelhouse")
SDIST_SUFFIXES = (".tar.gz", ".zip")
BUILT_FROM_KEYS = ("build_lock", "command", "commit", "repo")


class StoreError(RuntimeError):
    """A manifest, store or download problem that must stop the build."""


def store_root() -> Path:
    override = os.environ.get("ARTIFACT_STORE", "").strip()
    return Path(override).resolve() if override else DEFAULT_STORE


def load_manifest(path: Path = MANIFEST_PATH) -> dict[str, Any]:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StoreError(f"cannot read manifest {path}: {exc}") from exc
    problems = manifest_problems(manifest)
    if problems:
        raise StoreError("manifest invalid:\n  " + "\n  ".join(problems))
    return manifest


def is_iso_day(value: Any) -> bool:
    if not isinstance(value, str) or not ISO_DAY.match(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def canonical_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def url_file_name(url: str) -> str:
    """The file name a URL ends in, percent-decoded: the PyTorch index spells
    ``torch-2.7.0+cpu-...whl`` as ``torch-2.7.0%2Bcpu-...whl``."""

    return urllib.parse.unquote(urllib.parse.urlparse(url).path.rsplit("/", 1)[-1])


def sdist_name(filename: str) -> str | None:
    """The canonical project name of an sdist file name, None for anything else."""

    for suffix in SDIST_SUFFIXES:
        if filename.endswith(suffix):
            stem = filename[: -len(suffix)]
            return canonical_name(stem.rsplit("-", 1)[0]) if "-" in stem else None
    return None


def _safe_relative(value: Any) -> bool:
    if not isinstance(value, str) or not value or "\\" in value:
        return False
    path = PurePosixPath(value)
    return not path.is_absolute() and all(part not in ("", ".", "..") for part in path.parts)


def _relative_repo(value: Any) -> bool:
    """The repository a wheel is built from, relative to this one (``.`` for this one)."""

    if not isinstance(value, str) or not value or "\\" in value:
        return False
    path = PurePosixPath(value)
    return not path.is_absolute() and all(part not in ("", ".") for part in path.parts)


def built_from_problems(built_from: Any) -> list[str]:
    """Defects of a file entry's ``built_from``; empty means well-formed."""

    if not isinstance(built_from, dict) or sorted(built_from) != sorted(BUILT_FROM_KEYS):
        return [f"built_from must hold exactly {', '.join(BUILT_FROM_KEYS)}"]
    problems = []
    if not _relative_repo(built_from["repo"]):
        problems.append("built_from.repo must be a relative path to the repository it is built from")
    if not isinstance(built_from["commit"], str) or not HEX40.match(built_from["commit"]):
        problems.append("built_from.commit must be a 40-hex commit")
    for key in ("command", "build_lock"):
        if not _safe_relative(built_from[key]):
            problems.append(f"built_from.{key} must be a relative path without ..")
    return problems


def build_command(store: Path, item: dict[str, Any], entry: dict[str, Any]) -> str:
    """The command that rebuilds a ``built_from`` file into the store folder."""

    origin = entry["built_from"]
    return (
        f"(cd {REPO_ROOT / origin['repo']} && {origin['command']} --commit {origin['commit']}"
        f" --build-wheels {store / item['dir']} --build-lock {REPO_ROOT / origin['build_lock']}"
        f" --out {store / item['dir']}) - then check its sha256 against {entry['sha256']}"
    )


def manifest_problems(manifest: Any) -> list[str]:
    """Every structural defect of a manifest; empty means well-formed."""

    problems: list[str] = []
    if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA_VERSION:
        return [f"schema_version must be {SCHEMA_VERSION}"]
    items = manifest.get("items")
    if not isinstance(items, list) or not items:
        return ["items must be a non-empty list"]
    names: set[str] = set()
    dirs: list[str] = []
    contexts: dict[tuple[str, str], str] = {}
    for index, item in enumerate(items):
        label = f"items[{index}]"
        if not isinstance(item, dict):
            problems.append(f"{label}: not an object")
            continue
        name = item.get("name")
        label = f"item {name!r}"
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", name):
            problems.append(f"{label}: name must be lower-case kebab")
        elif name in names:
            problems.append(f"{label}: duplicate name")
        names.add(str(name))
        if not isinstance(item.get("source"), str) or not item["source"].startswith("https://"):
            problems.append(f"{label}: source must be an https URL")
        revision = item.get("revision")
        if not isinstance(revision, str) or not revision.strip():
            problems.append(f"{label}: revision missing")
        layout = item.get("layout")
        if layout not in LAYOUTS:
            problems.append(f"{label}: layout must be one of {LAYOUTS}")
        if layout == "hf-cache":
            if not isinstance(revision, str) or not HEX40.match(revision):
                problems.append(f"{label}: an hf-cache item pins a 40-hex commit")
            if not isinstance(item.get("ref"), str) or not item["ref"]:
                problems.append(f"{label}: an hf-cache item names the ref it answers")
        sdists: set[str] = set()
        if layout == "wheelhouse":
            if not is_iso_day(item.get("resolved")):
                problems.append(f"{label}: a wheelhouse item records the day its locks were resolved (resolved: YYYY-MM-DD)")
            listed = item.get("sdists", [])
            if not isinstance(listed, list) or not all(isinstance(n, str) and n for n in listed):
                problems.append(f"{label}: sdists must be a list of project names")
            else:
                sdists = {canonical_name(n) for n in listed}
            index_for = item.get("index_for", {})
            if not isinstance(index_for, dict) or not all(
                isinstance(url, str) and url.startswith("https://") for url in index_for.values()
            ):
                problems.append(f"{label}: index_for must map project names to https index URLs")
        if not _safe_relative(item.get("dir")):
            problems.append(f"{label}: dir must be a relative path inside the store")
        else:
            dirs.append(item["dir"])
        build_contexts = item.get("build_contexts")
        if not isinstance(build_contexts, dict) or not build_contexts:
            problems.append(f"{label}: build_contexts must map build targets to context names")
        else:
            for target, names_for_target in build_contexts.items():
                if not isinstance(names_for_target, list) or not names_for_target:
                    problems.append(f"{label}: build_contexts[{target!r}] must be a non-empty list")
                    continue
                for context in names_for_target:
                    key = (target, context)
                    if key in contexts:
                        problems.append(
                            f"{label}: context {context!r} of {target!r} also given by {contexts[key]!r}"
                        )
                    contexts[key] = str(name)
        files = item.get("files")
        if not isinstance(files, list) or not files:
            problems.append(f"{label}: files must be a non-empty list")
            continue
        seen: set[str] = set()
        for entry in files:
            if not isinstance(entry, dict):
                problems.append(f"{label}: file entry is not an object")
                continue
            path = entry.get("path")
            if not _safe_relative(path):
                problems.append(f"{label}: unsafe file path {path!r}")
            elif path in seen:
                problems.append(f"{label}: duplicate file path {path!r}")
            seen.add(str(path))
            if ("url" in entry) == ("built_from" in entry):
                problems.append(f"{label}: {path}: a file names exactly one of url and built_from")
            elif "built_from" in entry:
                problems += [f"{label}: {path}: {problem}" for problem in built_from_problems(entry["built_from"])]
                if layout != "wheelhouse" or "/" in str(path) or not str(path).endswith(".whl"):
                    problems.append(f"{label}: {path}: only a wheelhouse .whl can be built_from")
            elif not isinstance(entry.get("url"), str) or not entry["url"].startswith("https://"):
                problems.append(f"{label}: {path}: url must be https")
            elif layout == "wheelhouse" and (
                "/" in str(path)
                or not (str(path).endswith(".whl") or sdist_name(str(path)) in sdists)
                or url_file_name(entry["url"]) != path
            ):
                problems.append(
                    f"{label}: {path}: a wheelhouse file is a .whl (or the sdist of a project in sdists)"
                    " named as its url ends"
                )
            if not isinstance(entry.get("sha256"), str) or not HEX64.match(entry["sha256"]):
                problems.append(f"{label}: {path}: sha256 must be 64 lower-case hex")
            size = entry.get("size")
            if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
                problems.append(f"{label}: {path}: size must be a positive integer")
    for first in dirs:
        for second in dirs:
            if first != second and (second + "/").startswith(first + "/"):
                problems.append(f"dir {second!r} lies inside dir {first!r}")
    return problems


def file_destination(store: Path, item: dict[str, Any], entry: dict[str, Any]) -> Path:
    base = store / item["dir"]
    if item["layout"] == "hf-cache":
        return base / "snapshots" / item["revision"] / entry["path"]
    return base / entry["path"]


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


class State:
    """Remembers (size, mtime_ns) of verified files so a run does not re-hash 11 GB.

    Writing it is best effort: the build daemon's account may read the store
    without owning it, and a missing state only costs one more hash.
    """

    def __init__(self, store: Path) -> None:
        self.store = store
        self.path = store / STATE_NAME
        try:
            self.data: dict[str, list] = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        self.dirty = False

    def _key(self, path: Path) -> str:
        # Relative: two build environments mount the checkout
        # under different absolute paths and must share one state.
        return path.relative_to(self.store).as_posix()

    def trusted(self, path: Path, sha256: str) -> bool:
        record = self.data.get(self._key(path))
        if not record:
            return False
        stat = path.stat()
        return record == [stat.st_size, stat.st_mtime_ns, sha256]

    def remember(self, path: Path, sha256: str) -> None:
        stat = path.stat()
        self.data[self._key(path)] = [stat.st_size, stat.st_mtime_ns, sha256]
        self.dirty = True

    def save(self) -> None:
        if not self.dirty:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass


def _request(url: str, offset: int = 0) -> urllib.request.Request:
    request = urllib.request.Request(url, headers={"User-Agent": "artifact-store/1"})
    host = urllib.parse.urlparse(url).hostname or ""
    token = os.environ.get("HF_TOKEN", "").strip()
    if token and (host == "huggingface.co" or host.endswith(".huggingface.co")):
        request.add_header("Authorization", f"Bearer {token}")
    if offset:
        request.add_header("Range", f"bytes={offset}-")
    return request


def download(url: str, target: Path, size: int, sha256: str, opener=urllib.request.urlopen) -> None:
    """Download into ``<target>.part`` (resuming a previous part), verify, then rename."""

    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    offset = part.stat().st_size if part.exists() else 0
    if offset > size:
        part.unlink()
        offset = 0
    if offset < size:
        try:
            response = opener(_request(url, offset), timeout=TIMEOUT_S)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and offset:
                part.unlink()
                return download(url, target, size, sha256, opener)
            raise StoreError(f"download failed ({exc.code}): {url}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise StoreError(f"download failed: {url}: {exc}") from exc
        with response:
            resumed = offset and getattr(response, "status", 200) == 206
            mode = "ab" if resumed else "wb"
            written = offset if resumed else 0
            with part.open(mode) as handle:
                for chunk in iter(lambda: response.read(CHUNK), b""):
                    written += len(chunk)
                    if written > size:
                        raise StoreError(f"{url} delivers more than the pinned {size} bytes")
                    handle.write(chunk)
    actual_size = part.stat().st_size
    if actual_size != size:
        raise StoreError(f"{target.name}: size {actual_size} != pinned {size} (re-run to resume)")
    actual = sha256_of(part)
    if actual != sha256:
        part.unlink()
        raise StoreError(f"{target.name}: sha256 {actual} != pinned {sha256} - source changed")
    os.replace(part, target)


def select_items(manifest: dict[str, Any], names: Iterable[str] = (), targets: Iterable[str] = ()) -> list[dict[str, Any]]:
    names, targets = list(names), list(targets)
    items = manifest["items"]
    if not names and not targets:
        return items
    known = {item["name"] for item in items}
    unknown = [name for name in names if name not in known]
    if unknown:
        raise StoreError(f"unknown item(s): {', '.join(unknown)}")
    chosen = [
        item for item in items
        if item["name"] in names or any(target in item["build_contexts"] for target in targets)
    ]
    for target in targets:
        if not any(target in item["build_contexts"] for item in items):
            raise StoreError(f"no manifest item feeds build target {target!r}")
    return chosen


def ensure(items: list[dict[str, Any]], store: Path, full_verify: bool = False, log=print, opener=urllib.request.urlopen) -> None:
    """Make every file of ``items`` present and verified; download only what is missing.

    A missing ``built_from`` file does not stop the loop: its build command reads
    the build tools (setuptools, wheel) from this same folder with --no-index, and
    they may sort after it. Every url file is fetched first; then one error names
    each file still to build with its command."""

    state = State(store)
    unbuilt: list[str] = []
    try:
        for item in items:
            for entry in item["files"]:
                target = file_destination(store, item, entry)
                if target.is_file():
                    if not full_verify and state.trusted(target, entry["sha256"]):
                        continue
                    actual = sha256_of(target)
                    if actual != entry["sha256"]:
                        raise StoreError(
                            f"{target}: present but sha256 {actual} != pinned {entry['sha256']}. "
                            "Delete the file and re-run; it is never overwritten silently."
                        )
                    state.remember(target, entry["sha256"])
                    continue
                if "built_from" in entry:
                    unbuilt.append(f"{target}: build it with " + build_command(store, item, entry))
                    continue
                log(f"[artifact-store] fetching {item['name']}: {entry['path']} ({entry['size']:,} bytes)")
                download(entry["url"], target, entry["size"], entry["sha256"], opener)
                state.remember(target, entry["sha256"])
            if item["layout"] == "hf-cache":
                ref = store / item["dir"] / "refs" / item["ref"]
                ref.parent.mkdir(parents=True, exist_ok=True)
                # No trailing newline: huggingface_hub reads the commit with a bare read().
                if not ref.is_file() or ref.read_text(encoding="utf-8") != item["revision"]:
                    ref.write_text(item["revision"], encoding="utf-8")
    finally:
        state.save()
    if unbuilt:
        raise StoreError(
            f"{len(unbuilt)} file(s) missing that are built, never downloaded; every other file is"
            " present and verified:\n  " + "\n  ".join(unbuilt)
        )


def contexts_for(manifest: dict[str, Any], target: str, store: Path) -> list[tuple[str, Path]]:
    pairs = []
    for item in select_items(manifest, targets=[target]):
        for context in item["build_contexts"][target]:
            pairs.append((context, store / item["dir"]))
    return pairs


def _hf_tree(repo: str, revision: str) -> list[dict[str, Any]]:
    """Every file of a repo at a commit; the listing is paged via a Link header."""

    url: str | None = f"https://huggingface.co/api/models/{repo}/tree/{revision}?recursive=true"
    entries: list[dict[str, Any]] = []
    while url:
        with urllib.request.urlopen(_request(url), timeout=TIMEOUT_S) as response:
            entries.extend(entry for entry in json.load(response) if entry.get("type") == "file")
            link = response.headers.get("Link", "")
        match = re.search(r'<([^>]+)>;\s*rel="next"', link)
        url = match.group(1) if match else None
    return entries


def pin_hf(args: argparse.Namespace) -> None:
    """Add or replace one Hugging Face item in the manifest at a fixed commit.

    LFS files carry their sha256 in the tree listing; plain git files are
    downloaded once to a temporary file and hashed.
    """

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8")) if MANIFEST_PATH.exists() else {
        "schema_version": SCHEMA_VERSION, "items": []}
    if not HEX40.match(args.revision):
        raise StoreError("--revision must be a 40-hex commit, never a branch")
    tree = _hf_tree(args.repo, args.revision)
    wanted = []
    for entry in tree:
        path = entry["path"]
        if args.include and not any(fnmatch.fnmatch(path, pattern) for pattern in args.include):
            continue
        if args.no_lfs and entry.get("lfs"):
            continue
        wanted.append(entry)
    missing = [pattern for pattern in args.include if "*" not in pattern and pattern not in {e["path"] for e in wanted}]
    if missing:
        raise StoreError(f"not in {args.repo}@{args.revision}: {', '.join(missing)}")
    files = []
    for entry in sorted(wanted, key=lambda e: e["path"]):
        url = f"https://huggingface.co/{args.repo}/resolve/{args.revision}/{urllib.parse.quote(entry['path'])}"
        lfs = entry.get("lfs")
        if lfs:
            sha256, size = lfs["oid"], int(lfs["size"])
        else:
            with tempfile.TemporaryDirectory() as tmp:
                probe = Path(tmp) / "probe"
                with urllib.request.urlopen(_request(url), timeout=TIMEOUT_S) as response:
                    probe.write_bytes(response.read())
                sha256, size = sha256_of(probe), probe.stat().st_size
        store_path = PurePosixPath(entry["path"]).name if args.flatten else entry["path"]
        files.append({"path": store_path, "url": url, "sha256": sha256, "size": size})
    item = {
        "name": args.name,
        "source": f"https://huggingface.co/{args.repo}",
        "revision": args.revision,
        "layout": args.layout,
        "dir": args.dir,
        "build_contexts": json.loads(args.build_contexts),
        "files": files,
    }
    if args.layout == "hf-cache":
        item["ref"] = args.ref
    items = [existing for existing in manifest["items"] if existing["name"] != args.name]
    items.append(item)
    manifest["items"] = sorted(items, key=lambda i: i["name"])
    problems = manifest_problems(manifest)
    if problems:
        raise StoreError("pinned manifest invalid:\n  " + "\n  ".join(problems))
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    total = sum(f["size"] for f in files)
    print(f"[artifact-store] pinned {args.name}: {len(files)} files, {total:,} bytes")


def manylinux_platforms(glibc: str, arch: str = "x86_64") -> list[str]:
    """Every platform tag a glibc of version ``glibc`` runs, as pip --platform wants
    them: pip does not widen an explicit manylinux_2_36 to the older tags itself."""

    major, minor = (int(part) for part in glibc.split("."))
    if major != 2 or minor < 17:
        raise StoreError(f"glibc {glibc}: expected 2.17 or newer")
    tags = [f"manylinux_2_{m}_{arch}" for m in range(minor, 4, -1)]
    return tags + [f"manylinux2014_{arch}", f"manylinux2010_{arch}", f"manylinux1_{arch}"]


def image_environment(python: str) -> dict[str, str]:
    """PEP 508 marker values of a CPython ``python`` on Linux x86_64 - the image."""

    return {
        "implementation_name": "cpython",
        "platform_python_implementation": "CPython",
        "sys_platform": "linux",
        "platform_system": "Linux",
        "platform_machine": "x86_64",
        "os_name": "posix",
        "python_version": python,
        "python_full_version": f"{python}.0",
    }


def lock_for_image(text: str, python: str) -> str:
    """The lock's entries that apply to the image, markers evaluated and dropped.

    pip evaluates markers against the interpreter RUNNING it, whatever
    --python-version says: a universal lock that forks a release at 3.11 made
    pip pick the 3.11 release for a 3.10 image (annotated-doc 0.0.7, measured).
    """

    from pip._vendor.packaging.markers import Marker

    environment = image_environment(python)
    kept, current = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#") or (not current and not line):
            continue
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        entry, current = (current + line).strip(), ""
        requirement, _, rest = entry.partition(" --hash=")
        hashes = " --hash=" + rest if rest else ""
        spec, _, marker = requirement.partition(";")
        if marker.strip() and not Marker(marker.strip()).evaluate(environment):
            continue
        kept.append(spec.strip() + hashes)
    return "\n".join(kept) + "\n"


def resolve_day(manifest: dict[str, Any], name: str, given: str | None) -> str:
    """The day a wheelhouse's locks were last compiled with ``--upgrade``.

    tests/test_python_locks.py turns red six months after it. A recompile
    without ``--upgrade`` keeps every existing pin, so it keeps the recorded day.
    """

    if given is not None:
        return given
    for item in manifest.get("items", []):
        if item.get("name") == name and is_iso_day(item.get("resolved")):
            return item["resolved"]
    raise StoreError(f"{name}: no resolve day recorded - run its lock script with --upgrade")


def parse_index_for(values: Iterable[str]) -> dict[str, str]:
    """``name=https-url`` pairs: the projects that come from an index other than PyPI."""

    index_for: dict[str, str] = {}
    for value in values:
        name, sep, url = value.partition("=")
        if not sep or not name.strip() or not url.startswith("https://"):
            raise StoreError(f"--index-for {value!r}: expected <project>=https://<index>")
        index_for[canonical_name(name.strip())] = url.rstrip("/")
    return index_for


def split_by_index(lock_text: str, index_for: dict[str, str]) -> dict[str | None, str]:
    """A filtered lock split into one lock per index (None: PyPI).

    Each project is asked of ONE index only: given both, pip may report any
    index's copy of a file, and uv's default first-index strategy took
    requests 2.28.1, urllib3 1.26.13 and certifi 2022.12.7 from the PyTorch
    mirror (measured) - so the PyTorch index serves just the projects named.
    """

    groups: dict[str | None, list[str]] = {}
    for line in lock_text.splitlines():
        if not line.strip():
            continue
        name = canonical_name(re.split(r"[=<>!~;\s\[]", line.strip(), maxsplit=1)[0])
        groups.setdefault(index_for.get(name), []).append(line)
    return {index: "\n".join(lines) + "\n" for index, lines in groups.items()}


LOCK_HASH = re.compile(r"--hash=sha256:([0-9a-f]{64})")
# pip before 25.3 downloads every picked file in full at the end of a dry run,
# PEP 658 metadata or not (measured on the 185 MB torch 2.7.0+cpu wheel: 24.0,
# 24.3.1, 25.0.1, 25.1.1 and 25.2 fetched it, 25.3, 26.0 and 26.3 read 0,5 MB).
METADATA_ONLY_PIP = (25, 3)
PIP_WHEEL = re.compile(r"pip-(\d+)\.(\d+)(?:\.\d+)*-py3-none-any\.whl")


def _release(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version)[:2])


def pip_command(manifest: dict[str, Any], store: Path, own: str | None = None, log=print) -> list[str]:
    """How report_files runs pip: the running interpreter's own pip where its dry
    run reads metadata only, else the newest such pip wheel a wheelhouse of the
    store holds, its sha256 checked against the manifest (pip runs from its wheel)."""

    if own is None:
        try:
            import pip

            own = pip.__version__
        except ImportError:
            own = "0"
    if _release(own) >= METADATA_ONLY_PIP:
        return [sys.executable, "-m", "pip"]
    found: list[tuple[tuple[int, ...], Path]] = []
    for item in manifest.get("items", []):
        if item.get("layout") != "wheelhouse":
            continue
        for entry in item["files"]:
            match = PIP_WHEEL.fullmatch(entry["path"])
            wheel = file_destination(store, item, entry)
            if not match or _release(f"{match[1]}.{match[2]}") < METADATA_ONLY_PIP or not wheel.is_file():
                continue
            if sha256_of(wheel) == entry["sha256"]:
                found.append((_release(f"{match[1]}.{match[2]}"), wheel))
    if not found:
        log(f"[artifact-store] pip {own} downloads every picked file during its dry run and the store holds no"
            f" pip >= {'.'.join(map(str, METADATA_ONLY_PIP))}: each file crosses the network twice")
        return [sys.executable, "-m", "pip"]
    _release_found, wheel = max(found)
    log(f"[artifact-store] pip {own} downloads every picked file during its dry run; picking with {wheel.name}")
    return [sys.executable, str(wheel / "pip")]


def lock_hashes(lock_text: str) -> tuple[list[str], dict[str, set[str]]]:
    """A filtered lock's requirements without their hashes, and canonical
    name -> the sha256 set the lock allows for it."""

    requirements: list[str] = []
    hashes: dict[str, set[str]] = {}
    for line in lock_text.splitlines():
        if not line.strip():
            continue
        requirement = line.partition(" --hash=")[0].strip()
        name = canonical_name(re.split(r"[=<>!~;\s\[]", requirement, maxsplit=1)[0])
        allowed = set(LOCK_HASH.findall(line))
        if not allowed:
            raise StoreError(f"{requirement}: the lock names no sha256 for it")
        requirements.append(requirement)
        hashes.setdefault(name, set()).update(allowed)
    return requirements, hashes


def report_files(
    lock: Path, python: str, glibc: str, index: str | None, sdists: Iterable[str], runner=subprocess.run,
    pip: list[str] | None = None,
) -> list[dict[str, str]]:
    """The file pip picks for every entry of a (filtered) lock on the image's
    interpreter, with its URL and sha256 - from ``pip install --dry-run --report``.

    pip gets the requirements WITHOUT their hashes: any ``--hash`` turns on its
    hash-checking mode, which disables metadata-only fetching and downloads every
    file in full (measured: 4,80 GB into ~/.cache/pip for the Chatterbox pins,
    then fetched again into the store). Without them pip reads each file's PEP
    658 metadata only (PyPI and download.pytorch.org both serve it), and the
    sha256 it reports is checked against the lock's hashes here; the store
    download then verifies the bytes. ``pip`` is how to run it (pip_command)."""

    requirements, allowed = lock_hashes(lock.read_text(encoding="utf-8"))
    major, minor = python.split(".")
    abi = f"cp{major}{minor}"
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "report.json"
        bare = Path(tmp) / "requirements.txt"
        bare.write_text("\n".join(requirements) + "\n", encoding="utf-8")
        command = [
            *(pip or [sys.executable, "-m", "pip"]), "install", "--dry-run", "--ignore-installed", "--quiet",
            "--no-deps", "--no-cache-dir", "--only-binary=:all:",
            *(arg for name in sorted(sdists) for arg in ("--no-binary", name)),
            "--report", str(report),
            "--python-version", python, "--implementation", "cp",
            "--abi", abi, "--abi", "abi3", "--abi", "none",
            *(arg for platform in manylinux_platforms(glibc) for arg in ("--platform", platform)),
            *(["--index-url", index] if index else []),
            "-r", str(bare),
        ]
        if runner(command, check=False).returncode != 0:
            raise StoreError(f"pip could not pick the files of {lock.name} ({index or 'PyPI'})")
        installs = json.loads(report.read_text(encoding="utf-8"))["install"]
    files = []
    reported: set[str] = set()
    for install in installs:
        name = canonical_name(install["metadata"]["name"])
        info = install["download_info"]
        sha256 = info.get("archive_info", {}).get("hashes", {}).get("sha256")
        if not sha256 or not info["url"].startswith("https://"):
            raise StoreError(f"{name}: pip reports no https file with a sha256")
        if sha256 not in allowed.get(name, set()):
            raise StoreError(f"{url_file_name(info['url'])}: pip picked a file whose sha256 the lock does not list")
        reported.add(name)
        files.append({"path": url_file_name(info["url"]), "url": info["url"], "sha256": sha256})
    if reported != set(allowed):
        raise StoreError(
            f"pip's report for {lock.name} misses {sorted(set(allowed) - reported)}"
            f" and adds {sorted(reported - set(allowed))}"
        )
    return files


def content_length(url: str, opener=urllib.request.urlopen) -> int:
    request = _request(url)
    request.method = "HEAD"
    try:
        with opener(request, timeout=TIMEOUT_S) as response:
            length = response.headers.get("Content-Length")
    except (urllib.error.URLError, OSError) as exc:
        raise StoreError(f"cannot ask the size of {url}: {exc}") from exc
    if not length or not length.isdigit() or int(length) <= 0:
        raise StoreError(f"{url}: the server names no size")
    return int(length)


def stale_wheelhouse_files(manifest: dict[str, Any], item: dict[str, Any], directory: Path) -> list[Path]:
    """Wheels and sdists in a wheelhouse folder that no item of the manifest
    names: a re-pin that replaces a release leaves the old file behind
    (measured: ml-dtypes 0.4.1, onnx 1.19.0, pandas 2.3.3 in both Chatterbox
    wheelhouses), and the folder is the build context the image mounts whole."""

    listed = {
        entry["path"] for other in manifest["items"] if other.get("dir") == item["dir"] for entry in other["files"]
    }
    return sorted(
        path for path in directory.iterdir()
        if path.is_file() and path.name not in listed
        and (path.name.endswith(".whl") or sdist_name(path.name) is not None)
    )


WHEEL_NAME = re.compile(r"^([A-Za-z0-9_.]+)-([^-]+)-[^-]+-[^-]+-[^-]+\.whl$")
BUILD_COMMAND = "tools/build-wheel.sh"


def parse_built(values: Iterable[str]) -> dict[str, tuple[Path, str]]:
    """``<project>=<wheel path>@<commit>`` pairs: wheels we build ourselves."""

    built: dict[str, tuple[Path, str]] = {}
    for value in values:
        name, sep, rest = value.partition("=")
        wheel, at, commit = rest.rpartition("@")
        if not sep or not at or not name.strip() or not wheel or not HEX40.match(commit):
            raise StoreError(f"--built {value!r}: expected <project>=<wheel path>@<40-hex commit>")
        built[canonical_name(name.strip())] = (Path(wheel), commit)
    return built


def split_built(lock_text: str, built: Iterable[str]) -> tuple[str, dict[str, tuple[str, set[str]]]]:
    """A filtered lock without the entries of our own wheels, and for each of
    them the version it pins with the sha256 set it allows - pip's index knows
    no file of ours, so these never reach report_files."""

    names = set(built)
    kept: list[str] = []
    own: dict[str, tuple[str, set[str]]] = {}
    for line in lock_text.splitlines():
        if not line.strip():
            continue
        requirement = line.partition(" --hash=")[0].strip()
        name = canonical_name(re.split(r"[=<>!~;\s\[]", requirement, maxsplit=1)[0])
        if name not in names:
            kept.append(line)
            continue
        version = requirement.partition("==")[2].strip()
        if not version:
            raise StoreError(f"{requirement}: a built wheel must be pinned with ==")
        own[name] = (version, set(LOCK_HASH.findall(line)))
    return "\n".join(kept) + "\n", own


def built_entry(
    name: str, wheel: Path, commit: str, pin: tuple[str, set[str]], target_dir: Path, repo: Path, build_lock: Path,
) -> dict[str, Any]:
    """Copy one built wheel into the wheelhouse and describe it: its sha256 must
    be one the lock allows, its file name the pinned project and version."""

    match = WHEEL_NAME.match(wheel.name)
    version, allowed = pin
    if not match or canonical_name(match.group(1)) != name or match.group(2) != version:
        raise StoreError(f"--built {name}: {wheel.name} is not the {name}=={version} wheel the lock pins")
    if not wheel.is_file():
        raise StoreError(f"--built {name}: {wheel} does not exist")
    sha256 = sha256_of(wheel)
    if sha256 not in allowed:
        raise StoreError(f"--built {name}: {wheel.name} has sha256 {sha256}, which the lock does not list")
    destination = target_dir / wheel.name
    if destination.is_file() and sha256_of(destination) != sha256:
        raise StoreError(
            f"{destination}: present with another sha256 under the same version - the package inputs"
            f" or the build lock changed. A package change needs a new version in {repo} first; after"
            " a build-lock change alone, delete the stored wheel and re-run"
        )
    if not destination.is_file():
        shutil.copyfile(wheel, destination)
    return {
        "path": wheel.name,
        "built_from": {
            "repo": os.path.relpath(repo.resolve(), REPO_ROOT),
            "commit": commit,
            "command": BUILD_COMMAND,
            "build_lock": os.path.relpath(build_lock.resolve(), REPO_ROOT),
        },
        "sha256": sha256,
        "size": destination.stat().st_size,
    }


def pin_wheels(args: argparse.Namespace, store: Path) -> None:
    """Pin and store one file per locked package for the image's interpreter.

    pip picks the files (it alone knows the tag rules) and its report names the
    URL of that exact file on its index; report_files checks each against the
    lock's hashes. Binary wheels only, except the projects given with
    ``--sdist``: they ship no wheel, and the image builds them with the build
    backend its locks carry. An ``--sdist`` the locks pin no sdist of is refused.
    Files of releases the new pins replaced leave the folder. A project given
    with ``--built`` is our own wheel: it is taken from that file (its sha256 one
    the lock allows) and recorded with ``built_from`` instead of a URL.
    """

    current = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    resolved = resolve_day(current, args.name, args.resolved)
    index_for = parse_index_for(getattr(args, "index_for", []) or [])
    sdists = sorted({canonical_name(name) for name in getattr(args, "sdist", []) or []})
    major, minor = args.python.split(".")
    abi = f"cp{major}{minor}"
    target_dir = store / args.dir
    built = parse_built(getattr(args, "built", []) or [])
    built_lock = getattr(args, "built_lock", None)
    built_repo = getattr(args, "built_repo", None)
    if built and (not built_lock or not built_repo):
        raise StoreError("--built needs --built-lock (the build lock it was built with) and --built-repo")
    if built and Path(built_lock).resolve() not in {Path(lock).resolve() for lock in args.lock}:
        raise StoreError(f"--built-lock {built_lock} must also be given with --lock: its tools go into the folder")
    own_pins: dict[str, tuple[str, set[str]]] = {}
    picked: dict[str, dict[str, Any]] = {}
    pip = pip_command(current, store)
    with tempfile.TemporaryDirectory() as locks:
        for index, lock in enumerate(args.lock):
            filtered, own = split_built(lock_for_image(Path(lock).read_text(encoding="utf-8"), args.python), built)
            for name, pin in own.items():
                if own_pins.setdefault(name, pin) != pin:
                    raise StoreError(f"--built {name}: two locks pin it differently")
            for group, (source, text) in enumerate(split_by_index(filtered, index_for).items()):
                part = Path(locks) / f"{index}-{group}.txt"
                part.write_text(text, encoding="utf-8")
                for entry in report_files(part, args.python, args.glibc, source, sdists, pip=pip):
                    known = picked.get(entry["path"])
                    if known and known["sha256"] != entry["sha256"]:
                        raise StoreError(f"{entry['path']}: two locks pin different files under one name")
                    picked[entry["path"]] = entry
    stray = sorted(
        path for path in picked if not path.endswith(".whl") and sdist_name(path) not in sdists
    )
    if stray:
        raise StoreError(f"not a wheel and not given with --sdist: {', '.join(stray)}")
    unused = sorted(set(sdists) - {sdist_name(path) for path in picked})
    if unused:
        raise StoreError(f"--sdist {', '.join(unused)}: the locks pin no sdist of it - drop the option")
    unpinned = sorted(set(built) - set(own_pins))
    if unpinned:
        raise StoreError(f"--built {', '.join(unpinned)}: no lock pins it")
    target_dir.mkdir(parents=True, exist_ok=True)
    state = State(store)
    files: dict[str, dict[str, Any]] = {}
    try:
        for name, (wheel, commit) in sorted(built.items()):
            entry = built_entry(name, wheel, commit, own_pins[name], target_dir, Path(built_repo), Path(built_lock))
            state.remember(target_dir / entry["path"], entry["sha256"])
            files[entry["path"]] = entry
        for path, entry in sorted(picked.items()):
            destination = target_dir / path
            if destination.is_file():
                if sha256_of(destination) != entry["sha256"]:
                    raise StoreError(f"{destination}: present with another sha256; delete it and re-run")
                size = destination.stat().st_size
            else:
                size = content_length(entry["url"])
                print(f"[artifact-store] fetching {args.name}: {path} ({size:,} bytes)")
                download(entry["url"], destination, size, entry["sha256"])
            state.remember(destination, entry["sha256"])
            files[path] = {"path": path, "url": entry["url"], "sha256": entry["sha256"], "size": size}
    finally:
        state.save()
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    item = {
        "name": args.name,
        "source": "https://pypi.org/simple",
        "revision": f"{abi}-manylinux_{args.glibc.replace('.', '_')}_x86_64",
        "layout": "wheelhouse",
        "dir": args.dir,
        # Relative to this repository, so the record holds no checkout path.
        "locks": [os.path.relpath(Path(lock).resolve(), REPO_ROOT) for lock in args.lock],
        "python": args.python,
        "glibc": args.glibc,
        "resolved": resolved,
        "build_contexts": {target: [args.context] for target in args.target},
        "files": [files[name] for name in sorted(files)],
    }
    if index_for:
        item["index_for"] = dict(sorted(index_for.items()))
    if sdists:
        item["sdists"] = sdists
    items = [existing for existing in manifest["items"] if existing["name"] != args.name]
    items.append(item)
    manifest["items"] = sorted(items, key=lambda i: i["name"])
    problems = manifest_problems(manifest)
    if problems:
        raise StoreError("pinned manifest invalid:\n  " + "\n  ".join(problems))
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    for stale in stale_wheelhouse_files(manifest, item, target_dir):
        stale.unlink()
        print(f"[artifact-store] removed from {args.name}: {stale.name} (no pin names it any more)")
    total = sum(f["size"] for f in files.values())
    print(f"[artifact-store] pinned {args.name}: {len(files)} files, {total:,} bytes")


def _day_argument(value: str) -> str:
    if not is_iso_day(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a YYYY-MM-DD day")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("ensure", "verify", "status"):
        p = sub.add_parser(command)
        p.add_argument("--item", action="append", default=[])
        p.add_argument("--target", action="append", default=[])
    p = sub.add_parser("contexts", help="ensure a build target's items, print name=path lines")
    p.add_argument("target")
    p = sub.add_parser("pin-hf", help="add or replace a Hugging Face item at a commit")
    p.add_argument("--name", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--revision", required=True)
    p.add_argument("--dir", required=True)
    p.add_argument("--layout", choices=LAYOUTS, required=True)
    p.add_argument("--ref", default="main")
    p.add_argument("--build-contexts", required=True, help='JSON, e.g. {"whisper-gpu": ["whisper-model"]}')
    p.add_argument("--include", action="append", default=[], help="path or glob; repeatable")
    p.add_argument("--no-lfs", action="store_true", help="skip LFS (weight) files")
    p.add_argument("--flatten", action="store_true", help="store files by basename")
    p = sub.add_parser("pin-wheels", help="pin and store one file per package of the given locks")
    p.add_argument("--name", required=True)
    p.add_argument("--dir", required=True)
    p.add_argument("--target", action="append", required=True, help="an engine target that mounts the wheelhouse; repeatable")
    p.add_argument("--context", required=True, help="the named build context it mounts")
    p.add_argument("--lock", action="append", required=True, help="lock file, relative to the working directory; repeatable")
    p.add_argument("--python", required=True, help="the image's interpreter, e.g. 3.11")
    p.add_argument("--glibc", required=True, help="the oldest glibc the wheels must run on, e.g. 2.36")
    p.add_argument(
        "--index-for", action="append", default=[],
        help="<project>=<index url>: take that project from this index instead of PyPI; repeatable",
    )
    p.add_argument("--sdist", action="append", default=[], help="a project that ships no wheel; repeatable")
    p.add_argument(
        "--resolved", type=_day_argument, default=None,
        help="the day the locks were compiled with --upgrade (YYYY-MM-DD); omitted keeps the recorded day",
    )
    p.add_argument(
        "--built", action="append", default=[],
        help="<project>=<wheel path>@<commit>: our own wheel, recorded with built_from; repeatable",
    )
    p.add_argument("--built-lock", default=None, help="the build lock the --built wheels were built with")
    p.add_argument("--built-repo", default=None, help="the repository the --built wheels come from")
    args = parser.parse_args(argv)

    try:
        if args.command == "pin-hf":
            pin_hf(args)
            return 0
        if args.command == "pin-wheels":
            pin_wheels(args, store_root())
            return 0
        manifest = load_manifest()
        store = store_root()
        if args.command == "contexts":
            ensure(select_items(manifest, targets=[args.target]), store, log=lambda m: print(m, file=sys.stderr))
            for name, path in contexts_for(manifest, args.target, store):
                print(f"{name}={path}")
            return 0
        items = select_items(manifest, args.item, args.target)
        if args.command == "status":
            for item in items:
                present = [e for e in item["files"] if file_destination(store, item, e).is_file()]
                size = sum(e["size"] for e in item["files"])
                print(f"{item['name']:<28} {len(present):>3}/{len(item['files']):<3} files  {size / 1e9:6.2f} GB  {item['dir']}")
            return 0
        ensure(items, store, full_verify=args.command == "verify")
        print(f"[artifact-store] {len(items)} item(s) present and verified in {store}")
        return 0
    except StoreError as exc:
        print(f"[artifact-store] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
