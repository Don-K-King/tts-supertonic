"""The image's Python packages: two universal locks, pinned and hashed, installed from the store.

docker/supertonic/requirements.txt is a lock (every package ``==`` with its
sha256), compiled from docker/supertonic/requirements.in by
tools/artifact-store/lock-supertonic.sh; docker/supertonic/requirements-build.txt
locks the build tools of our own supertonic wheel, which tools/build-wheel.sh
builds from a commit of this repository. The artefact store holds one wheel per
locked package of both locks for the image interpreter (3.12), our own wheel
recorded with ``built_from``; the Dockerfile's one ``pip install`` reads the
runtime lock with ``--no-index`` from that wheelhouse.

The pins' watcher is a clock: a lock freezes every release, security fixes
included, and nothing else asks for a newer one. The wheelhouse records the day
its locks were last compiled with ``--upgrade``; six months later this gate
turns red.

No network: the checks read the locks, the manifest, the Dockerfile, the
running environment and, for a package's own dependency list, the wheel in the
artefact store where the environment does not carry that release.
"""

from __future__ import annotations

import email.parser
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import zipfile
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse

import pytest
from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.tags import Tag, compatible_tags, cpython_tags
from packaging.utils import canonicalize_name, parse_sdist_filename, parse_wheel_filename
from packaging.version import Version

REPO = Path(__file__).resolve().parents[1]
MANIFEST = REPO / "tools" / "artifact-store" / "manifest.json"
LOCK_SCRIPT = REPO / "tools" / "artifact-store" / "lock-supertonic.sh"
DOCKERFILE = REPO / "docker" / "supertonic" / "Dockerfile"
# Lock (relative to the repository) -> its intent file, the lock it is compiled
# under (None: the root), the interpreters of the image, and whether the image
# runs on it (the build lock only builds our own wheel).
LOCKS = {
    "docker/supertonic/requirements.txt": ("requirements.in", None, ["3.12"], True),
    "docker/supertonic/requirements-build.txt": ("requirements-build.in", None, ["3.12"], False),
}
# The interpreter of the image's base (python:3.12-slim).
IMAGE_PYTHON = "3.12"
# Found like tools/artifact-store/fetch.py finds it.
STORE = Path(os.environ.get("ARTIFACT_STORE", "").strip() or REPO / "artifact-store").resolve()
# Wheelhouse -> the script whose --upgrade re-resolves its locks and records the day.
RELOCK = {
    "supertonic-wheels-cp312": LOCK_SCRIPT,
}
# Hosts a wheelhouse file may come from besides PyPI's, each only for the
# projects the item's index_for sends to that index.
INDEX_FILE_HOSTS = {"https://download.pytorch.org": {"download.pytorch.org", "download-r2.pytorch.org"}}
LOCK_MAX_AGE_DAYS = 183
HASH = re.compile(r"--hash=sha256:([0-9a-f]{64})")
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)\s*(?:;\s*(.+?))?\s*$")
# Our wheel dropped huggingface-hub, which pulled the image's only HTTP client
# outside the standard library (httpx2): none of these may come back.
NETWORK_CLIENTS = ("huggingface-hub", "httpx", "httpx2", "requests", "aiohttp", "urllib3")


def _entries(text: str) -> list[str]:
    """Requirement entries with their continuation lines joined, comments dropped."""

    entries, current = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not current and (not line or line.startswith("#")):
            continue
        if line.startswith("#"):
            continue
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        entries.append((current + line).strip())
        current = ""
    if current:
        entries.append(current.strip())
    return entries



def _lock_path(lock: str) -> Path:
    path = REPO / lock
    assert path.is_file(), f"{path} is missing"
    return path


def _pins(lock: str) -> dict[str, list[tuple[str, str | None, set[str]]]]:
    """canonical name -> [(version, marker, sha256 set)] of one lock; a universal
    lock may carry one release per interpreter under a python_full_version marker."""

    pins: dict[str, list[tuple[str, str | None, set[str]]]] = {}
    for entry in _entries(_lock_path(lock).read_text(encoding="utf-8")):
        requirement = HASH.sub("", entry).strip()
        match = PIN.match(requirement)
        assert match, f"{lock}: not a pinned requirement: {entry[:120]!r}"
        name = canonicalize_name(match.group(1))
        pins.setdefault(name, []).append((match.group(2), match.group(3), set(HASH.findall(entry))))
    return pins



