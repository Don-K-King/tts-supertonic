"""The versioned pre-push hook: the repository gate, then an optional local check.

A machine may add an executable, unversioned `.git/hooks-local/pre-push`; the
hook runs it after tools/check.sh with the same arguments and refs on stdin.
Each test builds a throwaway repository under tmp_path and deletes nothing.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / ".githooks" / "pre-push"
REFS = "refs/heads/main 1111111111111111111111111111111111111111 refs/heads/main 0000000000000000000000000000000000000000\n"


def _repo(tmp_path: Path, *, extension: str | None, check_exit: int = 0) -> tuple[Path, dict]:
    """A git repository with this hook, a stub gate and, optionally, a local check."""

    home = tmp_path / "home"
    home.mkdir()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": str(home / "gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "TMPDIR": str(tmp_path),
    }
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
    (repo / ".githooks").mkdir()
    shutil.copy2(HOOK, repo / ".githooks" / "pre-push")
    (repo / "tools").mkdir()
    gate = repo / "tools" / "check.sh"
    gate.write_text(
        f'#!/usr/bin/env bash\necho check >> "{tmp_path}/order"\nexit {check_exit}\n',
        encoding="utf-8",
    )
    gate.chmod(0o755)
    if extension is not None:
        local = repo / ".git" / "hooks-local" / "pre-push"
        local.parent.mkdir()
        local.write_text(
            "#!/usr/bin/env bash\n"
            f'echo local >> "{tmp_path}/order"\n'
            f'printf "%s\\n" "$@" > "{tmp_path}/args"\n'
            f'cat > "{tmp_path}/stdin"\n'
            f"{extension}\n",
            encoding="utf-8",
        )
        local.chmod(0o755)
    return repo, env


def _push(repo: Path, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(repo / ".githooks" / "pre-push"), "origin", "https://example.invalid/repo.git"],
        cwd=repo,
        env=env,
        input=REFS,
        capture_output=True,
        text=True,
        check=False,
    )


def _order(tmp_path: Path) -> list[str]:
    path = tmp_path / "order"
    return path.read_text(encoding="utf-8").split() if path.exists() else []


def test_pre_push_runs_the_local_extension_when_present(tmp_path):
    repo, env = _repo(tmp_path, extension="exit 0")
    done = _push(repo, env)
    assert done.returncode == 0, done.stderr
    assert _order(tmp_path) == ["check", "local"]
    assert (tmp_path / "args").read_text(encoding="utf-8").split() == [
        "origin",
        "https://example.invalid/repo.git",
    ]
    assert (tmp_path / "stdin").read_text(encoding="utf-8") == REFS


def test_a_red_local_extension_refuses_the_push(tmp_path):
    repo, env = _repo(tmp_path, extension="exit 1")
    assert _push(repo, env).returncode != 0
    assert _order(tmp_path) == ["check", "local"]


def test_a_red_gate_refuses_the_push_before_the_extension(tmp_path):
    repo, env = _repo(tmp_path, extension="exit 0", check_exit=1)
    assert _push(repo, env).returncode != 0
    assert _order(tmp_path) == ["check"]


def test_without_an_executable_extension_only_the_gate_runs(tmp_path):
    repo, env = _repo(tmp_path, extension=None)
    assert _push(repo, env).returncode == 0
    assert _order(tmp_path) == ["check"]
    other = tmp_path / "second"
    other.mkdir()
    repo, env = _repo(other, extension="exit 1")
    (repo / ".git" / "hooks-local" / "pre-push").chmod(0o644)
    assert _push(repo, env).returncode == 0
    assert _order(other) == ["check"]


def _tracked_files() -> list[str]:
    """git ls-files in a checkout; in the export tools/check.sh tests, every file."""

    if (ROOT / ".git").exists():
        out = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True
        ).stdout
        return [name for name in out.decode("utf-8").split("\0") if name]
    return [str(path.relative_to(ROOT)) for path in ROOT.rglob("*") if path.is_file()]


# Format of a local term list: one "<kind> <class> <expression>" entry per line.
_LIST_LINE = re.compile(r"^(pattern|allow|example)\s+[a-z0-9-]+\s+\S")


def test_no_pattern_file_or_digest_file_in_this_repo():
    """No term list of the local pre-push check and no digest of it is tracked here.

    Recognised by name (an HMAC file, a file named patterns.txt) and by the
    list's line format, never by an entry itself.
    """

    names = _tracked_files()
    by_name = [
        name
        for name in names
        if name.lower().endswith(".hmac")
        or Path(name).name.lower() == "patterns.txt"
    ]
    assert by_name == []
    by_format = []
    for name in names:
        path = ROOT / name
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        if sum(1 for line in lines if _LIST_LINE.match(line)) >= 3:
            by_format.append(name)
    assert by_format == []
