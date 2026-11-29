"""docs/betrieb.md, the service runbook: versioned while the rest of docs/ stays local.

The .gitignore rule is judged in a scratch repository under tmp_path holding only this
.gitignore (the same way as tests/test_build_context_excludes_store.py), so the check also runs
on a commit export. Writes only into tmp_path; deletes nothing.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK = ROOT / "docs" / "betrieb.md"


def _ignored(root: Path, path: str) -> bool:
    done = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", path], check=False)
    return done.returncode == 0


def test_git_keeps_the_runbook_and_ignores_the_rest_of_docs(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    shutil.copyfile(ROOT / ".gitignore", tmp_path / ".gitignore")
    assert not _ignored(tmp_path, "docs/betrieb.md")
    assert _ignored(tmp_path, "docs/notes.md")
    assert _ignored(tmp_path, "docs/review-screenshots/a.png")


def test_the_runbook_names_this_repository():
    assert "`tts-supertonic`" in RUNBOOK.read_text(encoding="utf-8")


def test_every_relative_link_of_the_runbook_resolves():
    links = re.findall(r"\]\(([^)#]+)\)", RUNBOOK.read_text(encoding="utf-8"))
    relative = [link for link in links if "://" not in link]
    assert relative, "the runbook links no repository file"
    for link in relative:
        assert (RUNBOOK.parent / link).resolve().is_file(), link


def test_the_ports_of_the_runbook_are_the_contracts():
    import json

    text = RUNBOOK.read_text(encoding="utf-8")
    port = json.loads((ROOT / "contract" / "http.json").read_text(encoding="utf-8"))["port"]
    metrics = json.loads((ROOT / "contract" / "health.json").read_text(encoding="utf-8"))["metrics_port"]
    assert f"Port `{port}`" in text and f"Port `{metrics}`" in text