def _requirement_lines(path: Path) -> list[str]:
    return [re.sub(r"\s+#.*$", "", entry) for entry in _entries(path.read_text(encoding="utf-8"))]


def _intent(path: Path) -> list[tuple[Requirement, str]]:
    """What an intent file asks for, each with the file that asks, its ``-r``
    includes followed like pip does."""

    requirements = []
    for line in _requirement_lines(path):
        if line.startswith("-r "):
            requirements += _intent(path.parent / line[3:].strip())
            continue
        assert not line.startswith("-"), f"{path.name}: option {line!r}, which this gate does not read"
        requirements.append((Requirement(line), path.name))
    return requirements


def _named_by(path: Path) -> set[str]:
    """The canonical names an intent file lists itself, includes not followed."""

    return {canonicalize_name(Requirement(line).name) for line in _requirement_lines(path) if not line.startswith("-")}


def _vias(path: Path) -> dict[str, set[str]]:
    """canonical name -> what uv recorded under ``# via`` for that pin (a package,
    ``-r <intent>`` for a direct requirement, ``-c <lock>`` for a constraint)."""

    vias: dict[str, set[str]] = {}
    name, reading = None, False
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line.startswith("#"):
            reading = False
            if raw[:1] not in (" ", "\t"):
                match = PIN.match(line.rstrip("\\").strip())
                name = canonicalize_name(match.group(1)) if match else name
            continue
        text = line[1:].strip()
        if name is None:
            continue
        if text.startswith("via"):
            reading, text = True, text[3:].strip()
        if reading and text:
            vias.setdefault(name, set()).add(text)
    return vias


class _Unread(Exception):
    """A release whose dependency list is at hand neither installed nor in the store."""


def _requires(name: str, version: str) -> list[str]:
    """The dependency list of one release: from the environment where it carries
    that release, else from its wheel in the artefact store."""

    try:
        distribution = importlib.metadata.distribution(name)
    except importlib.metadata.PackageNotFoundError:
        distribution = None
    if distribution is not None and Version(distribution.version) == Version(version):
        return list(distribution.requires or [])
    for wheel in sorted((STORE / "python").glob("*/*.whl")):
        wheel_name, wheel_version, _build, _tags = parse_wheel_filename(wheel.name)
        if wheel_name == name and wheel_version == Version(version):
            with zipfile.ZipFile(wheel) as archive:
                (metadata,) = [n for n in archive.namelist() if re.fullmatch(r"[^/]+\.dist-info/METADATA", n)]
                text = archive.read(metadata).decode("utf-8")
            return email.parser.Parser().parsestr(text).get_all("Requires-Dist") or []
    raise _Unread(f"{name}=={version}")


def _applicable(entries, environment: dict[str, str]) -> list[str]:
    return [version for version, marker, _ in entries if marker is None or Marker(marker).evaluate(environment)]


def _needs(requires: list[str], extras: set[str], environment: dict[str, str]) -> list[Requirement]:
    """The dependencies a release pulls in on that interpreter with those extras."""

    return [
        dependency
        for dependency in map(Requirement, requires)
        if dependency.marker is None
        or any(dependency.marker.evaluate({**environment, "extra": extra}) for extra in {"", *extras})
    ]


