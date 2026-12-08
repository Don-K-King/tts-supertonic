"""The artefact store: the model and every wheel the image bakes, pinned, fetched once, never re-fetched.

The running service never opens an internet connection, and a build must not
depend on Hugging Face or PyPI staying reachable. The supertonic-3 snapshot and
every wheel the supertonic-cpu image installs therefore sit in
``artifact-store/`` (gitignored, never pushed) at the revision
``tools/artifact-store/manifest.json`` pins, with its sha256 and size;
``tools/artifact-store/fetch.py`` downloads only what is missing and refuses a
present file that does not match. Our own supertonic wheel is never downloaded:
the manifest records the commit of this repository it is built from. The
lock-side rules of the wheelhouse live in tests/test_python_locks.py.

No network and no store needed: downloads go through an injected opener over
a temporary store. The git cases read the history of this repository through
SOURCE_CHECKOUT (tools/check.sh runs the tests in a clone, which has it).
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FETCH = REPO / "tools" / "artifact-store" / "fetch.py"
MANIFEST = REPO / "tools" / "artifact-store" / "manifest.json"
RECIPE = REPO / "docker" / "supertonic"
DOCKERFILE = RECIPE / "Dockerfile"

_spec = importlib.util.spec_from_file_location("artifact_store_fetch", FETCH)
assert _spec and _spec.loader
fetch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fetch)

# The build target with the named contexts its Dockerfile mounts: the model and
# the Python wheels. Spelled out rather than read from the manifest: an
# expectation derived from the file under test agrees with any edit, a deletion
# included.
MODEL_TARGET_CONTEXTS = {
    "supertonic-cpu": {"supertonic-model", "supertonic-wheels"},
}
# Context -> the manifest item that feeds it.
CONTEXT_ITEMS = {
    "supertonic-model": "supertonic-3",
    "supertonic-wheels": "supertonic-wheels-cp312",
}


def _manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def _items() -> dict[str, dict]:
    return {item["name"]: item for item in _manifest()["items"]}


def test_the_manifest_is_well_formed():
    assert fetch.manifest_problems(_manifest()) == []


def test_every_hugging_face_file_resolves_at_the_pinned_commit():
    """`resolve/main/` is exactly the moving target the store exists to stop."""

    for item in _manifest()["items"]:
        if not item["source"].startswith("https://huggingface.co/"):
            continue
        repo = item["source"].removeprefix("https://huggingface.co/")
        assert re.fullmatch(r"[0-9a-f]{40}", item["revision"]), item["name"]
        prefix = f"https://huggingface.co/{repo}/resolve/{item['revision']}/"
        for entry in item["files"]:
            assert entry["url"].startswith(prefix), (item["name"], entry["url"])


def test_every_wheel_names_its_fixed_version_in_its_url_or_its_commit():
    for item in _manifest()["items"]:
        if item["source"].startswith("https://huggingface.co/"):
            continue
        assert item["layout"] == "wheelhouse", item["name"]
        for entry in item["files"]:
            if "built_from" in entry:
                # Our own wheel: no url; the commit it is built from is the fixed version.
                assert fetch.built_from_problems(entry["built_from"]) == [], (item["name"], entry["path"])
                continue
            # A wheel's version is part of its file name, which the url ends in.
            assert fetch.url_file_name(entry["url"]) == entry["path"], (item["name"], entry["url"])


def test_the_manifest_feeds_exactly_the_one_target_and_its_contexts():
    given: dict[str, dict[str, str]] = {}
    for item in _manifest()["items"]:
        for target, contexts in item["build_contexts"].items():
            for context in contexts:
                given.setdefault(target, {})[context] = item["name"]
    assert {t: set(c) for t, c in given.items()} == MODEL_TARGET_CONTEXTS
    assert given["supertonic-cpu"] == CONTEXT_ITEMS


def test_the_store_root_follows_artifact_store(monkeypatch, tmp_path):
    """The build daemon runs fetch.py from a commit export and passes the
    checkout's store as ARTIFACT_STORE; without it the store is this checkout's
    own, never a neighbour checkout's."""

    monkeypatch.setenv("ARTIFACT_STORE", str(tmp_path))
    assert fetch.store_root() == tmp_path.resolve()
    monkeypatch.delenv("ARTIFACT_STORE")
    assert fetch.store_root() == REPO / "artifact-store"
    assert set(re.findall(r'"(\w*ARTIFACT_STORE)"', FETCH.read_text(encoding="utf-8"))) == {"ARTIFACT_STORE"}


def test_contexts_print_folders_inside_the_given_store(tmp_path):
    """What the build daemon reads: one name=path line per context, every path
    in ARTIFACT_STORE. The small model files are planted with their pinned
    sha256 by an injected opener, so nothing is downloaded."""

    item = _items()["supertonic-3"]
    small = {**item, "files": [dict(e) for e in item["files"] if e["size"] < 100_000]}
    assert small["files"], "no model file below 100 KB - the case would plant nothing"
    payloads = {}
    for entry in small["files"]:
        data = entry["path"].encode()
        entry.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        payloads[entry["url"]] = data
    manifest = {"schema_version": 1, "items": [small]}
    fetch.ensure(fetch.select_items(manifest, targets=["supertonic-cpu"]), tmp_path, log=lambda _m: None,
                 opener=_Opener(payloads))
    pairs = fetch.contexts_for(manifest, "supertonic-cpu", tmp_path)
    assert sorted(name for name, _path in pairs) == ["supertonic-model"]
    assert all(path.is_relative_to(tmp_path) and path.is_dir() for _name, path in pairs)


def test_no_request_names_a_product():
    """A neutral User-Agent: the store and the registry see a tool, not who runs it."""

    request = fetch._request("https://huggingface.co/x/resolve/" + "a" * 40 + "/y")
    assert request.get_header("User-agent") == "artifact-store/1"


# --- fetch.py behaviour -----------------------------------------------------


class _Response(io.BytesIO):
    def __init__(self, payload: bytes, status: int = 200):
        super().__init__(payload)
        self.status = status


