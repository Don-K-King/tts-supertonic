"""tools/fill-store.sh: download what is pinned by URL, build what is built_from, then verify.

The script runs against a copy of itself in tmp_path with a stub fetch.py
(logs each call, exits with the code the test sets for that call) and a stub
build-wheel.sh (logs its arguments, writes the wheel file). It writes only
below tmp_path and deletes nothing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "fill-store.sh"
MANIFEST = ROOT / "tools" / "artifact-store" / "manifest.json"
COMMIT = "c" * 40
WHEEL = "supertonic-1.3.1+offline.9-py3-none-any.whl"

FETCH_STUB = """\
import os, sys
from pathlib import Path
log = Path(os.environ["STUB_LOG"])
calls = [line for line in log.read_text().splitlines() if line.startswith("fetch")] if log.exists() else []
with log.open("a") as out:
    out.write("fetch " + " ".join(sys.argv[1:]) + " store=" + os.environ.get("ARTIFACT_STORE", "") + "\\n")
codes = os.environ["STUB_FETCH_EXITS"].split(",")
sys.exit(int(codes[min(len(calls), len(codes) - 1)]))
"""

BUILD_STUB = """\
#!/usr/bin/env bash
set -eu
echo "build $*" >> "$STUB_LOG"
[ "${STUB_BUILD_EXIT:-0}" = 0 ] || exit "$STUB_BUILD_EXIT"
out=""
while [ $# -gt 0 ]; do case "$1" in --out) out="$2"; shift 2 ;; *) shift ;; esac; done
mkdir -p "$out"
touch "$out/$STUB_WHEEL"
"""


def _tree(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "tools" / "artifact-store").mkdir(parents=True)
    shutil.copy2(SCRIPT, repo / "tools" / "fill-store.sh")
    (repo / "tools" / "artifact-store" / "fetch.py").write_text(FETCH_STUB, encoding="utf-8")
    build = repo / "tools" / "build-wheel.sh"
    build.write_text(BUILD_STUB, encoding="utf-8")
    build.chmod(0o755)
    manifest = {
        "items": [
            {"name": "model", "dir": "m/model", "files": [{"path": "a.onnx", "url": "https://x/a.onnx"}]},
            {
                "name": "wheels",
                "dir": "python/wheels",
                "files": [
                    {"path": "dep.whl", "url": "https://x/dep.whl"},
                    {
                        "path": WHEEL,
                        "built_from": {
                            "repo": ".",
                            "commit": COMMIT,
                            "command": "tools/build-wheel.sh",
                            "build_lock": "docker/supertonic/requirements-build.txt",
                        },
                    },
                ],
            },
        ]
    }
    (repo / "tools" / "artifact-store" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return repo


def _run(tmp_path: Path, fetch_exits: str, build_exit: int = 0) -> tuple[subprocess.CompletedProcess, list[str]]:
    repo = _tree(tmp_path)
    log = tmp_path / "calls.log"
    env = {
        **os.environ,
        "PYTHON": sys.executable,
        "ARTIFACT_STORE": str(tmp_path / "store"),
        "STUB_LOG": str(log),
        "STUB_FETCH_EXITS": fetch_exits,
        "STUB_BUILD_EXIT": str(build_exit),
        "STUB_WHEEL": WHEEL,
    }
    done = subprocess.run(
        ["bash", str(repo / "tools" / "fill-store.sh")], capture_output=True, text=True, env=env, timeout=60
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return done, calls


def test_it_downloads_then_builds_the_recorded_commit_then_verifies(tmp_path):
    done, calls = _run(tmp_path, "1,0")
    assert done.returncode == 0, done.stderr
    store = tmp_path / "store"
    repo = tmp_path / "repo"
    assert calls == [
        f"fetch ensure store={store}",
        f"build --commit {COMMIT} --build-wheels {store}/python/wheels"
        f" --build-lock {repo}/docker/supertonic/requirements-build.txt --out {store}/python/wheels",
        f"fetch ensure store={store}",
    ]
    assert (store / "python" / "wheels" / WHEEL).is_file()
    assert "fill-store: ok" in done.stdout


def test_a_failing_second_ensure_fails_the_run(tmp_path):
    done, calls = _run(tmp_path, "1,1")
    assert done.returncode != 0
    assert "fill-store: ok" not in done.stdout
    assert len([c for c in calls if c.startswith("fetch")]) == 2


def test_a_failing_build_stops_before_the_second_ensure(tmp_path):
    done, calls = _run(tmp_path, "1,0", build_exit=3)
    assert done.returncode != 0
    assert [c.split()[0] for c in calls] == ["fetch", "build"]


def test_a_built_file_already_in_the_store_is_not_rebuilt(tmp_path):
    folder = tmp_path / "store" / "python" / "wheels"
    folder.mkdir(parents=True)
    (folder / WHEEL).write_bytes(b"")
    done, calls = _run(tmp_path, "0,0")
    assert done.returncode == 0, done.stderr
    assert [c.split()[0] for c in calls] == ["fetch", "fetch"]


@pytest.mark.parametrize("key", ["repo", "commit", "command", "build_lock"])
def test_the_manifest_records_what_the_script_reads(key):
    built = [
        entry["built_from"]
        for item in json.loads(MANIFEST.read_text(encoding="utf-8"))["items"]
        for entry in item.get("files", [])
        if "built_from" in entry
    ]
    assert len(built) == 1
    assert isinstance(built[0][key], str) and built[0][key] and " " not in built[0][key]


def test_the_script_is_executable():
    assert os.access(SCRIPT, os.X_OK)