def _assert_lock_follows_intent(lock: str, intent: Path, base: Path, pythons: list[str], runtime: bool) -> None:
    """A lock still compiled from its intent as it stands, per image interpreter.
    An edit of the .in without tools/artifact-store/lock-*.sh fails here: a new
    requirement, a changed range (``<``, ``>=``, ``~=`` as much as ``==``), a new
    extra, a dropped requirement and - in the ``runtime`` lock an image runs on -
    a dropped extra. ``base`` is the directory uv compiled in: the ``-r`` paths of
    the lock's ``# via`` lines are relative to it."""

    pins, vias = _pins(lock), _vias(_lock_path(lock))
    unread: set[str] = set()
    for python in pythons:
        environment = _image_environment(python)
        direct = [(r, source) for r, source in _intent(intent) if r.marker is None or r.marker.evaluate(environment)]

        # Every pin of a requirement lies in its range, the dependencies of each extra in theirs.
        wanted = [(canonicalize_name(r.name), r.specifier, r.extras, source) for r, source in direct]
        expanded: set[tuple[str, str, str]] = set()
        while wanted:
            name, specifier, extras, source = wanted.pop()
            versions = _applicable(pins.get(name, []), environment)
            assert versions, f"{source} asks for {name}, {lock} pins none for Python {python} - recompile"
            for version in versions:
                assert specifier.contains(version, prereleases=True), (
                    f"{lock} pins {name} {version}, {source} asks for {name}{specifier} - recompile"
                )
                for extra in sorted(extras):
                    if (name, version, extra) in expanded:
                        continue
                    expanded.add((name, version, extra))
                    try:
                        requires = _requires(name, version)
                    except _Unread as missing:
                        unread.add(str(missing))
                        continue
                    for dependency in _needs(requires, {extra}, environment):
                        if dependency not in _needs(requires, set(), environment):
                            wanted.append(
                                (canonicalize_name(dependency.name), dependency.specifier, dependency.extras,
                                 f"{name}[{extra}]")
                            )

        # A pin whose only parent is a direct requirement is still one of its
        # dependencies under every extra anything asks of it - an extra dropped
        # from the .in leaves its dependencies behind otherwise. Over-approximates
        # the extras (any marker of a grandparent counts), so it never fails a
        # lock uv would compile the same. Runtime lock only: there the leftover
        # ships in the image, and only there is every release's dependency list
        # at hand (the gate environment, the image's wheelhouse); a test or build
        # lock carries packages that neither holds.
        if not runtime:
            continue
        asked: dict[str, set[str]] = {}
        for r, _source in direct:
            asked.setdefault(canonicalize_name(r.name), set()).update(r.extras)
        for name, sources in vias.items():
            parents = {source for source in sources if not source.startswith("-")}
            if any(source.startswith("-r ") for source in sources) or len(parents) != 1:
                continue
            (parent,) = parents
            if parent not in asked or not _applicable(pins.get(name, []), environment):
                continue
            try:
                extras = set(asked[parent])
                for grandparent in sorted(vias.get(parent, ())):
                    for version in [] if grandparent.startswith("-") else _applicable(pins[grandparent], environment):
                        extras |= {
                            extra
                            for dependency in map(Requirement, _requires(grandparent, version))
                            if canonicalize_name(dependency.name) == parent
                            for extra in dependency.extras
                        }
                for version in _applicable(pins[parent], environment):
                    dependencies = _needs(_requires(parent, version), extras, environment)
                    needed = {canonicalize_name(dependency.name) for dependency in dependencies}
                    assert name in needed, (
                        f"{lock} keeps {name} only for {parent} {version}, which needs it no longer"
                        f" with extras {sorted(extras)} - recompile"
                    )
            except _Unread as missing:
                unread.add(str(missing))

    # Every pin uv took straight from an intent file is still named there.
    for name, sources in vias.items():
        for source in sources:
            if not source.startswith("-r "):
                continue
            path = base / source[3:].strip()
            assert path.is_file(), f"{lock}: compiled from {source[3:]}, which no longer exists - recompile"
            assert name in _named_by(path), (
                f"{lock} keeps {name} for {path.name}, which no longer asks for it - recompile"
            )

    if unread:
        pytest.skip(
            f"extras checks open: the dependency lists of {sorted(unread)} are neither installed nor in"
            f" {STORE} (tools/artifact-store/fetch.py ensure --item <wheelhouse> fetches the wheels)"
        )



@pytest.mark.parametrize("lock", sorted(LOCKS))
def test_every_package_of_a_lock_is_pinned_with_its_hashes(lock):
    """Hash-checking mode needs every line pinned and hashed; one bare name, URL or
    include and pip refuses the whole file - or worse, an editor removes the
    hashes and pip silently resolves again."""

    entries = _entries(_lock_path(lock).read_text(encoding="utf-8"))
    assert len(entries) >= 2, f"{lock} reads as empty"
    for entry in entries:
        assert not entry.startswith("-"), f"{lock}: option line {entry[:80]!r}"
        assert "://" not in entry and " @ " not in entry, f"{lock}: direct reference {entry[:80]!r}"
        assert HASH.search(entry), f"{lock}: no sha256 for {entry[:80]!r}"
    _pins(lock)