class _Opener:
    """Serves payloads by URL, honouring a Range header like a CDN does."""

    def __init__(self, payloads: dict[str, bytes]):
        self.payloads = payloads
        self.calls: list[tuple[str, str | None]] = []

    def __call__(self, request, timeout):
        url = request.full_url
        offset_header = request.get_header("Range")
        self.calls.append((url, offset_header))
        payload = self.payloads[url]
        if offset_header:
            offset = int(offset_header.removeprefix("bytes=").rstrip("-"))
            return _Response(payload[offset:], 206)
        return _Response(payload)


def _item(payloads: dict[str, bytes], layout: str = "plain", **extra) -> dict:
    files = [
        {
            "path": url.rsplit("/", 1)[1],
            "url": url,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }
        for url, data in payloads.items()
    ]
    item = {
        "name": "demo",
        "source": "https://example.invalid/demo",
        "revision": "a" * 40,
        "layout": layout,
        "dir": "demo/item",
        "build_contexts": {"demo-target": ["demo-model"]},
        "files": files,
    }
    item.update(extra)
    return item


PAYLOADS = {
    "https://example.invalid/a/model.bin": b"weights" * 1000,
    "https://example.invalid/a/config.json": b'{"x": 1}',
}


def test_a_missing_file_is_downloaded_verified_and_never_fetched_again(tmp_path):
    item = _item(PAYLOADS)
    opener = _Opener(PAYLOADS)
    fetch.ensure([item], tmp_path, log=lambda _m: None, opener=opener)
    assert (tmp_path / "demo/item/model.bin").read_bytes() == PAYLOADS["https://example.invalid/a/model.bin"]
    assert len(opener.calls) == 2

    fetch.ensure([item], tmp_path, log=lambda _m: None, opener=opener)
    fetch.ensure([item], tmp_path, full_verify=True, log=lambda _m: None, opener=opener)
    assert len(opener.calls) == 2


def test_a_present_file_that_does_not_match_stops_the_run_and_is_kept(tmp_path):
    item = _item(PAYLOADS)
    target = tmp_path / "demo/item/model.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"tampered")
    with pytest.raises(fetch.StoreError, match="sha256"):
        fetch.ensure([item], tmp_path, log=lambda _m: None, opener=_Opener(PAYLOADS))
    assert target.read_bytes() == b"tampered"


def test_a_changed_source_is_refused_and_leaves_no_file(tmp_path):
    item = _item(PAYLOADS)
    changed = {url: data.upper() for url, data in PAYLOADS.items()}
    with pytest.raises(fetch.StoreError, match="source changed"):
        fetch.ensure([item], tmp_path, log=lambda _m: None, opener=_Opener(changed))
    assert not (tmp_path / "demo/item/model.bin").exists()
    assert list((tmp_path / "demo/item").glob("*.part")) == []


def test_an_interrupted_download_resumes_from_its_part_file(tmp_path):
    url = "https://example.invalid/a/model.bin"
    item = _item({url: PAYLOADS[url]})
    part = tmp_path / "demo/item/model.bin.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(PAYLOADS[url][:1234])
    opener = _Opener(PAYLOADS)
    fetch.ensure([item], tmp_path, log=lambda _m: None, opener=opener)
    assert opener.calls == [(url, "bytes=1234-")]
    assert (tmp_path / "demo/item/model.bin").read_bytes() == PAYLOADS[url]


def test_a_source_that_delivers_more_than_pinned_is_refused(tmp_path):
    url = "https://example.invalid/a/model.bin"
    item = _item({url: PAYLOADS[url]})
    with pytest.raises(fetch.StoreError, match="more than the pinned"):
        fetch.ensure([item], tmp_path, log=lambda _m: None, opener=_Opener({url: PAYLOADS[url] + b"x"}))


def test_an_hf_cache_item_answers_its_ref_with_the_bare_commit(tmp_path):
    """huggingface_hub reads refs/<ref> with a bare read(): a newline would name no snapshot."""

    item = _item(PAYLOADS, layout="hf-cache", ref="main")
    fetch.ensure([item], tmp_path, log=lambda _m: None, opener=_Opener(PAYLOADS))
    assert (tmp_path / "demo/item/refs/main").read_bytes() == b"a" * 40
    assert (tmp_path / "demo/item/snapshots" / ("a" * 40) / "model.bin").is_file()


def test_contexts_name_each_mount_of_a_target_with_its_store_folder(tmp_path):
    manifest = {"schema_version": 1, "items": [_item(PAYLOADS)]}
    assert fetch.contexts_for(manifest, "demo-target", tmp_path) == [("demo-model", tmp_path / "demo/item")]
    with pytest.raises(fetch.StoreError, match="no manifest item"):
        fetch.select_items(manifest, targets=["backend"])


def test_the_wheel_platforms_reach_from_the_given_glibc_down_to_the_legacy_tags():
    """pip download widens no explicit manylinux_2_36 to older tags itself: given
    only that one, pip 24.0 found no wheel for brotli 1.2.1 (manylinux2014 only)."""

    platforms = fetch.manylinux_platforms("2.36")
    assert platforms[0] == "manylinux_2_36_x86_64"
    assert "manylinux_2_17_x86_64" in platforms and "manylinux_2_5_x86_64" in platforms
    assert platforms[-3:] == ["manylinux2014_x86_64", "manylinux2010_x86_64", "manylinux1_x86_64"]
    with pytest.raises(fetch.StoreError):
        fetch.manylinux_platforms("2.12")


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda item: item.update(revision="main", layout="hf-cache", ref="main"), "40-hex"),
        (lambda item: item.update(dir="../outside"), "inside the store"),
        (lambda item: item["files"][0].update(url="http://example.invalid/x"), "https"),
        (lambda item: item["files"][0].update(sha256="abc"), "sha256"),
        (lambda item: item["files"][0].update(size=0), "size"),
        (lambda item: item["files"][1].update(path=item["files"][0]["path"]), "duplicate"),
        (lambda item: item.update(layout="wheelhouse"), "a wheelhouse file is a .whl"),
        (lambda item: item.update(layout="wheelhouse"), "resolved: YYYY-MM-DD"),
        (lambda item: item.update(layout="wheelhouse", resolved="20.11.2026"), "resolved: YYYY-MM-DD"),
        (lambda item: item.update(layout="wheelhouse", resolved="2026-02-30"), "resolved: YYYY-MM-DD"),
    ],
)
def test_a_defective_manifest_is_named_by_its_defect(mutate, message):
    item = _item(PAYLOADS)
    mutate(item)
    problems = fetch.manifest_problems({"schema_version": 1, "items": [item]})
    assert any(message in problem for problem in problems), problems


