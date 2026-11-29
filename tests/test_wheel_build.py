"""tools/build-wheel.sh: the wheel's bytes follow its inputs, never the time of the commit built.

With SOURCE_DATE_EPOCH taken from the built commit itself, two commits of the
same tree at different times gave the same version two different sha256, so
a re-lock from HEAD could not re-pin the stored wheel. The case builds its
own history in tmp_path - a copy of the wheel inputs and the build script,
then an empty commit, a commit touching only a test, and one touching
README.md, each at its own commit time, by an author without an e-mail
address - so it holds in any clone, a clone with a single commit included. Needs uv, python3.12 and the build tools of the
build lock: the store folder supertonic-wheels-cp312 (ARTIFACT_STORE, default
this checkout's artifact-store/) and SUPERTONIC_BUILD_LOCK (default
docker/supertonic/requirements-build.txt of this checkout); skipped without
them. Writes only below tmp_path (git runs with HOME and its global config
there); deletes nothing.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
STORE = Path(os.environ.get("ARTIFACT_STORE") or ROOT / "artifact-store")
BUILD_WHEELS = STORE / "python" / "supertonic-wheels-cp312"
BUILD_LOCK = Path(
    os.environ.get("SUPERTONIC_BUILD_LOCK") or ROOT / "docker" / "supertonic" / "requirements-build.txt"
)
# The inputs of the wheel (WHEEL_INPUTS of tools/build-wheel.sh) and the script itself.
COPIED = ("supertonic", "pyproject.toml", "README.md", "MANIFEST.in", "LICENSE", "NOTICE.md", "tools/build-wheel.sh")


def _missing() -> str | None:
    if shutil.which("uv") is None:
        return "uv not on PATH"
    if not BUILD_WHEELS.is_dir():
        return f"build tools folder missing: {BUILD_WHEELS} (set ARTIFACT_STORE)"
    if not BUILD_LOCK.is_file():
        return f"build lock missing: {BUILD_LOCK} (set SUPERTONIC_BUILD_LOCK)"
    return None


def _env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": str(home / "gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "wheel test",
        "GIT_AUTHOR_EMAIL": "",
        "GIT_COMMITTER_NAME": "wheel test",
        "GIT_COMMITTER_EMAIL": "",
        "TMPDIR": str(tmp_path),
    }


def _repo(tmp_path: Path, env: dict[str, str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in COPIED:
        source = ROOT / name
        if source.is_dir():
            shutil.copytree(source, repo / name, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, repo / name)
    (repo / "tests").mkdir()
    (repo / "tests" / "note.txt").write_text("a\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=env)
    return repo


def _commit(repo: Path, env: dict[str, str], when: str, *extra: str) -> str:
    stamped = {**env, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=stamped)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", when, *extra], check=True, env=stamped)
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, env=env, capture_output=True, text=True
    ).stdout.strip()


def _build(repo: Path, env: dict[str, str], commit: str, out: Path) -> str:
    result = subprocess.run(
        [
            "bash", str(repo / "tools" / "build-wheel.sh"), "--commit", commit,
            "--build-wheels", str(BUILD_WHEELS), "--build-lock", str(BUILD_LOCK), "--out", str(out),
        ],
        capture_output=True, text=True, timeout=300, env=env,
    )
    assert result.returncode == 0, result.stderr
    wheel = Path(result.stdout.split()[0])
    assert wheel.parent == out and wheel.is_file(), result.stdout
    return hashlib.sha256(wheel.read_bytes()).hexdigest()


def test_two_commits_with_the_same_tree_give_the_same_wheel(tmp_path):
    reason = _missing()
    if reason:
        pytest.skip(reason)
    env = _env(tmp_path)
    repo = _repo(tmp_path, env)
    first = _commit(repo, env, "2026-01-01T10:00:00+00:00")
    empty = _commit(repo, env, "2026-01-02T10:00:00+00:00", "--allow-empty")
    (repo / "tests" / "note.txt").write_text("b\n", encoding="utf-8")
    test_only = _commit(repo, env, "2026-01-03T10:00:00+00:00")
    with (repo / "README.md").open("a", encoding="utf-8") as readme:
        readme.write("\nOne more line.\n")
    readme_changed = _commit(repo, env, "2026-01-04T10:00:00+00:00")

    digests = {
        name: _build(repo, env, commit, tmp_path / name)
        for name, commit in (("first", first), ("empty", empty), ("test_only", test_only), ("readme", readme_changed))
    }
    assert digests["first"] == digests["empty"] == digests["test_only"], digests
    assert digests["readme"] != digests["first"], "a changed wheel input must change the wheel"