@pytest.mark.parametrize("lock", sorted(LOCKS))
def test_each_lock_is_compiled_from_its_intent_for_the_image_interpreter(lock):
    """Universal locks for the 3.12 image, compiled inside docker/supertonic, so the
    header names relative paths."""

    path = _lock_path(lock)
    intent, constraint, pythons, runtime = LOCKS[lock]
    command = path.read_text(encoding="utf-8").split("\n", 2)[1].lstrip("# ").split()
    assert command[:3] == ["uv", "pip", "compile"] and "--universal" in command
    assert "--generate-hashes" in command
    assert command[command.index("--python-version") + 1] == IMAGE_PYTHON
    assert command[command.index("-o") + 1] == path.name and intent in command
    assert (command[command.index("-c") + 1] if "-c" in command else None) == constraint
    assert f'PYTHON_VERSION="{IMAGE_PYTHON}"' in LOCK_SCRIPT.read_text(encoding="utf-8")
    _assert_lock_follows_intent(lock, path.parent / intent, path.parent, pythons, runtime=runtime)


def test_the_image_gets_the_wheelhouse_of_its_interpreter_cut_from_both_locks():
    items = {i["name"]: i for i in json.loads(MANIFEST.read_text(encoding="utf-8"))["items"]}
    item = items["supertonic-wheels-cp312"]
    assert item["python"] == IMAGE_PYTHON
    assert item["build_contexts"] == {"supertonic-cpu": ["supertonic-wheels"]}
    assert item["locks"] == ["docker/supertonic/requirements-build.txt", "docker/supertonic/requirements.txt"]
    assert re.search(rf"(?m)^FROM\s+python:{re.escape(IMAGE_PYTHON)}-slim@", DOCKERFILE.read_text(encoding="utf-8"))


def test_the_image_lock_carries_no_http_client_and_our_own_supertonic():
    pins = _pins("docker/supertonic/requirements.txt")
    assert not set(pins) & set(NETWORK_CLIENTS), sorted(set(pins) & set(NETWORK_CLIENTS))
    ((version, _marker, _hashes),) = pins["supertonic"]
    assert re.fullmatch(r"1\.3\.1\+offline\.[1-9][0-9]*", version), version
    project = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(rf'(?m)^version = "{re.escape(version)}"$', project), "the lock pins another version than pyproject.toml"


def _supported_tags(python: str, glibc: str) -> set[Tag]:
    major, minor = (int(part) for part in python.split("."))
    glibc_minor = int(glibc.split(".")[1])
    platforms = [f"manylinux_2_{m}_x86_64" for m in range(glibc_minor, 4, -1)]
    platforms += ["manylinux2014_x86_64", "manylinux2010_x86_64", "manylinux1_x86_64"]
    version = (major, minor)
    return set(cpython_tags(version, platforms=platforms)) | set(
        compatible_tags(version, interpreter=f"cp{major}{minor}", platforms=platforms)
    )


def _image_environment(python: str) -> dict[str, str]:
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


def _wheelhouses() -> list[str]:
    items = json.loads(MANIFEST.read_text(encoding="utf-8"))["items"]
    return sorted(item["name"] for item in items if item["layout"] == "wheelhouse")