def _wheelhouse_item(*files: tuple[str, str], **extra) -> dict:
    item = _item({}, layout="wheelhouse", resolved="2026-11-22", **extra)
    item["files"] = [{"path": path, "url": url, "sha256": "b" * 64, "size": 1} for path, url in files]
    return item


def test_a_wheelhouse_file_is_named_as_its_percent_decoded_url_ends():
    """The PyTorch index spells the local version's '+' as %2B in its links."""

    url = "https://download-r2.pytorch.org/whl/cpu/torch-2.7.0%2Bcpu-cp311-cp311-manylinux_2_28_x86_64.whl"
    assert fetch.url_file_name(url) == "torch-2.7.0+cpu-cp311-cp311-manylinux_2_28_x86_64.whl"
    item = _wheelhouse_item((fetch.url_file_name(url), url))
    assert fetch.manifest_problems({"schema_version": 1, "items": [item]}) == []
    item["files"][0]["path"] = "torch-2.7.0-cp311-cp311-manylinux_2_28_x86_64.whl"
    assert fetch.manifest_problems({"schema_version": 1, "items": [item]})


def test_a_wheelhouse_holds_an_sdist_only_for_a_project_it_names_as_wheel_less():
    sdist = "antlr4-python3-runtime-4.9.3.tar.gz"
    url = f"https://files.pythonhosted.org/packages/3e/38/x/{sdist}"
    named = _wheelhouse_item((sdist, url), sdists=["antlr4_python3_runtime"])
    assert fetch.manifest_problems({"schema_version": 1, "items": [named]}) == []
    unnamed = _wheelhouse_item((sdist, url))
    problems = fetch.manifest_problems({"schema_version": 1, "items": [unnamed]})
    assert any("the sdist of a project in sdists" in problem for problem in problems), problems
    assert fetch.sdist_name(sdist) == "antlr4-python3-runtime"
    assert fetch.sdist_name("pkg-1.0-py3-none-any.whl") is None


def test_index_for_names_https_indexes_only():
    item = _wheelhouse_item(index_for={"torch": "http://download.pytorch.org/whl/cpu"})
    item["files"] = [{"path": "a-1-py3-none-any.whl", "url": "https://x.invalid/a-1-py3-none-any.whl",
                      "sha256": "b" * 64, "size": 1}]
    problems = fetch.manifest_problems({"schema_version": 1, "items": [item]})
    assert any("index_for" in problem for problem in problems), problems
    with pytest.raises(fetch.StoreError, match="--index-for"):
        fetch.parse_index_for(["torch"])
    assert fetch.parse_index_for(["Torch_Audio=https://download.pytorch.org/whl/cpu/"]) == {
        "torch-audio": "https://download.pytorch.org/whl/cpu"
    }


def test_each_project_is_asked_of_one_index_only():
    """Given PyPI and the PyTorch index together, the resolver took requests
    2.28.1 and urllib3 1.26.13 from the PyTorch mirror; split, each index
    answers only for its own projects."""

    lock = (
        "torch==2.7.0+cpu --hash=sha256:" + "a" * 64 + "\n"
        "requests==2.34.2 --hash=sha256:" + "b" * 64 + "\n"
        "torchaudio==2.7.0+cpu --hash=sha256:" + "c" * 64 + "\n"
    )
    index = "https://download.pytorch.org/whl/cpu"
    groups = fetch.split_by_index(lock, {"torch": index, "torchaudio": index})
    assert set(groups) == {index, None}
    assert [line.split("==")[0] for line in groups[index].split()[::2]] == ["torch", "torchaudio"]
    assert groups[None].startswith("requests==2.34.2 ")


def _report_runner(seen: list, installs: list[dict]):
    def runner(command, check):
        seen.append((command, Path(command[command.index("-r") + 1]).read_text(encoding="utf-8")))
        Path(command[command.index("--report") + 1]).write_text(json.dumps({"install": installs}), encoding="utf-8")
        return type("Done", (), {"returncode": 0})()

    return runner


def _install(name: str, url: str, sha256: str) -> dict:
    return {"metadata": {"name": name}, "download_info": {"url": url, "archive_info": {"hashes": {"sha256": sha256}}}}


TORCH_URL = "https://download-r2.pytorch.org/whl/cpu/torch-2.7.0%2Bcpu-cp311-cp311-manylinux_2_28_x86_64.whl"


def test_the_report_names_each_picked_file_with_its_url_and_sha256(tmp_path):
    """pip picks from the bare requirements - a --hash would switch on its
    hash-checking mode, which downloads every file in full instead of reading
    its PEP 658 metadata (measured: 4,80 GB into ~/.cache/pip) - and the
    sha256 it reports is checked against the lock's hashes here."""

    lock = tmp_path / "lock.txt"
    lock.write_text(f"torch==2.7.0+cpu --hash=sha256:{'c' * 64} --hash=sha256:{'d' * 64}\n", encoding="utf-8")
    seen: list = []
    runner = _report_runner(seen, [_install("torch", TORCH_URL, "d" * 64)])

    files = fetch.report_files(lock, "3.11", "2.35", "https://download.pytorch.org/whl/cpu",
                               ["antlr4-python3-runtime"], runner=runner)

    assert files == [{"path": "torch-2.7.0+cpu-cp311-cp311-manylinux_2_28_x86_64.whl", "url": TORCH_URL,
                      "sha256": "d" * 64}]
    ((command, requirements),) = seen
    assert requirements == "torch==2.7.0+cpu\n"
    assert {"--dry-run", "--no-deps", "--no-cache-dir", "--only-binary=:all:"} <= set(command)
    assert "--require-hashes" not in command
    assert command[command.index("--no-binary") + 1] == "antlr4-python3-runtime"
    assert command[command.index("--index-url") + 1] == "https://download.pytorch.org/whl/cpu"
    assert command[command.index("--abi") + 1] == "cp311"
    assert "manylinux_2_35_x86_64" in command and "manylinux_2_36_x86_64" not in command


