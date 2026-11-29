"""LICENSE, NOTICE.md, UPSTREAM.md and the model notice: present, exact and in step with the pins.

`LICENSE` is the upstream file of supertonic-py at tag v1.3.1, unchanged
(LICENSE_SHA256, byte for byte; the same digest as its line in
upstream/supertonic-1.3.1.sha256). SPDX's MIT text differs from it only in
line wrapping and in the holder line, which SPDX writes as the template
SPDX_HOLDER_TEMPLATE (measured against spdx/license-list-data tag v3.29.0,
commit 31ba1a50e5397e00a304dbadc76531740e89ee48, raw sha256
SPDX_MIT_RAW_SHA256). So the licence is checked twice: the bytes against the
upstream file, and the words against SPDX (whitespace runs collapsed, `http://`
read as `https://`, the holder line read as the template). Both are checksums,
not keyword searches: a shortened or edited text would pass a keyword test, and
a pushed licence cannot be taken back.

The model supertonic-3 and its voice styles are under BigScience OpenRAIL-M and
are NOT part of this repository: only their checksum list and a copy of their
licence are tracked; the files come from the artefact store at build time, and
the image places docker/supertonic/MODEL_NOTICE.txt beside them. The tracked
set is `git ls-files` in a checkout and the tree itself in an export of HEAD.
Stdlib only; the tests read files and write nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LICENSE = ROOT / "LICENSE"
NOTICE = ROOT / "NOTICE.md"
UPSTREAM = ROOT / "UPSTREAM.md"
MODEL_NOTICE = ROOT / "docker" / "supertonic" / "MODEL_NOTICE.txt"
MODEL_LICENCE = ROOT / "weights" / "LICENSE-OpenRAIL-M.txt"
MODEL_CHECKSUMS = ROOT / "weights" / "supertonic-3.sha256"
IMPORT_CHECKSUMS = ROOT / "upstream" / "supertonic-1.3.1.sha256"
MANIFEST = ROOT / "tools" / "artifact-store" / "manifest.json"
PYPROJECT = ROOT / "pyproject.toml"

LICENSE_SHA256 = "f41cb0ff617e2ed634215f3e62f7b33b3dc02b079c6379a2f1a9c7ce7bd84c03"
SPDX_MIT_RAW_SHA256 = "b05785f9f18e6716bab63424b11454513b9943a222595b70411009202fc592b5"
SPDX_MIT_WORDS_SHA256 = "c963879647034d6c5d7027d8e2b024213589b749d11ba7320032802307bced9c"
SPDX_HOLDER_TEMPLATE = b"Copyright (c) <year> <copyright holders>"
UPSTREAM_HOLDER_LINE = b"Copyright (c) 2025 Supertone Inc."
UPSTREAM_TAG = "v1.3.1"
UPSTREAM_COMMIT = "908a56486e821e833a80530ff0cae3ad0b046fce"
UPSTREAM_OWNER = "Supertone Inc."
HOLDER = "the tts-supertonic authors"
MODEL_ITEM = "supertonic-3"

COMMIT = re.compile(r"`([0-9a-f]{40})`")
# A licence text by its file name: LICENSE, LICENCE.md, LICENSE-OpenRAIL-M.txt,
# COPYING, OFL.txt - never a source file that merely starts with the word.
LICENCE_FILE_NAME = re.compile(r"(?i)^(licen[cs]e|copying|ofl)([-.][\w.-]*)?$")
CODE_SUFFIXES = (".py", ".js", ".ts", ".json", ".sh", ".yml", ".yaml", ".toml")
WEIGHT_SUFFIXES = (".onnx", ".bin", ".safetensors", ".pt", ".pth", ".ckpt", ".gguf")
# Spelt in pieces so that this file is no hit of the check it implements.
PROVENANCE_REMARK = re.compile("ungekl" + "(ä|ae)rt|provenance" + " unclear", re.IGNORECASE)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _words(data: bytes) -> bytes:
    """The licence as SPDX matches it: whitespace runs are one space, a link's
    scheme is no difference, and the holder line is SPDX's template."""

    data = data.replace(UPSTREAM_HOLDER_LINE, SPDX_HOLDER_TEMPLATE)
    text = data.decode("utf-8").replace("http://", "https://")
    return " ".join(text.split()).encode("utf-8")


def _tracked_files() -> list[Path]:
    if (ROOT / ".git").exists():
        out = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True
        ).stdout.decode("utf-8")
        return [ROOT / name for name in out.split("\0") if name]
    return [Path(d) / f for d, _, files in os.walk(ROOT) for f in files]


