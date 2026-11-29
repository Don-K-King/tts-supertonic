"""Every test input comes from this checkout: its own artefact store and its own build lock.

ARTIFACT_STORE (the variable tools/artifact-store/fetch.py and the build daemon use) may point
elsewhere; without it the store is <repo>/artifact-store, never a neighbour checkout's. The
modules are loaded under private names with the variables removed, so nothing here touches the
session's own setup. Reads only; writes and deletes nothing.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODEL_DIR = Path("supertonic") / "supertone-supertonic-3-724fb5abbf55"
STORE_VARIABLES = ("ARTIFACT_STORE", "SUPERTONIC_TEST_MODEL", "SUPERTONIC_BUILD_LOCK")


def _load(path: Path):
    spec = importlib.util.spec_from_file_location(f"_probe_{uuid.uuid4().hex}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _clear(monkeypatch):
    for name in STORE_VARIABLES:
        monkeypatch.delenv(name, raising=False)


def test_the_test_model_defaults_to_this_checkouts_store(monkeypatch):
    _clear(monkeypatch)
    conftest = _load(ROOT / "conftest.py")
    assert conftest.model_source() == ROOT / "artifact-store" / MODEL_DIR


def test_the_test_model_follows_artifact_store_then_its_own_variable(monkeypatch, tmp_path):
    _clear(monkeypatch)
    conftest = _load(ROOT / "conftest.py")
    monkeypatch.setenv("ARTIFACT_STORE", str(tmp_path / "store"))
    assert conftest.model_source() == tmp_path / "store" / MODEL_DIR
    monkeypatch.setenv("SUPERTONIC_TEST_MODEL", str(tmp_path / "model"))
    assert conftest.model_source() == tmp_path / "model"


def test_the_wheel_build_test_reads_this_checkouts_store_and_build_lock(monkeypatch):
    _clear(monkeypatch)
    wheel_build = _load(ROOT / "tests" / "test_wheel_build.py")
    assert wheel_build.BUILD_WHEELS == ROOT / "artifact-store" / "python" / "supertonic-wheels-cp312"
    assert wheel_build.BUILD_LOCK == ROOT / "docker" / "supertonic" / "requirements-build.txt"


def test_the_wheel_build_test_follows_artifact_store(monkeypatch, tmp_path):
    _clear(monkeypatch)
    monkeypatch.setenv("ARTIFACT_STORE", str(tmp_path))
    wheel_build = _load(ROOT / "tests" / "test_wheel_build.py")
    assert wheel_build.BUILD_WHEELS == tmp_path / "python" / "supertonic-wheels-cp312"