def test_a_picked_file_whose_sha256_the_lock_does_not_list_stops_the_pin(tmp_path):
    lock = tmp_path / "lock.txt"
    lock.write_text(f"torch==2.7.0+cpu --hash=sha256:{'c' * 64}\n", encoding="utf-8")
    runner = _report_runner([], [_install("torch", TORCH_URL, "d" * 64)])

    with pytest.raises(fetch.StoreError, match="sha256 the lock does not list"):
        fetch.report_files(lock, "3.11", "2.35", None, [], runner=runner)


def test_a_report_that_skips_a_locked_package_stops_the_pin(tmp_path):
    lock = tmp_path / "lock.txt"
    lock.write_text(
        f"torch==2.7.0+cpu --hash=sha256:{'d' * 64}\nnumpy==1.26.4 --hash=sha256:{'e' * 64}\n", encoding="utf-8"
    )
    runner = _report_runner([], [_install("torch", TORCH_URL, "d" * 64)])

    with pytest.raises(fetch.StoreError, match=r"misses \['numpy'\]"):
        fetch.report_files(lock, "3.11", "2.35", None, [], runner=runner)


def test_a_lock_entry_without_a_hash_stops_the_pin(tmp_path):
    lock = tmp_path / "lock.txt"
    lock.write_text("torch==2.7.0+cpu\n", encoding="utf-8")

    with pytest.raises(fetch.StoreError, match="names no sha256"):
        fetch.report_files(lock, "3.11", "2.35", None, [], runner=_report_runner([], []))


def test_a_report_without_a_hashed_https_file_stops_the_pin(tmp_path):
    lock = tmp_path / "lock.txt"
    lock.write_text(f"local==1 --hash=sha256:{'a' * 64}\n", encoding="utf-8")
    runner = _report_runner([], [{"metadata": {"name": "local"},
                                  "download_info": {"url": "file:///x/local-1.tar.gz", "archive_info": {}}}])

    with pytest.raises(fetch.StoreError, match="no https file with a sha256"):
        fetch.report_files(lock, "3.11", "2.36", None, [], runner=runner)


def _store_with_pip_wheel(tmp_path: Path, filename: str, payload: bytes = b"pip wheel", sha256: str | None = None):
    store = tmp_path / "store"
    (store / "python" / "tools").mkdir(parents=True)
    (store / "python" / "tools" / filename).write_bytes(payload)
    item = _wheelhouse_item((filename, f"https://files.pythonhosted.org/packages/x/{filename}"))
    item["dir"] = "python/tools"
    item["files"][0]["sha256"] = sha256 or hashlib.sha256(payload).hexdigest()
    return {"schema_version": 1, "items": [item]}, store


def test_pin_wheels_runs_its_own_pip_where_the_dry_run_reads_metadata_only(tmp_path):
    manifest, store = _store_with_pip_wheel(tmp_path, "pip-26.3-py3-none-any.whl")

    assert fetch.pip_command(manifest, store, own="25.3") == [fetch.sys.executable, "-m", "pip"]
    assert fetch.pip_command(manifest, store, own="26.0.1") == [fetch.sys.executable, "-m", "pip"]


def test_an_older_pip_hands_the_pick_to_a_verified_pip_wheel_of_the_store(tmp_path):
    """pip 24.0 (the host's system pip) downloads every picked file at the end
    of a dry run; the store's hashed pip 26.3 wheel runs the pick instead."""

    manifest, store = _store_with_pip_wheel(tmp_path, "pip-26.3-py3-none-any.whl")
    lines: list[str] = []

    command = fetch.pip_command(manifest, store, own="24.0", log=lines.append)

    assert command == [fetch.sys.executable, str(store / "python" / "tools" / "pip-26.3-py3-none-any.whl" / "pip")]
    assert "picking with pip-26.3-py3-none-any.whl" in lines[0]


@pytest.mark.parametrize(
    "filename, sha256",
    [("pip-26.3-py3-none-any.whl", "0" * 64), ("pip-25.2-py3-none-any.whl", None)],
    ids=["wheel-that-does-not-match-its-pin", "pip-that-downloads-too"],
)
def test_an_older_pip_keeps_the_pick_without_a_usable_store_wheel_and_says_so(tmp_path, filename, sha256):
    manifest, store = _store_with_pip_wheel(tmp_path, filename, sha256=sha256)
    lines: list[str] = []

    assert fetch.pip_command(manifest, store, own="24.0", log=lines.append) == [fetch.sys.executable, "-m", "pip"]
    assert "crosses the network twice" in lines[0]


def test_a_re_pin_removes_the_files_of_replaced_releases_and_nothing_else(monkeypatch, tmp_path):
    """The re-pin of 2026-11-22 left ml-dtypes 0.4.1, onnx 1.19.0 and pandas
    2.3.3 in both Chatterbox wheelhouses; the folder is the image's build context."""

    manifest = tmp_path / "manifest.json"
    store = tmp_path / "store"
    folder = store / "python" / "demo"
    folder.mkdir(parents=True)
    kept, stale = b"onnx 1.23.2", b"onnx 1.19.0"
    new_wheel = "onnx-1.23.2-cp311-cp311-manylinux_2_28_x86_64.whl"
    old_wheel = "onnx-1.19.0-cp311-cp311-manylinux_2_17_x86_64.whl"
    (folder / new_wheel).write_bytes(kept)
    (folder / old_wheel).write_bytes(stale)
    (folder / "pandas-3.0.6-cp311-cp311-manylinux_2_28_x86_64.whl.part").write_bytes(b"half")
    (folder / "README").write_text("not a distribution", encoding="utf-8")
    shared = "shared-1.0-py3-none-any.whl"
    other = _wheelhouse_item((shared, f"https://files.pythonhosted.org/x/{shared}"))
    other.update(name="other-wheels", dir="python/demo")
    (folder / shared).write_bytes(b"other item")
    manifest.write_text(json.dumps({"schema_version": 1, "items": [other]}), encoding="utf-8")
    monkeypatch.setattr(fetch, "MANIFEST_PATH", manifest)
    lock = tmp_path / "requirements.txt"
    sha256 = hashlib.sha256(kept).hexdigest()
    lock.write_text(f"onnx==1.23.2 --hash=sha256:{sha256}\n", encoding="utf-8")
    monkeypatch.setattr(fetch, "report_files", lambda *_args, **_kwargs: [
        {"path": new_wheel, "url": f"https://files.pythonhosted.org/packages/x/{new_wheel}", "sha256": sha256}])
    args = fetch.argparse.Namespace(
        name="demo-wheels", dir="python/demo", target=["demo"], context="demo-wheels", lock=[str(lock)],
        python="3.11", glibc="2.36", resolved="2026-11-22", index_for=[], sdist=[],
    )

    fetch.pin_wheels(args, store)

    assert sorted(path.name for path in folder.iterdir()) == sorted(
        [new_wheel, shared, "pandas-3.0.6-cp311-cp311-manylinux_2_28_x86_64.whl.part", "README"]
    )