def _tracked_names() -> list[str]:
    return sorted(p.relative_to(ROOT).as_posix() for p in _tracked_files())


def _model_item() -> dict:
    items = json.loads(MANIFEST.read_text(encoding="utf-8"))["items"]
    (item,) = [i for i in items if i["name"] == MODEL_ITEM]
    return item


def _model_checksums() -> dict[str, str]:
    entries = {}
    for line in MODEL_CHECKSUMS.read_text(encoding="utf-8").splitlines():
        digest, _size, path = line.split("  ", 2)
        entries[path] = digest
    return entries


def _import_checksum(path: str) -> str:
    for line in IMPORT_CHECKSUMS.read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        if name == path:
            return digest
    raise AssertionError(f"{path} is not in {IMPORT_CHECKSUMS.name}")


@pytest.mark.parametrize("path", [LICENSE, NOTICE, UPSTREAM, MODEL_NOTICE], ids=lambda p: p.name)
def test_the_licence_files_are_there(path):
    assert path.is_file()


def test_the_licence_is_the_upstream_file_of_the_tag():
    assert _sha256(LICENSE.read_bytes()) == LICENSE_SHA256
    assert _import_checksum("LICENSE") == LICENSE_SHA256


def test_the_licence_is_the_spdx_mit_text_word_for_word():
    assert _sha256(_words(LICENSE.read_bytes())) == SPDX_MIT_WORDS_SHA256


def test_the_raw_spdx_text_is_no_byte_match_for_the_upstream_file():
    """Records why the bytes are checked against upstream and the words against
    SPDX: the upstream file wraps its lines differently."""

    assert _sha256(LICENSE.read_bytes()) != SPDX_MIT_RAW_SHA256


BYTE_MUTATIONS = [
    lambda b: b.replace(b"NONINFRINGEMENT", b"INFRINGEMENT", 1),
    lambda b: b.rsplit(b"\n\n", 1)[0] + b"\n",
    lambda b: b.replace(b"\n", b"\r\n"),
    lambda b: b.rstrip(b"\n"),
    lambda b: b"SPDX-License-Identifier: MIT\n\n" + b,
    lambda b: b.replace(UPSTREAM_HOLDER_LINE, b"Copyright (c) 2026 Somebody Else"),
]
BYTE_MUTATION_IDS = ["edited", "shortened", "crlf", "no-final-newline", "header-added", "other-holder"]
WORD_MUTATIONS = [
    BYTE_MUTATIONS[0],
    BYTE_MUTATIONS[1],
    BYTE_MUTATIONS[4],
    lambda b: b.replace(b"MIT License", b"ISC License", 1),
    lambda b: b.replace(b"merge, publish, ", b"", 1),
]
WORD_MUTATION_IDS = ["edited", "shortened", "header-added", "other-licence", "right-dropped"]


@pytest.mark.parametrize("mutate", BYTE_MUTATIONS, ids=BYTE_MUTATION_IDS)
def test_the_byte_checksum_refuses_a_changed_file(mutate):
    data = LICENSE.read_bytes()
    assert mutate(data) != data
    assert _sha256(mutate(data)) != LICENSE_SHA256


@pytest.mark.parametrize("mutate", WORD_MUTATIONS, ids=WORD_MUTATION_IDS)
def test_the_word_checksum_refuses_a_changed_text(mutate):
    assert _sha256(_words(mutate(LICENSE.read_bytes()))) != SPDX_MIT_WORDS_SHA256


def test_the_word_form_changes_only_whitespace_link_schemes_and_the_holder_line():
    """Guards _words: it must not drop words, so LICENSE keeps its word count
    (the holder line and the template have three words after "(c)" each)."""

    data = LICENSE.read_bytes()
    assert len(_words(data).split()) == len(data.split())
    assert _words(b"see  <http://x.org/>\n") == b"see <https://x.org/>"


def test_no_second_licence_file_competes_with_licence():
    root = sorted(
        p.name for p in ROOT.iterdir() if re.match(r"(?i)^(licen[cs]e|copying)(\.|$)", p.name) and p.is_file()
    )
    assert root == ["LICENSE"]
    assert not (ROOT / "LICENSES").exists()


def _is_licence_file(name: str) -> bool:
    return bool(LICENCE_FILE_NAME.match(name)) and not name.lower().endswith(CODE_SUFFIXES)