@pytest.mark.parametrize("name", _wheelhouses())
def test_a_wheelhouse_holds_exactly_one_hashed_wheel_per_locked_package_of_its_image(name):
    """The Dockerfile installs with --no-index: a pin without its wheel stops the
    build, a wheel whose sha256 the lock does not list stops it too. Both are
    caught here, before anyone builds."""

    (item,) = [i for i in json.loads(MANIFEST.read_text(encoding="utf-8"))["items"] if i["name"] == name]
    python = item["python"]
    assert item["layout"] == "wheelhouse"

    environment = _image_environment(python)
    needed: dict[tuple[str, str], set[str]] = {}
    for lock in item["locks"]:
        for name_, entries in _pins(lock).items():
            for version, marker, hashes in entries:
                if marker is None or Marker(marker).evaluate(environment):
                    needed.setdefault((name_, version), set()).update(hashes)

    supported = _supported_tags(python, item["glibc"])
    sdists = {canonicalize_name(n) for n in item.get("sdists", [])}
    index_for = {canonicalize_name(n): url for n, url in item.get("index_for", {}).items()}
    stored: dict[tuple[str, str], list[dict]] = {}
    for entry in item["files"]:
        if entry["path"].endswith(".whl"):
            name, version, _build, tags = parse_wheel_filename(entry["path"])
            assert tags & supported, f"{entry['path']} does not install on Python {python}, glibc {item['glibc']}"
        else:
            name, version = parse_sdist_filename(entry["path"])
            assert name in sdists, f"{entry['path']}: an sdist of a project the item does not name as wheel-less"
        if "built_from" in entry:
            # Our own wheel: built from a commit of this repository with a build lock of this item.
            assert entry["built_from"]["build_lock"] in item["locks"], entry
            assert entry["built_from"]["command"] == "tools/build-wheel.sh", entry
            stored.setdefault((name, str(version)), []).append(entry)
            continue
        host = urlparse(entry["url"]).hostname
        if name in index_for:
            index = index_for[name]
            allowed = next(hosts for prefix, hosts in INDEX_FILE_HOSTS.items() if index.startswith(prefix + "/"))
            assert host in allowed, f"{entry['url']}: not from the index {index} that serves {name}"
        else:
            assert entry["url"].startswith("https://files.pythonhosted.org/"), entry["url"]
        stored.setdefault((name, str(version)), []).append(entry)
    if sdists:
        assert any(name == "setuptools" for name, _version in stored), "sdists to build, but no setuptools wheel"

    assert sorted(set(needed) - set(stored)) == [], "locked packages without a wheel - run tools/artifact-store/lock-supertonic.sh"
    assert sorted(set(stored) - set(needed)) == [], "wheels no lock asks for"
    for key, entries in stored.items():
        assert len(entries) == 1, f"{key}: {len(entries)} wheels"
        assert entries[0]["sha256"] in needed[key], f"{entries[0]['path']}: sha256 not in the lock"



def _wheelhouse_items() -> dict[str, dict]:
    items = json.loads(MANIFEST.read_text(encoding="utf-8"))["items"]
    return {item["name"]: item for item in items if item["layout"] == "wheelhouse"}


def _resolved_fresh(resolved: date, today: date) -> bool:
    """The resolve day is the local date; a GitHub runner's ``date.today()`` is
    UTC, one day behind for up to two hours after a local midnight, so one day
    before the record still counts as fresh."""

    return -1 <= (today - resolved).days <= LOCK_MAX_AGE_DAYS


def test_every_wheelhouse_names_the_script_that_re_resolves_it():
    assert sorted(RELOCK) == _wheelhouses()
    for name, script in RELOCK.items():
        assert f"--name {name} " in script.read_text(encoding="utf-8"), f"{script.name} does not pin {name}"


@pytest.mark.parametrize("name", _wheelhouses())
def test_every_wheelhouse_was_resolved_within_six_months(name):
    recorded = _wheelhouse_items()[name].get("resolved")
    assert recorded, f"{name} records no resolve day - run tools/artifact-store/{RELOCK[name].name} --upgrade"
    resolved = date.fromisoformat(recorded)
    age = (date.today() - resolved).days

    assert _resolved_fresh(resolved, date.today()), (
        f"{name}: locks last resolved {resolved} ({age} days ago, limit {LOCK_MAX_AGE_DAYS}) - run"
        f" tools/artifact-store/{RELOCK[name].name} --upgrade (it records the new day), look up every exact"
        " == pin of the .in files by hand (--upgrade leaves them), then gate, rebuild, commit locks + manifest"
    )


def test_wheelhouses_cut_from_one_lock_share_its_resolve_day():
    days: dict[str, set[str]] = {}
    for item in _wheelhouse_items().values():
        for lock in item["locks"]:
            days.setdefault(lock, set()).add(item["resolved"])

    assert {lock: found for lock, found in days.items() if len(found) > 1} == {}