def test_pin_wheels_refuses_an_sdist_option_the_locks_pin_no_sdist_of(monkeypatch, tmp_path):
    """A --sdist that yields no sdist is a stale claim (antlr4-python3-runtime:
    omegaconf 2.4.0 no longer needs it) - refused before anything is stored."""

    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema_version": 1, "items": []}), encoding="utf-8")
    monkeypatch.setattr(fetch, "MANIFEST_PATH", manifest)
    lock = tmp_path / "requirements.txt"
    lock.write_text(f"omegaconf==2.4.0 --hash=sha256:{'a' * 64}\n", encoding="utf-8")
    wheel = "omegaconf-2.4.0-py3-none-any.whl"
    monkeypatch.setattr(fetch, "report_files", lambda *_args, **_kwargs: [
        {"path": wheel, "url": f"https://files.pythonhosted.org/packages/x/{wheel}", "sha256": "a" * 64}])
    args = fetch.argparse.Namespace(
        name="demo-wheels", dir="python/demo", target=["demo"], context="demo-wheels", lock=[str(lock)],
        python="3.11", glibc="2.36", resolved="2026-11-22", index_for=[], sdist=["antlr4_python3_runtime"],
    )

    with pytest.raises(fetch.StoreError, match="--sdist antlr4-python3-runtime: the locks pin no sdist"):
        fetch.pin_wheels(args, tmp_path / "store")
    assert not (tmp_path / "store").exists()


def test_a_wheelhouse_keeps_its_resolve_day_unless_an_upgrade_gives_a_new_one():
    """The day feeds the six-month clock of tests/test_python_locks.py; a
    recompile without --upgrade keeps every pin, so it must keep the day."""

    manifest = {"items": [{"name": "demo-wheels", "resolved": "2026-11-20"}]}

    assert fetch.resolve_day(manifest, "demo-wheels", None) == "2026-11-20"
    assert fetch.resolve_day(manifest, "demo-wheels", "2027-05-01") == "2027-05-01"
    with pytest.raises(fetch.StoreError, match="--upgrade"):
        fetch.resolve_day(manifest, "other-wheels", None)


