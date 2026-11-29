"""The tools CI installs are pinned: gitleaks by version and SHA-256, ruff, uv and the test tools by hashes.

gitleaks is declared once in the `env` of the job `check` in tests.yml and its
archive is verified with `sha256sum -c` before it is extracted. ruff and uv
come from the hash lock .github/ci-tools.txt (compiled from
.github/ci-tools.in), installed with --require-hashes; uv then installs python
3.12 (the image's interpreter) on the runner. The runner has no artefact store:
tools/fill-store.sh fills it from the manifest's pinned URLs and rebuilds our
wheel, and the test tools reach the uv cache from the hash lock
requirements-test.txt; tools/check.sh then runs offline. Values were looked up
at the source on TOOLS_RESOLVED: gitleaks from `gh api
repos/gitleaks/gitleaks/releases/latest` and that release's
gitleaks_<version>_checksums.txt, ruff, uv and pytest from PyPI. Watchers: this
calendar clock (183 days, as for the action pins) and the CI step that warns
when a newer gitleaks release exists. Re-pin: update the job env or the .in
file, recompile the lock (command in its header), then TOOL_PINS,
LOCKED_TOOLS, TEST_TOOLS + TOOLS_RESOLVED. The tests read files and write
nothing outside tmp_path.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "tests.yml"
CI_TOOLS_IN = ROOT / ".github" / "ci-tools.in"
CI_TOOLS = ROOT / ".github" / "ci-tools.txt"
TEST_IN = ROOT / "requirements-test.in"
TEST_LOCK = ROOT / "requirements-test.txt"
IMAGE_LOCK = ROOT / "docker" / "supertonic" / "requirements.txt"

TOOL_PINS = {
    "GITLEAKS_VERSION": "8.30.1",
    "GITLEAKS_SHA256": "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
}
LOCKED_TOOLS = {"ruff": "0.17.6", "uv": "0.13.10"}
TEST_TOOLS = {"pytest": "9.2.0", "httpx2": "2.16.2"}
TOOLS_RESOLVED = date(2026, 11, 29)
PIN_MAX_AGE_DAYS = 183

ENV_LINE = re.compile(r'^      (?P<key>[A-Z0-9_]+): "(?P<value>[^"]*)"$')
PIN = re.compile(r"^(?P<name>[a-z0-9][a-z0-9._-]*)==(?P<version>\S+) \\$", re.MULTILINE)
TOOLS_STEP = "Install ruff, uv and python 3.12"
FILL_STEP = "Fill the artefact store"


def _text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _job_env(text: str) -> dict[str, str]:
    """The `env:` mapping directly under the job `check` (4-space indent)."""

    lines = text.splitlines()
    start = lines.index("    env:")
    env = {}
    for line in lines[start + 1 :]:
        m = ENV_LINE.match(line)
        if not m:
            break
        env[m["key"]] = m["value"]
    return env


def _steps(text: str) -> list[str]:
    body = text.split("    steps:\n", 1)[1]
    return ["- " + chunk for chunk in re.split(r"(?m)^      - ", body) if chunk.strip()]


def _step(text: str, name: str) -> str:
    found = [s for s in _steps(text) if f"name: {name}\n" in s]
    assert len(found) == 1, name
    return found[0]


def _names(text: str) -> list[str]:
    return [re.search(r"name: (.*)", s)[1] for s in _steps(text) if "name: " in s]


def _locked(path: Path) -> dict[str, str]:
    return {m["name"]: m["version"] for m in PIN.finditer(path.read_text(encoding="utf-8"))}


def _intent(path: Path) -> dict[str, str]:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
    return dict(line.split("==") for line in lines)


def _every_pin_is_hashed(path: Path) -> bool:
    """Each `name==version \\` entry is followed by at least one --hash line."""

    blocks = re.split(r"(?m)^(?=[a-z0-9])", path.read_text(encoding="utf-8"))
    entries = [b for b in blocks if PIN.match(b)]
    return bool(entries) and all(re.search(r"--hash=sha256:[0-9a-f]{64}", b) for b in entries)


def _pins_fresh(today: date) -> bool:
    age = (today - TOOLS_RESOLVED).days
    return -1 <= age <= PIN_MAX_AGE_DAYS


def test_the_job_env_declares_exactly_the_recorded_pins():
    assert _job_env(_text()) == TOOL_PINS


def test_no_version_is_typed_outside_the_job_env():
    text = _text()
    for value in TOOL_PINS.values():
        assert text.count(value) == 1, value
    for name in [*LOCKED_TOOLS, *TEST_TOOLS]:
        assert f"{name}==" not in text, name


def test_the_gitleaks_download_is_verified_before_it_is_extracted():
    run = _step(_text(), "Install gitleaks")
    assert "gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz" in run
    assert "releases/download/v${GITLEAKS_VERSION}/" in run
    assert "${GITLEAKS_SHA256}" in run
    assert run.index("sha256sum -c") < run.index("tar -x")


def test_ruff_and_uv_come_from_their_hash_lock_and_uv_brings_python_3_12():
    run = _step(_text(), TOOLS_STEP)
    assert re.search(r"pip\" install --quiet --require-hashes -r \.github/ci-tools\.txt\n", run)
    assert re.search(r'uv"? python install 3\.12\n', run)


def test_the_ci_tool_lock_pins_exactly_ruff_and_uv_with_hashes():
    assert _locked(CI_TOOLS) == LOCKED_TOOLS
    assert _every_pin_is_hashed(CI_TOOLS)
    assert _intent(CI_TOOLS_IN) == LOCKED_TOOLS


def test_the_test_lock_is_hashed_and_holds_the_image_locks_versions():
    """pytest's own dependencies come pinned; a package both locks name keeps
    the image lock's version, so the second install changes nothing the first
    one installed."""

    test, image = _locked(TEST_LOCK), _locked(IMAGE_LOCK)
    assert {name: test.get(name) for name in TEST_TOOLS} == TEST_TOOLS
    assert _every_pin_is_hashed(TEST_LOCK)
    assert {name: version for name, version in test.items() if name in image and image[name] != version} == {}
    intent = _intent(TEST_IN)
    assert {name: intent.get(name) for name in TEST_TOOLS} == TEST_TOOLS
    assert {name: version for name, version in intent.items() if test.get(name) != version} == {}


@pytest.mark.parametrize(
    "text, hashed",
    [
        ("ruff==0.17.6 \\\n    --hash=sha256:" + "a" * 64 + "\n", True),
        ("ruff==0.17.6 \\\n    # via -r x\n", False),
        ("ruff==0.17.6 \\\n    --hash=sha256:" + "a" * 64 + "\nuv==0.13.10 \\\n    # via -r x\n", False),
    ],
)
def test_the_hash_check_refuses_a_bare_pin(tmp_path, text, hashed):
    path = tmp_path / "lock.txt"
    path.write_text(text, encoding="utf-8")
    assert _every_pin_is_hashed(path) is hashed


def test_the_store_is_filled_by_the_script_and_the_test_tools_by_their_hash_lock():
    run = _step(_text(), FILL_STEP).split("run: |\n", 1)[1]
    commands = [line.strip() for line in run.splitlines() if line.strip()]
    assert commands[0] == "tools/fill-store.sh"
    assert commands[1].startswith("uv pip install --quiet --python 3.12 --target ")
    assert commands[1].endswith(" --require-hashes -r requirements-test.txt")
    assert len(commands) == 2


def test_the_image_locks_are_left_to_the_gate():
    """tools/check.sh installs the image's packages from the store; a second
    install in the workflow would test a set the gate never sees."""

    assert "docker/supertonic/requirements" not in _text()


def test_the_newer_release_notice_never_fails_the_run():
    step = _step(_text(), "Notice - newer gitleaks release")
    run = step.split("run: |\n", 1)[1]
    commands = [line.strip() for line in run.splitlines() if line.strip()]
    assert commands[0] == "set +e"
    assert commands[-1] == "exit 0"
    assert "releases/latest" in run
    assert "::warning::" in run
    assert "::notice::" in run
    assert "GH_TOKEN: ${{ github.token }}" in step


def test_the_gate_is_the_last_step_and_runs_after_the_installs_and_the_store():
    names = _names(_text())
    assert names[-1] == "Repository gate"
    assert _step(_text(), "Repository gate").rstrip().endswith("run: tools/check.sh")
    for before in ("Install gitleaks", TOOLS_STEP, FILL_STEP):
        assert names.index(before) < names.index("Repository gate"), before
    assert names.index(TOOLS_STEP) < names.index(FILL_STEP)


def test_the_checkout_fetches_the_whole_history():
    """gitleaks git scans it, and fill-store.sh rebuilds our wheel from the recorded commit."""

    assert re.search(r"uses: actions/checkout@[0-9a-f]{40} # v[\d.]+\n\s+with:\n(\s+#.*\n)*\s+fetch-depth: 0\n", _text())


def test_no_run_line_expands_an_expression():
    """`${{ }}` inside run: is pasted into the shell before it runs."""

    runs = [s.split("run: ", 1)[1] for s in _steps(_text()) if "run: " in s]
    assert [r for r in runs if "${{" in r] == []


def test_the_tool_pins_are_not_older_than_the_clock_allows():
    age = (date.today() - TOOLS_RESOLVED).days
    assert _pins_fresh(date.today()), (
        f"tool pins resolved {TOOLS_RESOLVED} ({age} days ago, limit {PIN_MAX_AGE_DAYS}):"
        " look up gitleaks, ruff, uv and pytest at their source, update the job env, recompile"
        " .github/ci-tools.txt and requirements-test.txt, update TOOL_PINS, LOCKED_TOOLS,"
        " TEST_TOOLS + TOOLS_RESOLVED"
    )


@pytest.mark.parametrize(
    "offset, fresh",
    [(-2, False), (-1, True), (0, True), (PIN_MAX_AGE_DAYS, True), (PIN_MAX_AGE_DAYS + 1, False)],
)
def test_the_clock_allows_one_day_behind_and_no_more(offset, fresh):
    assert _pins_fresh(TOOLS_RESOLVED + timedelta(days=offset)) is fresh
