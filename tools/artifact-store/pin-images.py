#!/usr/bin/env python3
"""Base and tool images of every Dockerfile in this repository, pinned by registry digest.

Every image reference a build pulls - each ``FROM``, each ``--from=<image>`` of a
COPY or RUN mount, the ``# syntax=`` frontend - is written ``name:tag@sha256:<index
digest>``: Docker resolves the digest and ignores the tag, the tag stays for the
reader (a Dockerfile has no trailing comments). ``base-images.json`` records each
``name:tag`` with its digest and the day all were last re-resolved; the gate
tests/test_base_image_pins.py holds the Dockerfiles to it and turns red six months
after that day.

  pin-images.py check              offline: every reference pinned and recorded
  pin-images.py pin                resolve what is unpinned or unrecorded, rewrite
  pin-images.py pin --refresh      re-resolve every tag (the six-month re-pin)

Digests come from the registry (``/v2/<repo>/manifests/<tag>``, anonymous token),
never from memory: the manifest body is fetched and its sha256 must equal the
digest the registry names. Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any, Callable, Iterable

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
RECORD_PATH = HERE / "base-images.json"
SCHEMA_VERSION = 1
TIMEOUT_S = 60

PRUNE = {".git", "node_modules", "artifact-store", "__pycache__", "graphify-out", "dist", "venv"}
ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SYNTAX = re.compile(r"^#\s*syntax\s*=\s*(\S+)\s*$", re.I)
_FROM = re.compile(r"^(\s*FROM\s+(?:--\S+\s+)*)(\S+)(.*)$", re.I)
_MOUNT = re.compile(r"--mount=(\S+)")
_HEREDOC = re.compile(r"<<(-?)[\'\"]?([A-Za-z_][A-Za-z0-9_]*)[\'\"]?")
_AS = re.compile(r"\bAS\s+(\S+)", re.I)
_FROM_FLAG = re.compile(r"--from=(\S+?)(?=[\s,]|$)")


class PinError(RuntimeError):
    """A reference, record or registry answer that must stop the pin."""


def dockerfile_roots() -> list[tuple[str, Path]]:
    """The roots whose Dockerfiles are scanned: this repository only."""

    return [("repo", REPO_ROOT)]


def is_dockerfile(name: str) -> bool:
    return name == "Dockerfile" or name.startswith("Dockerfile.") or name.endswith(".Dockerfile")


def find_dockerfiles(root: Path) -> list[Path]:
    found: list[Path] = []
    if not root.is_dir():
        return found
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in PRUNE and not d.startswith(".venv"))
        found.extend(Path(current) / f for f in sorted(files) if is_dockerfile(f) and not f.endswith(".py"))
    return found


def image_references(text: str) -> list[tuple[int, str]]:
    """(line index, reference) of every image the Dockerfile pulls.

    Stage names (``FROM x AS name``) and ``scratch`` are not images. Read per
    instruction: a continuation line or a heredoc body is never taken for a new
    ``FROM`` (a ``from backend import ...`` inside ``python -c`` is Python), but a
    ``--from=`` or a mount's ``from=`` on a continuation line still counts.
    """

    stages: set[str] = set()
    refs: list[tuple[int, str]] = []
    instruction = ""
    continuing = False
    heredocs: list[str] = []
    for index, line in enumerate(text.splitlines()):
        if heredocs:
            if line.strip() == heredocs[0]:
                heredocs.pop(0)
            continue
        if not continuing:
            syntax = _SYNTAX.match(line)
            if syntax and index == 0:
                refs.append((index, syntax.group(1)))
                continue
            if line.lstrip().startswith("#") or not line.strip():
                continue
            instruction = line.split(None, 1)[0].upper()
            match = _FROM.match(line) if instruction == "FROM" else None
            if match:
                base = match.group(2)
                if base.lower() != "scratch" and base not in stages:
                    refs.append((index, base))
                alias = _AS.search(match.group(3))
                if alias:
                    stages.add(alias.group(1))
        elif line.lstrip().startswith("#"):
            continue
        if instruction in ("COPY", "ADD", "RUN"):
            origins = _FROM_FLAG.findall(line)
            for mount in _MOUNT.findall(line):
                origins += [v for k, _, v in (o.partition("=") for o in mount.split(",")) if k == "from"]
            for origin in origins:
                if origin not in stages and not origin.isdigit():
                    refs.append((index, origin))
        heredocs.extend(m.group(2) for m in _HEREDOC.finditer(line))
        continuing = line.rstrip().endswith("\\")
    return refs


def split_reference(ref: str) -> tuple[str, str | None, str | None]:
    """``name[:tag][@digest]`` -> (name, tag, digest). A registry port is not a tag."""

    name, _, digest = ref.partition("@")
    tag = None
    last = name.rsplit("/", 1)[-1]
    if ":" in last:
        name, tag = name.rsplit(":", 1)
    return name, tag, digest or None


def registry_repository(name: str) -> tuple[str, str]:
    """Image name -> (registry host, repository path) as the v2 API wants them."""

    first, _, rest = name.partition("/")
    if first in ("docker.io", "index.docker.io") and rest:
        name = rest
    elif rest and ("." in first or ":" in first or first == "localhost"):
        return first, rest
    if "/" not in name:
        name = f"library/{name}"
    return "registry-1.docker.io", name


def _challenge(header: str) -> dict[str, str]:
    scheme, _, params = header.partition(" ")
    if scheme.lower() != "bearer":
        raise PinError(f"registry asks for {scheme} authentication; only anonymous bearer tokens are supported")
    return dict(re.findall(r'(\w+)="([^"]*)"', params))


def _open(request: urllib.request.Request, opener: Callable) -> tuple[bytes, Any]:
    response = opener(request, timeout=TIMEOUT_S)
    with response:
        return response.read(), response.headers


def resolve_digest(ref: str, opener: Callable = urllib.request.urlopen) -> str:
    """The digest the registry serves for ``name:tag`` today, checked against its body."""

    name, tag, _digest = split_reference(ref)
    if not tag:
        raise PinError(f"{ref}: a pinned reference keeps its tag, so the reader knows what it is")
    registry, repository = registry_repository(name)
    url = f"https://{registry}/v2/{repository}/manifests/{tag}"
    headers = {"Accept": ACCEPT, "User-Agent": "pin-images/1"}
    try:
        body, answer = _open(urllib.request.Request(url, headers=headers), opener)
    except urllib.error.HTTPError as exc:
        if exc.code != 401:
            raise PinError(f"{ref}: registry answered HTTP {exc.code} for {url}") from exc
        params = _challenge(exc.headers.get("WWW-Authenticate", ""))
        query = {k: v for k, v in params.items() if k in ("service", "scope")}
        query.setdefault("scope", f"repository:{repository}:pull")
        token_url = f"{params['realm']}?{urllib.parse.urlencode(query)}"
        token_body, _ = _open(urllib.request.Request(token_url, headers={"User-Agent": headers["User-Agent"]}), opener)
        grant = json.loads(token_body)
        token = grant.get("token") or grant.get("access_token")
        if not token:
            raise PinError(f"{ref}: the token endpoint {params['realm']} returned no token")
        headers["Authorization"] = f"Bearer {token}"
        try:
            body, answer = _open(urllib.request.Request(url, headers=headers), opener)
        except urllib.error.HTTPError as again:
            raise PinError(f"{ref}: registry answered HTTP {again.code} for {url}") from again
    computed = "sha256:" + hashlib.sha256(body).hexdigest()
    named = (answer.get("Docker-Content-Digest") or "").strip()
    if named and named != computed:
        raise PinError(f"{ref}: registry names {named} but its manifest body hashes to {computed}")
    return computed


def load_record(path: Path = RECORD_PATH) -> dict[str, Any]:
    if not path.is_file():
        return {"schema_version": SCHEMA_VERSION, "resolved": None, "images": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def record_problems(record: Any) -> list[str]:
    problems: list[str] = []
    if not isinstance(record, dict) or record.get("schema_version") != SCHEMA_VERSION:
        return [f"base-images.json: schema_version must be {SCHEMA_VERSION}"]
    if not (isinstance(record.get("resolved"), str) and ISO_DAY.match(record["resolved"])):
        problems.append("base-images.json: resolved must be the YYYY-MM-DD day every tag was last re-resolved")
    images = record.get("images")
    if not isinstance(images, dict) or not images:
        return problems + ["base-images.json: images must map name:tag to its digest"]
    for ref, digest in images.items():
        _name, tag, pinned = split_reference(ref)
        if not tag or pinned:
            problems.append(f"base-images.json: {ref!r} must be name:tag without a digest")
        if not (isinstance(digest, str) and DIGEST.match(digest)):
            problems.append(f"base-images.json: {ref} must map to sha256:<64 hex>")
    return problems


def reference_problems(ref: str, images: dict[str, str]) -> list[str]:
    name, tag, digest = split_reference(ref)
    if not digest:
        return [f"{ref} carries no @sha256 digest"]
    if not tag:
        return [f"{ref} lost its tag - write {name}:<tag>@{digest}"]
    if not DIGEST.match(digest):
        return [f"{ref}: the digest is not sha256:<64 hex>"]
    recorded = images.get(f"{name}:{tag}")
    if recorded is None:
        return [f"{name}:{tag} is not recorded in base-images.json (run pin-images.py pin)"]
    if recorded != digest:
        return [f"{name}:{tag} is pinned to {digest} but base-images.json records {recorded}"]
    return []


def scan(roots: Iterable[tuple[str, Path]]) -> list[tuple[Path, int, str]]:
    found: list[tuple[Path, int, str]] = []
    for _label, root in roots:
        for path in find_dockerfiles(root):
            for index, ref in image_references(path.read_text(encoding="utf-8")):
                found.append((path, index, ref))
    return found


def _rewrite_line(line: str, old: str, new: str) -> str:
    pattern = re.compile(r"(?<![\w./:@-])" + re.escape(old) + r"(?![\w./:@-])")
    replaced, count = pattern.subn(new, line, count=1)
    if count != 1:
        raise PinError(f"could not find {old!r} in line {line!r}")
    return replaced


def pin(refresh: bool, opener: Callable = urllib.request.urlopen, roots=None, record_path: Path = RECORD_PATH,
        today: str | None = None, log=print) -> dict[str, Any]:
    record = load_record(record_path)
    images: dict[str, str] = dict(record.get("images") or {})
    found = scan(roots if roots is not None else dockerfile_roots())
    wanted: dict[str, None] = {}
    for _path, _index, ref in found:
        name, tag, _digest = split_reference(ref)
        if not tag:
            raise PinError(f"{ref}: name a tag before pinning, the digest alone tells the reader nothing")
        wanted[f"{name}:{tag}"] = None
    resolved: dict[str, str] = {}
    for key in wanted:
        if refresh or key not in images:
            resolved[key] = resolve_digest(key, opener)
            if images.get(key) != resolved[key]:
                log(f"[pin-images] {key} -> {resolved[key]}")
    images = {key: resolved.get(key, images.get(key)) for key in sorted(wanted)}
    by_file: dict[Path, list[tuple[int, str]]] = {}
    for path, index, ref in found:
        by_file.setdefault(path, []).append((index, ref))
    for path, entries in by_file.items():
        lines = path.read_text(encoding="utf-8").split("\n")
        changed = False
        for index, ref in entries:
            name, tag, digest = split_reference(ref)
            target = f"{name}:{tag}@{images[f'{name}:{tag}']}"
            if ref != target:
                lines[index] = _rewrite_line(lines[index], ref, target)
                changed = True
        if changed:
            path.write_text("\n".join(lines), encoding="utf-8")
            log(f"[pin-images] rewrote {path}")
    previous = record.get("resolved")
    day = today or date.today().isoformat()
    new_record = {
        "schema_version": SCHEMA_VERSION,
        "resolved": day if refresh or not previous else previous,
        "images": images,
    }
    record_path.write_text(json.dumps(new_record, indent=1) + "\n", encoding="utf-8")
    return new_record


def check(roots=None, record_path: Path = RECORD_PATH) -> list[str]:
    record = load_record(record_path)
    problems = record_problems(record)
    images = record.get("images") or {}
    for path, index, ref in scan(roots if roots is not None else dockerfile_roots()):
        problems.extend(f"{path}:{index + 1}: {p}" for p in reference_problems(ref, images))
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="offline: every image reference pinned and recorded")
    p = sub.add_parser("pin", help="resolve unpinned or unrecorded tags and rewrite the Dockerfiles")
    p.add_argument("--refresh", action="store_true", help="re-resolve every tag and restart the six-month clock")
    args = parser.parse_args(argv)
    try:
        if args.command == "pin":
            pin(args.refresh)
        problems = check()
    except (PinError, urllib.error.URLError) as exc:
        print(f"[pin-images] ERROR: {exc}", file=sys.stderr)
        return 1
    for problem in problems:
        print(f"[pin-images] {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"[pin-images] every image reference is pinned and recorded ({RECORD_PATH.name})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