def test_pin_wheels_refuses_a_wheelhouse_without_a_day_before_it_downloads(monkeypatch, tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema_version": 1, "items": []}), encoding="utf-8")
    monkeypatch.setattr(fetch, "MANIFEST_PATH", manifest)

    def no_download(*_args, **_kwargs):
        raise AssertionError("pip started")

    monkeypatch.setattr(fetch.subprocess, "run", no_download)
    args = fetch.argparse.Namespace(
        name="new-wheels", dir="python/new-wheels", target=["demo"], context="demo-wheels",
        lock=[str(tmp_path / "requirements.txt")], python="3.11", glibc="2.36", resolved=None,
    )

    with pytest.raises(fetch.StoreError, match="no resolve day recorded"):
        fetch.pin_wheels(args, tmp_path / "store")
    assert not (tmp_path / "store").exists()


@pytest.mark.parametrize("day", ["21.11.2026", "2026-11-31", "today"])
def test_pin_wheels_takes_only_a_calendar_day(day):
    argv = [
        "pin-wheels", "--name", "demo-wheels", "--dir", "python/demo", "--target", "demo",
        "--context", "demo-wheels", "--lock", "requirements.txt", "--python", "3.11",
        "--glibc", "2.36", "--resolved", day,
    ]
    with pytest.raises(SystemExit) as stopped:
        fetch.main(argv)
    assert stopped.value.code == 2


# --- built_from: our own wheel, built from a commit of this repository, never downloaded ---

OWN_WHEEL = "supertonic-1.3.1+offline.1-py3-none-any.whl"
OWN_BYTES = b"our own wheel"


def _built_entry(**changes) -> dict:
    entry = {
        "path": OWN_WHEEL,
        "built_from": {
            "repo": ".",
            "commit": "c" * 40,
            "command": "tools/build-wheel.sh",
            "build_lock": "docker/supertonic/requirements-build.txt",
        },
        "sha256": hashlib.sha256(OWN_BYTES).hexdigest(),
        "size": len(OWN_BYTES),
    }
    entry.update(changes)
    return entry


def _built_item(entry: dict) -> dict:
    item = _wheelhouse_item()
    item["files"] = [entry]
    return item


class _NoNetwork:
    def __call__(self, *_args, **_kwargs):
        raise AssertionError("a built file must never be downloaded")


def test_a_built_wheel_entry_is_well_formed():
    assert fetch.manifest_problems({"schema_version": 1, "items": [_built_item(_built_entry())]}) == []


@pytest.mark.parametrize(
    "change, message",
    [
        ({"url": f"https://files.pythonhosted.org/x/{OWN_WHEEL}"}, "exactly one of url and built_from"),
        ({"built_from": {"repo": ".", "commit": "c" * 40}}, "built_from must hold exactly"),
        ({"built_from": {**_built_entry()["built_from"], "commit": "master"}}, "40-hex commit"),
        ({"built_from": {**_built_entry()["built_from"], "repo": "/abs/repo"}}, "relative path"),
        ({"built_from": {**_built_entry()["built_from"], "build_lock": "../x/requirements-build.txt"}}, "without .."),
        ({"path": "supertonic-1.3.1.tar.gz"}, "only a wheelhouse .whl can be built_from"),
    ],
)
def test_a_defective_built_from_is_named_by_its_defect(change, message):
    problems = fetch.manifest_problems({"schema_version": 1, "items": [_built_item(_built_entry(**change))]})
    assert any(message in problem for problem in problems), problems


def test_a_file_entry_with_neither_url_nor_built_from_is_refused():
    entry = _built_entry()
    del entry["built_from"]
    problems = fetch.manifest_problems({"schema_version": 1, "items": [_built_item(entry)]})
    assert any("exactly one of url and built_from" in problem for problem in problems), problems


def test_a_missing_built_wheel_stops_with_its_build_command_and_opens_no_connection(tmp_path):
    item = _built_item(_built_entry())
    with pytest.raises(fetch.StoreError) as stopped:
        fetch.ensure([item], tmp_path, log=lambda _m: None, opener=_NoNetwork())
    message = str(stopped.value)
    assert "never downloaded" in message
    assert f"tools/build-wheel.sh --commit {'c' * 40}" in message
    assert "--build-lock " + str(fetch.REPO_ROOT / "docker/supertonic/requirements-build.txt") in message
    assert f"--out {tmp_path / item['dir']}" in message
    assert not (tmp_path / item["dir"]).exists()


def test_a_missing_built_wheel_still_lets_every_url_file_be_fetched_first(tmp_path):
    """The build command reads its build tools from the same folder with --no-index:
    `wheel-0.48.0-...` sorts after `supertonic-...`, and stopping at the built file
    would leave it missing, so the printed command could never succeed offline."""

    tools = {
        "https://files.pythonhosted.org/x/setuptools-84.2.1-py3-none-any.whl": b"setuptools",
        "https://files.pythonhosted.org/x/wheel-0.48.0-py3-none-any.whl": b"wheel",
    }
    item = _built_item(_built_entry())
    item["files"] = sorted(
        [_built_entry()]
        + [
            {"path": url.rsplit("/", 1)[1], "url": url, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
            for url, data in tools.items()
        ],
        key=lambda entry: entry["path"],
    )
    assert [entry["path"] for entry in item["files"]][-1].startswith("wheel-"), "the case needs a url file last"
    opener = _Opener(tools)
    with pytest.raises(fetch.StoreError) as stopped:
        fetch.ensure([item], tmp_path, log=lambda _m: None, opener=opener)
    assert sorted(url for url, _range in opener.calls) == sorted(tools)
    for url, data in tools.items():
        assert (tmp_path / item["dir"] / url.rsplit("/", 1)[1]).read_bytes() == data
    message = str(stopped.value)
    assert message.startswith("1 file(s) missing that are built, never downloaded"), message
    assert f"{tmp_path / item['dir'] / OWN_WHEEL}: build it with" in message
    assert f"--build-wheels {tmp_path / item['dir']}" in message
    assert not (tmp_path / item["dir"] / OWN_WHEEL).exists()


def test_a_present_built_wheel_is_verified_like_any_file(tmp_path):
    item = _built_item(_built_entry())
    wheel = tmp_path / item["dir"] / OWN_WHEEL
    wheel.parent.mkdir(parents=True)
    wheel.write_bytes(OWN_BYTES)
    fetch.ensure([item], tmp_path, full_verify=True, log=lambda _m: None, opener=_NoNetwork())
    wheel.write_bytes(b"tampered wheel")
    with pytest.raises(fetch.StoreError, match="sha256"):
        fetch.ensure([item], tmp_path, full_verify=True, log=lambda _m: None, opener=_NoNetwork())


def _own_lock(tmp_path, sha256: str) -> Path:
    lock = tmp_path / "requirements.txt"
    lock.write_text(
        f"numpy==2.5.5 --hash=sha256:{'d' * 64}\nsupertonic==1.3.1+offline.1 --hash=sha256:{sha256}\n",
        encoding="utf-8",
    )
    return lock


def _pin_own(monkeypatch, tmp_path, wheel: Path, lock: Path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema_version": 1, "items": []}), encoding="utf-8")
    monkeypatch.setattr(fetch, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(fetch, "REPO_ROOT", tmp_path)
    numpy = "numpy-2.5.5-cp312-cp312-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl"
    asked = []

    def report(part, *_args, **_kwargs):
        asked.append(Path(part).read_text(encoding="utf-8"))
        return [{"path": numpy, "url": f"https://files.pythonhosted.org/packages/x/{numpy}", "sha256": "d" * 64}]

    monkeypatch.setattr(fetch, "report_files", report)
    store = tmp_path / "store"
    (store / "python" / "own").mkdir(parents=True)
    (store / "python" / "own" / numpy).write_bytes(b"numpy")
    monkeypatch.setattr(fetch, "sha256_of", lambda path: (
        "d" * 64 if path.name == numpy else hashlib.sha256(path.read_bytes()).hexdigest()))
    args = fetch.argparse.Namespace(
        name="own-wheels", dir="python/own", target=["supertonic-cpu"], context="supertonic-wheels",
        lock=[str(lock)], python="3.12", glibc="2.36", resolved="2026-11-22", index_for=[], sdist=[],
        built=[f"supertonic={wheel}@{'c' * 40}"], built_lock=str(lock), built_repo=str(tmp_path / "repo"),
    )
    fetch.pin_wheels(args, store)
    return json.loads(manifest.read_text(encoding="utf-8")), asked, store


def test_pin_wheels_records_a_built_wheel_with_built_from_and_never_asks_pip_for_it(monkeypatch, tmp_path):
    wheel = tmp_path / "dist" / OWN_WHEEL
    wheel.parent.mkdir()
    wheel.write_bytes(OWN_BYTES)
    lock = _own_lock(tmp_path, hashlib.sha256(OWN_BYTES).hexdigest())

    manifest, asked, store = _pin_own(monkeypatch, tmp_path, wheel, lock)

    assert all("supertonic" not in text for text in asked), asked
    (item,) = manifest["items"]
    (own,) = [entry for entry in item["files"] if entry["path"] == OWN_WHEEL]
    assert "url" not in own
    assert own["built_from"]["commit"] == "c" * 40
    assert own["built_from"]["command"] == "tools/build-wheel.sh"
    assert (store / "python" / "own" / OWN_WHEEL).read_bytes() == OWN_BYTES
    assert fetch.manifest_problems(manifest) == []


def test_pin_wheels_refuses_a_built_wheel_whose_sha256_the_lock_does_not_list(monkeypatch, tmp_path):
    wheel = tmp_path / "dist" / OWN_WHEEL
    wheel.parent.mkdir()
    wheel.write_bytes(OWN_BYTES)
    lock = _own_lock(tmp_path, "e" * 64)
    with pytest.raises(fetch.StoreError, match="which the lock does not list"):
        _pin_own(monkeypatch, tmp_path, wheel, lock)


def test_a_built_wheel_with_other_bytes_than_the_stored_one_is_refused_with_both_causes(tmp_path):
    """Same name, other bytes: the package changed without a new version, or only
    the build lock moved (setuptools writes its version into the wheel). The
    stored file is never overwritten."""

    target_dir = tmp_path / "store"
    target_dir.mkdir()
    (target_dir / OWN_WHEEL).write_bytes(b"the stored build")
    wheel = tmp_path / "dist" / OWN_WHEEL
    wheel.parent.mkdir()
    wheel.write_bytes(OWN_BYTES)
    pin = ("1.3.1+offline.1", {hashlib.sha256(OWN_BYTES).hexdigest()})
    repo = tmp_path / "repo"
    with pytest.raises(fetch.StoreError) as stopped:
        fetch.built_entry("supertonic", wheel, "c" * 40, pin, target_dir, repo, tmp_path / "requirements-build.txt")
    message = str(stopped.value)
    assert "present with another sha256 under the same version" in message
    assert f"needs a new version in {repo} first" in message
    assert "after a build-lock change alone, delete the stored wheel" in message
    assert (target_dir / OWN_WHEEL).read_bytes() == b"the stored build"


def test_pin_wheels_refuses_a_built_wheel_without_its_build_lock(monkeypatch, tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema_version": 1, "items": []}), encoding="utf-8")
    monkeypatch.setattr(fetch, "MANIFEST_PATH", manifest)
    args = fetch.argparse.Namespace(
        name="own-wheels", dir="python/own", target=["x"], context="x", lock=["requirements.txt"],
        python="3.12", glibc="2.36", resolved="2026-11-22", index_for=[], sdist=[],
        built=[f"supertonic=x.whl@{'c' * 40}"], built_lock=None, built_repo=None,
    )
    with pytest.raises(fetch.StoreError, match="--built needs --built-lock"):
        fetch.pin_wheels(args, tmp_path / "store")


# --- the build paths read the store and nothing else -------------------------

# What a model download looks like in a build path. PyPI and apt are packages,
# not models, and stay outside this rule.
FORBIDDEN = re.compile(
    r"huggingface\.co|raw\.githubusercontent\.com|/releases/download/|hf_hub_download"
    r"|snapshot_download|id=hf_token|urlopen|urllib\.request|requests\.get"
)


def _instructions(text: str) -> list[str]:
    """Dockerfile instructions with continuations joined and comments dropped."""

    joined, current = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not current and (not line or line.startswith("#")):
            continue
        if current and line.startswith("#"):
            continue
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        joined.append(current + line)
        current = ""
    if current:
        joined.append(current)
    return joined


def _executed_scripts(instructions: list[str], root: Path) -> list[Path]:
    """Scripts the build COPYs in and then runs - they are part of the build path."""

    runs = " ".join(i for i in instructions if i.upper().startswith("RUN "))
    scripts = []
    for instruction in instructions:
        parts = instruction.split()
        if parts[0].upper() != "COPY" or any(p.startswith("--from") for p in parts[1:]):
            continue
        sources = [p for p in parts[1:-1] if not p.startswith("--")]
        for source in sources:
            # Run, not merely chmod-ed: an interpreter names it in some RUN.
            invoked = rf"(?:^|[\s;&|('\"])(?:python3?|bash|sh)\s+(?:-\S+\s+)*\S*{re.escape(Path(source).name)}\b"
            if source.endswith((".py", ".sh")) and re.search(invoked, runs):
                scripts.append(root / source)
    return scripts


def _python_payload(path: Path) -> str:
    """String constants and names of a module, its docstrings left out."""

    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    parts = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            parts.append(node.value)
        elif isinstance(node, ast.Name):
            parts.append(node.id)
        elif isinstance(node, ast.Attribute):
            parts.append(node.attr)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            parts.extend(alias.name for alias in node.names)
            if isinstance(node, ast.ImportFrom) and node.module:
                parts.append(node.module)
    return "\n".join(parts)


@pytest.mark.parametrize("key", ["docker/supertonic/Dockerfile"])
def test_no_model_build_path_can_download(key):
    path = REPO / key
    instructions = _instructions(path.read_text(encoding="utf-8"))
    hits = [i for i in instructions if FORBIDDEN.search(i)]
    scripts = _executed_scripts(instructions, path.parent)
    for script in scripts:
        payload = _python_payload(script) if script.suffix == ".py" else script.read_text(encoding="utf-8")
        hits += [f"{script.name}: {m.group(0)}" for m in FORBIDDEN.finditer(payload)]
    assert hits == []
    assert scripts, f"{key}: the bake script was not found - the scan read nothing"


def test_every_store_context_the_dockerfile_mounts_is_exactly_what_its_target_gets():
    text = DOCKERFILE.read_text(encoding="utf-8")
    placeholders = set(re.findall(r"(?im)^FROM scratch AS ([a-z0-9-]+)\s*$", text))
    mounted = set(re.findall(r"(?:--mount=type=bind,from=|COPY --from=)([a-z0-9-]+)(?=[,\s])", text))
    expected = MODEL_TARGET_CONTEXTS["supertonic-cpu"]
    assert placeholders == expected, "every store context needs its empty stand-in stage"
    assert mounted == expected


def test_the_model_revision_written_into_the_dockerfile_matches_the_manifest():
    revision = re.search(r"(?m)^ARG SUPERTONIC_REVISION=([0-9a-f]{40})$", DOCKERFILE.read_text(encoding="utf-8"))
    assert revision and revision.group(1) == _items()["supertonic-3"]["revision"]


def _model_checksums_of_the_manifest() -> str:
    item = _items()["supertonic-3"]
    return "".join(f"{f['sha256']}  {f['size']}  {f['path']}\n" for f in sorted(item["files"], key=lambda f: f["path"]))


def test_the_bake_checks_every_model_file_against_the_manifest():
    """The image proves its model unmodified: bake_supertonic.py checks the baked
    copy against model.sha256, which must be the manifest's 26 files."""

    assert (RECIPE / "model.sha256").read_text(encoding="utf-8") == _model_checksums_of_the_manifest()
    assert len(_items()["supertonic-3"]["files"]) == 26
    bake = [i for i in _instructions(DOCKERFILE.read_text(encoding="utf-8")) if "bake_supertonic.py" in i and i.startswith("RUN ")]
    assert len(bake) == 1, bake
    assert "--mount=type=bind,source=model.sha256,target=/tmp/model.sha256" in bake[0]
    assert "--mount=type=bind,source=MODEL_NOTICE.txt,target=/tmp/MODEL_NOTICE.txt" in bake[0]
    assert "/tmp/model.sha256 /tmp/MODEL_NOTICE.txt" in bake[0]
    assert "LICENSE" in (RECIPE / "MODEL_NOTICE.txt").read_text(encoding="utf-8")


def test_the_weights_record_of_this_repository_holds_the_same_model_checksums():
    weights = REPO / "weights" / "supertonic-3.sha256"
    assert weights.read_text(encoding="utf-8") == _model_checksums_of_the_manifest()


def test_every_build_step_runs_without_network():
    """No RUN of the image can reach a network - the packages and the model come
    from bind-mounted store contexts only."""

    runs = [i for i in _instructions(DOCKERFILE.read_text(encoding="utf-8")) if i.startswith("RUN ")]
    assert len(runs) >= 4, runs
    assert [r for r in runs if not r.startswith("RUN --network=none ")] == []


def _source_git() -> list[str]:
    checkout = Path(os.environ.get("SOURCE_CHECKOUT") or REPO)
    if not (checkout / ".git").exists():
        pytest.fail(f"{checkout} has no history - run the tests in a clone or set SOURCE_CHECKOUT")
    return ["git", "-C", str(checkout)]


def test_the_built_wheel_comes_from_a_commit_of_this_repository_on_main():
    """Our wheel can be rebuilt: its commit exists here and lies on main, not on
    a branch that may disappear. main is origin/main where a remote exists (CI,
    the gate's clone of the checkout), else the checkout's own main: the
    checkout carries no remote."""

    built = [
        (item["name"], entry)
        for item in _manifest()["items"]
        for entry in item.get("files", [])
        if "built_from" in entry
    ]
    assert [name for name, _ in built] == ["supertonic-wheels-cp312"], built
    git = _source_git()
    has_remote = subprocess.run([*git, "rev-parse", "--verify", "--quiet", "origin/main"], capture_output=True)
    main = "origin/main" if has_remote.returncode == 0 else "main"
    for name, entry in built:
        source = entry["built_from"]
        assert source["repo"] == ".", entry
        commit = source["commit"]
        assert subprocess.run([*git, "cat-file", "-e", f"{commit}^{{commit}}"], capture_output=True).returncode == 0, (
            f"{name}: commit {commit} is not in this repository"
        )
        on_main = subprocess.run([*git, "merge-base", "--is-ancestor", commit, main], capture_output=True)
        assert on_main.returncode == 0, f"{name}: commit {commit} is not on {main}"


def test_the_compose_example_names_the_store_folders():
    """compose.example.yml builds from this repository root: its two named
    contexts must be the store folders the manifest feeds the target with.
    Read without a YAML parser - the image installs none."""

    text = (REPO / "compose.example.yml").read_text(encoding="utf-8")
    block = re.search(r"(?ms)^      additional_contexts:\n((?:        [^\n]+\n)+)", text)
    assert block, "compose.example.yml no longer lists additional_contexts"
    given = dict(re.findall(r"(?m)^        ([a-z0-9-]+): (\S+)$", block.group(1)))
    items = _items()
    expected = {context: f"artifact-store/{items[name]['dir']}" for context, name in CONTEXT_ITEMS.items()}
    assert given == expected
    assert re.search(r"(?m)^      context: docker/supertonic$", text)


def test_the_store_directory_is_ignored_by_git():
    lines = [line.strip() for line in (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()]
    assert "/artifact-store/" in lines
    assert fetch.DEFAULT_STORE == REPO / "artifact-store"


def test_verify_works_without_network(tmp_path):
    """The acceptance command of the store, run on a one-file store under a dead proxy."""

    data = b"weights"
    url = "https://example.invalid/m/model.bin"
    manifest = {"schema_version": 1, "items": [_item({url: data}, layout="hf-cache", ref="main")]}
    tools = tmp_path / "tools" / "artifact-store"
    tools.mkdir(parents=True)
    (tools / "fetch.py").write_bytes(FETCH.read_bytes())
    (tools / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    store = tmp_path / "store"
    target = store / "demo/item/snapshots" / ("a" * 40) / "model.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(data)
    env = {**os.environ, "ARTIFACT_STORE": str(store), "https_proxy": "http://127.0.0.1:9",
           "http_proxy": "http://127.0.0.1:9", "HF_HUB_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, "-I", str(tools / "fetch.py"), "verify"], env=env,
                          capture_output=True, text=True, check=False, timeout=60)
    assert done.returncode == 0, done.stderr
    assert "1 item(s) present and verified" in done.stdout