@pytest.mark.parametrize(
    "name, hit",
    [
        ("LICENSE-OpenRAIL-M.txt", True),
        ("LICENSE", True),
        ("Licence.md", True),
        ("COPYING", True),
        ("OFL.txt", True),
        ("license.py", False),
        ("licenses.json", False),
        ("test_licence_files.py", False),
        ("NOTICE.md", False),
        ("MODEL_NOTICE.txt", False),
    ],
)
def test_the_licence_file_pattern(name, hit):
    assert _is_licence_file(name) is hit


def test_every_licence_file_outside_the_root_is_named_in_the_notice():
    """NOTICE.md claims MIT for every file it does not list with a licence of
    its own; the model's licence text must be named by its path."""

    found = sorted(
        p.relative_to(ROOT).as_posix() for p in _tracked_files() if p.parent != ROOT and _is_licence_file(p.name)
    )
    assert "weights/LICENSE-OpenRAIL-M.txt" in found, "the walk no longer sees the model licence"
    text = NOTICE.read_text(encoding="utf-8")
    assert [path for path in found if f"`{path}`" not in text] == []


def test_the_notice_names_holders_licences_and_the_other_files():
    text = NOTICE.read_text(encoding="utf-8")
    for needle in (
        HOLDER,
        UPSTREAM_OWNER,
        "MIT",
        "`LICENSE`",
        "OpenRAIL-M",
        "`UPSTREAM.md`",
        "`docker/supertonic/MODEL_NOTICE.txt`",
        "`weights/supertonic-3.sha256`",
    ):
        assert needle in text, needle


def test_the_notice_claims_no_upstream_ownership_of_our_readme():
    """README.md is this build's own text (UPSTREAM.md, "Files that differ"),
    not upstream's README as imported."""

    owner_rows = [line for line in NOTICE.read_text(encoding="utf-8").splitlines() if UPSTREAM_OWNER in line]
    assert [row for row in owner_rows if "README" in row] == []


def test_the_notices_name_the_pinned_model_revision():
    """A re-pin of the model in the manifest must reach both notices in the same change."""

    item = _model_item()
    name = item["source"].removeprefix("https://huggingface.co/")
    for path in (NOTICE, MODEL_NOTICE):
        text = path.read_text(encoding="utf-8")
        assert name in text and item["revision"] in text, path.name


def test_the_model_notice_names_the_licence_and_its_use_restrictions():
    text = " ".join(MODEL_NOTICE.read_text(encoding="utf-8").split())
    for needle in ("BigScience OpenRAIL-M", "18 August 2022", "paragraph 4a", "paragraph 5", "Attachment A"):
        assert needle in text, needle


def test_the_model_licence_copy_is_the_models_own_licence_file():
    assert _sha256(MODEL_LICENCE.read_bytes()) == _model_checksums()["LICENSE"]


def test_only_checksums_of_the_model_are_tracked():
    names = _tracked_names()
    assert [n for n in names if n.startswith("weights/")] == [
        "weights/LICENSE-OpenRAIL-M.txt",
        "weights/supertonic-3.sha256",
    ]
    assert [n for n in names if n.lower().endswith(WEIGHT_SUFFIXES)] == []
    model_files = [p for p in _model_checksums() if p.startswith(("onnx/", "voice_styles/"))]
    assert len(model_files) >= 10, "the checksum list no longer names the runtime files"
    assert [n for n in names if any(n == f or n.endswith("/" + f) for f in model_files)] == []


def test_no_tracked_file_carries_a_provenance_remark():
    hits = []
    for path in _tracked_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
            continue
        if PROVENANCE_REMARK.search(text):
            hits.append(path.relative_to(ROOT).as_posix())
    assert hits == []


@pytest.mark.parametrize(
    "text, hit",
    [("Herkunft ungekl" + "ärt", True), ("Herkunft ungekl" + "aert", True), ("PROVENANCE " + "UNCLEAR", True), ("unklar", False)],
)
def test_the_remark_pattern_finds_both_spellings(text, hit):
    assert bool(PROVENANCE_REMARK.search(text)) is hit


def test_upstream_names_the_tag_and_its_full_commit():
    text = UPSTREAM.read_text(encoding="utf-8")
    assert UPSTREAM_COMMIT in COMMIT.findall(text)
    assert f"`{UPSTREAM_TAG}`" in text


def test_the_version_is_a_build_of_the_upstream_tag():
    """UPSTREAM.md and pyproject.toml move together: the version is the tag's plus our label."""

    version = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]
    assert version.split("+", 1)[0] == UPSTREAM_TAG.removeprefix("v")
