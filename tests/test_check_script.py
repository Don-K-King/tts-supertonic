"""The repository gate tools/check.sh and the pre-push hook that runs it.

Ruff and gitleaks read an export of HEAD, never the checkout: there they would
see the artefact store and local files. The tests run in a clean clone checked
out at HEAD (the wheel-build tests read the history) with a throwaway venv of
the image's interpreter, the runtime packages installed from the store's
wheelhouse only, our wheel built from HEAD for the wheel tests. The store is
verified without network through ARTIFACT_STORE.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "tools" / "check.sh"
HOOK = ROOT / ".githooks" / "pre-push"


def _code_lines(path: Path) -> list[str]:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")]


def _code(path: Path) -> str:
    return "\n".join(_code_lines(path)).replace("\\\n", " ")


def test_the_hook_and_the_gate_are_executable():
    assert os.access(HOOK, os.X_OK)
    assert os.access(CHECK, os.X_OK)


def test_the_hook_runs_the_gate():
    assert any("tools/check.sh" in line for line in _code_lines(HOOK))


def test_the_gate_runs_pytest_ruff_the_store_and_both_gitleaks_scans():
    code = _code(CHECK)
    assert 'git -C "$ROOT" archive "$HEAD_SHA"' in code
    assert 'git clone --quiet --no-local --no-checkout "$ROOT" "$CLONE"' in code
    assert 'git -C "$CLONE" checkout --quiet --detach "$HEAD_SHA"' in code
    assert re.search(r'cd "\$CLONE" && .*"\$VENV/bin/python" -m pytest', code)
    assert 'cd "$EXPORT" && ruff check' in code
    assert re.search(r"https_proxy=http://127\.0\.0\.1:9 .*HF_HUB_OFFLINE=1", code)
    assert 'fetch.py" verify' in code
    assert re.search(r"gitleaks dir \. --redact", code)
    assert re.search(r"gitleaks git \. --redact", code)


def test_the_store_is_this_checkouts_own_and_never_a_neighbour():
    code = _code(CHECK)
    assert 'STORE="$ROOT/artifact-store"' in code
    assert ".." not in re.search(r'STORE="[^"]*"', code).group(0)
    assert "../" not in CHECK.read_text(encoding="utf-8")
    # One variable names the store, for fetch.py and the package tests alike.
    assert set(re.findall(r'\b(\w*ARTIFACT_STORE)="\$STORE"', code)) == {"ARTIFACT_STORE"}
    assert 'MODEL="$STORE/supertonic/' in code and 'SUPERTONIC_TEST_MODEL="$MODEL"' in code


def test_the_runtime_packages_come_from_the_store_wheelhouse_only():
    """The packages the tests import are the image's, out of supertonic-wheels-cp312
    with --no-index; only the two test tools may come from the uv cache."""

    code = _code(CHECK)
    installs = re.findall(r'VIRTUAL_ENV="\$VENV" uv pip install[^\n]*', code)
    assert len(installs) == 2, installs
    runtime, tools = (install.split() for install in installs)
    assert "--no-index" in runtime
    assert runtime[runtime.index("--find-links") + 1] == '"$WHEELS"'
    assert 'WHEELS="$STORE/python/supertonic-wheels-cp312"' in code
    assert runtime[runtime.index("-r") + 1] == '"$CLONE/pyproject.toml"'
    assert runtime[runtime.index("--extra") + 1] == "serve"
    assert tools[tools.index("-r") + 1] == '"$CLONE/requirements-test.txt"'
    assert re.search(r'PY312="\$\(uv python find 3\.12\)"', code)
    assert '"$PY312" -m venv "$VENV"' in code


def test_the_test_tools_are_pinned_and_installed_with_their_hashes():
    """requirements-test.in names exact versions; the gate installs the hash lock
    compiled from it (tests/test_tool_pins.py checks the lock itself)."""

    lines = [
        line.strip()
        for line in (ROOT / "requirements-test.in").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert lines and all(re.fullmatch(r"[A-Za-z0-9._-]+==[^\s]+", line) for line in lines), lines
    installs = re.findall(r'VIRTUAL_ENV="\$VENV" uv pip install[^\n]*', _code(CHECK))
    tools = installs[1].split()
    assert "--require-hashes" in tools


def test_the_tests_import_the_source_and_the_wheel_tests_get_a_wheel_of_head():
    code = _code(CHECK)
    assert "find_spec('supertonic') is None" in code, "the gate no longer refuses an installed supertonic"
    assert re.search(r'bash "\$CLONE/tools/build-wheel\.sh" --commit "\$HEAD_SHA"', code)
    assert re.search(r'SUPERTONIC_WHEEL="\$WHEEL"', code)
    assert re.search(r'SUPERTONIC_BUILD_LOCK="\$CLONE/docker/supertonic/requirements-build\.txt"', code)


def test_a_skipped_test_fails_the_gate():
    """A missing prerequisite must fail, never skip: the gate reads the pytest
    summary and stops on any skip."""

    assert re.search(r"grep -[a-zA-Z]*E[a-zA-Z]* '\[0-9\]\+ skipped'", _code(CHECK))


def test_gitleaks_dir_runs_only_inside_the_export():
    lines = [line for line in _code_lines(CHECK) if "gitleaks dir" in line]
    assert lines and all('cd "$EXPORT"' in line for line in lines)


def test_the_cleanup_deletes_only_its_own_work_folder(tmp_path):
    """What the EXIT trap removes when the run stops halfway: only a folder that
    matches the work pattern under TMPDIR, never an empty or a foreign path."""

    text = CHECK.read_text(encoding="utf-8")
    function = re.search(r"(?ms)^rm_own\(\) \{\n.*?^\}\n", text).group(0)
    foreign = tmp_path / "keep"
    foreign.mkdir()
    near_miss = tmp_path / "tts-supertonic-check.short"
    near_miss.mkdir()
    work = tmp_path / "tts-supertonic-check.abcdefghij"
    (work / "clone").mkdir(parents=True)
    for path in ("", str(foreign), str(near_miss), str(work)):
        script = f'TMPROOT="{tmp_path}"\n{function}rm_own "{path}"\n'
        done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
        assert done.returncode == 0, done.stderr
    assert foreign.is_dir()
    assert near_miss.is_dir()
    assert not work.exists()