@pytest.mark.parametrize(
    "offset, fresh",
    [(-2, False), (-1, True), (0, True), (LOCK_MAX_AGE_DAYS, True), (LOCK_MAX_AGE_DAYS + 1, False)],
)
def test_the_lock_clock_allows_a_utc_runner_one_day_behind_and_no_more(offset, fresh):
    resolved = date(2026, 11, 20)
    assert _resolved_fresh(resolved, resolved + timedelta(days=offset)) is fresh




def _instructions(text: str) -> list[str]:
    joined, current = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#") or (not current and not line):
            continue
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        joined.append(current + line)
        current = ""
    return joined


@pytest.mark.parametrize(
    "args, moves",
    [(["--upgrade"], True), (["-U"], True), ([], False), (["-P", "numpy"], False)],
)
def test_only_a_full_upgrade_moves_the_resolve_day(tmp_path, args, moves):
    """A recompile without --upgrade keeps every existing pin, so a newer day
    would hide frozen releases from the clock. The script runs as a copy in
    tmp_path (it changes into its own root and builds the wheel from there);
    uv, git and python3 are stubs that record or answer, and the build script
    beside the copy hands back a wheel line: no network, and no lock, manifest
    or wheel of this repository can be written even if a stub were missing.
    TMPDIR is tmp_path, so the script's own scratch folder lies inside it."""

    tools = tmp_path / "tools" / "artifact-store"
    tools.mkdir(parents=True)
    (tmp_path / "docker" / "supertonic").mkdir(parents=True)  # the script compiles inside it
    script = tools / LOCK_SCRIPT.name
    shutil.copyfile(LOCK_SCRIPT, script)
    (tmp_path / "tools" / "build-wheel.sh").write_text(
        '#!/bin/sh\necho "/nonexistent/supertonic-1.3.1+offline.1-py3-none-any.whl 1 ' + "d" * 64 + '"\n',
        encoding="utf-8",
    )
    stubs = tmp_path / "bin"
    stubs.mkdir()
    calls = tmp_path / "calls.txt"
    (stubs / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (stubs / "git").write_text(
        '#!/bin/sh\ncase "$*" in *rev-parse*) echo ' + "c" * 40 + " ;; esac\nexit 0\n", encoding="utf-8"
    )
    (stubs / "python3").write_text('#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$CALLS"\n', encoding="utf-8")
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{stubs}{os.pathsep}{os.environ.get('PATH', '')}",
        "CALLS": str(calls),
        "TMPDIR": str(tmp_path),
    }

    subprocess.run(["bash", str(script), *args], env=env, check=True, timeout=60)

    pins = [line.split() for line in calls.read_text(encoding="utf-8").splitlines() if " pin-wheels " in line]
    assert len(pins) == len(RELOCK)
    for words in pins:
        assert words[words.index("--built-repo") + 1] == str(tmp_path), words
        if not moves:
            assert "--resolved" not in words, words
            continue
        assert "--resolved" in words, words
        day = date.fromisoformat(words[words.index("--resolved") + 1])
        assert abs((day - date.today()).days) <= 1, words


def test_every_pip_install_of_the_image_reads_the_runtime_lock_out_of_the_wheelhouse():
    """--network=none comes first: every step of this image builds without network.
    The build lock only built our wheel; the image never copies or installs it."""

    text = DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(r"(?m)^FROM scratch AS supertonic-wheels\s*$", text)
    installs = [i for i in _instructions(text) if "pip install" in i]
    assert installs, "the Dockerfile installs no package - the parser is off"
    read = []
    for instruction in installs:
        assert instruction.startswith("RUN --network=none --mount=type=bind,from=supertonic-wheels,target=/wheels "), instruction
        for command in re.findall(r"pip install\s+(.*?)(?=&&|;|$)", instruction):
            words = command.split()
            assert words[:-1] == [
                "--no-cache-dir", "--no-index", "--find-links", "/wheels", "--require-hashes", "-r",
            ], command
            read.append(words[-1])
    assert read == ["/tmp/requirements.txt"]
    copies = [i for i in _instructions(text) if i.startswith("COPY ")]
    assert "COPY requirements.txt /tmp/requirements.txt" in copies
    assert not [c for c in copies if "requirements-build" in c], copies
