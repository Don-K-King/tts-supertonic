"""The stored wheel is the wheel of HEAD's inputs: one version names one set of bytes.

tools/build-wheel.sh dates every wheel member by the last commit that touched
an input of the wheel (WHEEL_INPUTS in that script). The manifest records the
commit the stored wheel was built from (built_from.commit); when a later
commit touches an input without a new version and a re-pin, a build of HEAD
gives the pinned version other bytes than the store holds. So the recorded
commit must be the last input commit, and the stored file name must carry the
version of pyproject.toml. Reads git history and files; writes nothing.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "tools" / "build-wheel.sh"
MANIFEST = ROOT / "tools" / "artifact-store" / "manifest.json"
PYPROJECT = ROOT / "pyproject.toml"


def _wheel_inputs() -> list[str]:
    block = re.search(r"(?ms)^WHEEL_INPUTS=\((.*?)\)$", BUILD.read_text(encoding="utf-8"))
    assert block, "tools/build-wheel.sh no longer defines WHEEL_INPUTS"
    return shlex.split(block.group(1))


def _built_entry() -> dict:
    (entry,) = [
        entry
        for item in json.loads(MANIFEST.read_text(encoding="utf-8"))["items"]
        for entry in item.get("files", [])
        if "built_from" in entry
    ]
    return entry


def test_the_input_list_names_the_package_and_the_metadata_files():
    inputs = _wheel_inputs()
    assert {"supertonic", "pyproject.toml", "README.md", "MANIFEST.in", "NOTICE*", "LICEN[CS]E*"} <= set(inputs)


def test_the_stored_wheel_carries_the_version_of_pyproject():
    version = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]
    assert _built_entry()["path"] == f"supertonic-{version}-py3-none-any.whl"


def test_the_stored_wheel_was_built_from_the_last_commit_that_touched_an_input():
    if not (ROOT / ".git").exists():
        pytest.skip("needs the history: run in a checkout or through tools/check.sh")
    last = subprocess.run(
        ["git", "-C", str(ROOT), "log", "-1", "--format=%H", "HEAD", "--", *_wheel_inputs()],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    recorded = _built_entry()["built_from"]["commit"]
    assert recorded == last, (
        f"the store pins the wheel of {recorded[:7]}, but {last[:7]} changed a wheel input since:"
        " raise the version in pyproject.toml, then rebuild and re-pin the wheel"
    )
