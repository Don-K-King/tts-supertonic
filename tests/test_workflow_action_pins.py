"""Every GitHub Action a workflow uses is pinned to a commit, and CI runs on push to main only.

A tag (`actions/checkout@v7`) is a pointer its owner can move; a 40-hex commit
cannot. The trailing `# v7.0.1` names the release the commit was resolved from
(`gh api repos/<o>/<r>/commits/<tag> --jq .sha`), so an update edits both.
Dependabot alerts match semver refs, not commit pins, so PINS + PINS_RESOLVED
are the pins' watcher: the set every workflow runs and the day it was resolved;
the clock turns red after PIN_MAX_AGE_DAYS. Re-pin: `gh api
repos/<o>/<r>/releases/latest --jq .tag_name`, then `.../commits/<tag> --jq
.sha`, rewrite sha + comment in the workflow, update PINS and PINS_RESOLVED.
The tests read files and write nothing.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GITHUB = ROOT / ".github"
WORKFLOWS = GITHUB / "workflows"

USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(?P<value>.*?)\s*$")
PINNED = re.compile(
    r"^(?P<action>[\w.-]+/[\w.-]+(?:/[\w./-]+)?)@(?P<sha>[0-9a-f]{40})"
    r"\s+#\s*(?P<version>v\d+(?:\.\d+)*)$"
)

PINS = {
    "actions/checkout": ("3d3c42e5aac5ba805825da76410c181273ba90b1", "v7.0.1"),
}
PINS_RESOLVED = date(2026, 11, 29)
PIN_MAX_AGE_DAYS = 183

# The whole trigger block: a push to main and nothing else (no pull_request,
# no workflow_dispatch, no schedule, no other branch).
TRIGGER_BLOCK = "on:\n  push:\n    branches:\n      - main\n"


def _workflow_files() -> list[Path]:
    return sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])


def _uses_values(text: str) -> list[str]:
    return [m.group("value") for m in map(USES.match, text.splitlines()) if m]


def _unpinned(text: str) -> list[str]:
    return [v for v in _uses_values(text) if not PINNED.match(v)]


def _pins_fresh(today: date) -> bool:
    """One day of slack backwards: a UTC runner can still be on the day before."""

    age = (today - PINS_RESOLVED).days
    return -1 <= age <= PIN_MAX_AGE_DAYS


def _top_level_block(text: str, key: str) -> str:
    """The lines of one top-level YAML key up to the next top-level key."""

    out: list[str] = []
    inside = False
    for line in text.splitlines(keepends=True):
        if line[:1] not in (" ", "\t", "\n", "#", ""):
            inside = line.startswith(f"{key}:")
        if inside and line.strip() and not line.lstrip().startswith("#"):
            out.append(line)
    return "".join(out)


def test_there_is_exactly_one_workflow():
    assert [p.name for p in _workflow_files()] == ["tests.yml"]


def test_every_action_is_pinned_to_a_commit_with_its_version():
    bad = {p.name: _unpinned(p.read_text(encoding="utf-8")) for p in _workflow_files()}
    assert {k: v for k, v in bad.items() if v} == {}


def test_every_workflow_runs_exactly_the_recorded_pin_set():
    used: dict[str, set[tuple[str, str]]] = {}
    for path in _workflow_files():
        for value in _uses_values(path.read_text(encoding="utf-8")):
            m = PINNED.match(value)
            if m:
                used.setdefault(m["action"], set()).add((m["sha"], m["version"]))
    assert used == {action: {pin} for action, pin in PINS.items()}


def test_the_pins_are_not_older_than_the_clock_allows():
    age = (date.today() - PINS_RESOLVED).days
    assert _pins_fresh(date.today()), (
        f"pins resolved {PINS_RESOLVED} ({age} days ago, limit {PIN_MAX_AGE_DAYS}):"
        " re-resolve every action at its source and update PINS and PINS_RESOLVED"
    )


@pytest.mark.parametrize(
    "offset, fresh",
    [(-2, False), (-1, True), (0, True), (PIN_MAX_AGE_DAYS, True), (PIN_MAX_AGE_DAYS + 1, False)],
)
def test_the_clock_allows_one_day_behind_and_no_more(offset, fresh):
    assert _pins_fresh(PINS_RESOLVED + timedelta(days=offset)) is fresh


@pytest.mark.parametrize(
    "line",
    [
        "      - uses: actions/checkout@v7",
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # latest",
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b # v7.0.1",
        "      - uses: actions/checkout@main # v7",
        "        uses: ./.github/actions/local",
    ],
)
def test_the_check_refuses_a_tag_a_short_sha_a_missing_version_or_a_local_action(line):
    assert _unpinned(line) != []


def test_the_check_accepts_a_pinned_action():
    line = "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1"
    assert _unpinned(line) == []


def test_every_workflow_runs_on_push_to_main_only():
    blocks = {p.name: _top_level_block(p.read_text(encoding="utf-8"), "on") for p in _workflow_files()}
    assert blocks == {name: TRIGGER_BLOCK for name in blocks}


@pytest.mark.parametrize(
    "text",
    [
        "on:\n  push:\n    branches:\n      - main\n  pull_request:\n",
        "on:\n  push:\n    branches:\n      - master\n",
        "on:\n  push:\n    branches:\n      - main\n  workflow_dispatch:\n",
        "on:\n  push:\n    branches:\n      - main\n  schedule:\n    - cron: '0 3 * * *'\n",
        "on: [push]\n",
    ],
)
def test_the_trigger_check_refuses_any_other_trigger(text):
    assert _top_level_block(text, "on") != TRIGGER_BLOCK


def test_every_workflow_token_is_read_only():
    for path in _workflow_files():
        text = path.read_text(encoding="utf-8")
        assert _top_level_block(text, "permissions") == "permissions:\n  contents: read\n", path.name
        assert not re.search(r"^[ \t]+permissions:", text, re.MULTILINE), f"{path.name}: a job widens the token"


def test_no_dependabot_file_rewrites_the_pins():
    """The watcher is the clock above; a second one would move pins past PINS."""

    assert [n for n in ("dependabot.yml", "dependabot.yaml") if (GITHUB / n).exists()] == []
