"""Every image a build pulls is pinned by digest.

The running service never opens an internet connection; a build host opens one
once to pull the images. A tag such as ``python:3.11-slim`` moves under the same
name (Debian, patch releases), so each ``FROM``, ``COPY --from=<image>``, mount
``from=`` and ``# syntax=`` line of this repository's Dockerfiles is written
``name:tag@sha256:<digest>``, recorded in ``tools/artifact-store/base-images.json``
and re-resolved by ``tools/artifact-store/pin-images.py pin --refresh`` - six
months after the recorded day this gate turns red, because a digest pin gets no
update notice.

No network: registry answers come from an injected opener.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import urllib.error
from datetime import date
from email.message import Message
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PIN = REPO / "tools" / "artifact-store" / "pin-images.py"
RECORD = REPO / "tools" / "artifact-store" / "base-images.json"
MAX_AGE_DAYS = 183

_spec = importlib.util.spec_from_file_location("pin_images", PIN)
assert _spec and _spec.loader
pin_images = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pin_images)

# The Dockerfiles the scan must find. Spelled out: a scan that silently finds
# nothing would pass every case below.
EXPECTED = {
    "docker/supertonic/Dockerfile",
}
DIGEST_REF = re.compile(r"^[a-z0-9][a-z0-9./_-]*(:[0-9]+)?(/[a-z0-9._/-]+)?:[\w][\w.-]*@sha256:[0-9a-f]{64}$")


def test_the_scan_finds_every_dockerfile_and_scans_only_this_repository():
    assert pin_images.dockerfile_roots() == [("repo", REPO)]
    found = {str(p.relative_to(REPO)) for p in pin_images.find_dockerfiles(REPO)}
    assert found == EXPECTED, "update EXPECTED when a Dockerfile is added or moves"


def test_every_image_reference_is_pinned_by_digest_and_recorded():
    images = json.loads(RECORD.read_text(encoding="utf-8"))["images"]
    problems = []
    refs = pin_images.scan(pin_images.dockerfile_roots())
    assert refs, f"no image reference found under {REPO}"
    for path, index, ref in refs:
        if not DIGEST_REF.match(ref):
            problems.append(f"{path}:{index + 1}: {ref} is not name:tag@sha256:<digest>")
        problems += [f"{path}:{index + 1}: {p}" for p in pin_images.reference_problems(ref, images)]
    assert not problems, "\n".join(problems + ["fix: python3 tools/artifact-store/pin-images.py pin"])


def test_the_record_is_well_formed_and_carries_no_unused_image():
    record = json.loads(RECORD.read_text(encoding="utf-8"))
    assert pin_images.record_problems(record) == []
    used = set()
    for _path, _index, ref in pin_images.scan(pin_images.dockerfile_roots()):
        name, tag, _digest = pin_images.split_reference(ref)
        used.add(f"{name}:{tag}")
    assert sorted(set(record["images"]) - used) == [], "recorded but no Dockerfile pulls it"


def _fresh(resolved: date, today: date) -> bool:
    """The record carries the local date; a UTC runner trails it for up to two hours."""

    return -1 <= (today - resolved).days <= MAX_AGE_DAYS


def test_the_pins_were_re_resolved_within_six_months():
    resolved = date.fromisoformat(json.loads(RECORD.read_text(encoding="utf-8"))["resolved"])
    age = (date.today() - resolved).days
    assert _fresh(resolved, date.today()), (
        f"base images last re-resolved {resolved} ({age} days ago, limit {MAX_AGE_DAYS}) - run"
        " python3 tools/artifact-store/pin-images.py pin --refresh, rebuild, run the gates, commit"
    )


def test_the_clock_tolerates_a_utc_runner_and_stops_after_six_months():
    day = date(2026, 11, 21)
    assert _fresh(day, date(2026, 11, 20))
    assert _fresh(day, date(2027, 5, 23))
    assert not _fresh(day, date(2027, 5, 24))
    assert not _fresh(day, date(2026, 11, 19))


# ---------------------------------------------------------------- the parser

def test_stages_scratch_and_python_inside_a_run_are_no_images():
    text = (
        "# syntax=docker/dockerfile:1.7\n"
        "FROM scratch AS model\n"
        "FROM python:3.11-slim AS builder\n"
        "RUN --mount=type=bind,from=model,target=/m python -c \"import x; \\\n"
        "from backend import prompts\"\n"
        "RUN <<EOF\nFROM fake:1 AS y\nEOF\n"
        "FROM builder\n"
        "COPY --from=builder /a /b\n"
        "COPY --from=0 /a /b\n"
        "COPY --from=ghcr.io/astral-sh/uv:0.8.3 /uv /bin/uv\n"
        "RUN --mount=type=bind,from=busybox:1.36,target=/bb true\n"
        "FROM --platform=linux/amd64 nginx:1.27-alpine\n"
    )
    assert [ref for _i, ref in pin_images.image_references(text)] == [
        "docker/dockerfile:1.7",
        "python:3.11-slim",
        "ghcr.io/astral-sh/uv:0.8.3",
        "busybox:1.36",
        "nginx:1.27-alpine",
    ]


@pytest.mark.parametrize(
    "ref, expected",
    [
        ("python:3.11-slim", ("python", "3.11-slim", None)),
        ("localhost:5000/x/y:2@sha256:" + "a" * 64, ("localhost:5000/x/y", "2", "sha256:" + "a" * 64)),
        ("localhost:5000/x", ("localhost:5000/x", None, None)),
    ],
)
def test_split_reference_keeps_a_registry_port_out_of_the_tag(ref, expected):
    assert pin_images.split_reference(ref) == expected


@pytest.mark.parametrize(
    "name, expected",
    [
        ("python", ("registry-1.docker.io", "library/python")),
        ("nvidia/cuda", ("registry-1.docker.io", "nvidia/cuda")),
        ("docker.io/library/node", ("registry-1.docker.io", "library/node")),
        ("ghcr.io/astral-sh/uv", ("ghcr.io", "astral-sh/uv")),
        ("nvcr.io/nvidia/pytorch", ("nvcr.io", "nvidia/pytorch")),
    ],
)
def test_registry_repository(name, expected):
    assert pin_images.registry_repository(name) == expected


@pytest.mark.parametrize(
    "ref, fragment",
    [
        ("python:3.11-slim", "no @sha256"),
        ("python@sha256:" + "b" * 64, "lost its tag"),
        ("python:3.11-slim@sha256:" + "c" * 64, "records sha256:" + "b" * 64),
        ("node:24@sha256:" + "b" * 64, "not recorded"),
    ],
)
def test_reference_problems(ref, fragment):
    problems = pin_images.reference_problems(ref, {"python:3.11-slim": "sha256:" + "b" * 64})
    assert problems and fragment in problems[0]


# ------------------------------------------------------------- the resolver

class _Response(io.BytesIO):
    def __init__(self, body: bytes, headers: dict[str, str]):
        super().__init__(body)
        self.headers = Message()
        for key, value in headers.items():
            self.headers[key] = value


def _registry(manifest: bytes, named: str | None = None):
    calls = []

    def opener(request, timeout):
        calls.append(request)
        if request.full_url.startswith("https://auth.example/token"):
            return _Response(json.dumps({"token": "t0k"}).encode(), {})
        if request.get_header("Authorization") != "Bearer t0k":
            headers = Message()
            headers["WWW-Authenticate"] = 'Bearer realm="https://auth.example/token",service="reg",scope="repository:library/python:pull"'
            raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", headers, None)
        digest = named or "sha256:" + hashlib.sha256(manifest).hexdigest()
        return _Response(manifest, {"Docker-Content-Digest": digest})

    return opener, calls


def test_the_resolver_takes_an_anonymous_token_and_hashes_the_body():
    body = b'{"schemaVersion":2}'
    opener, calls = _registry(body)
    assert pin_images.resolve_digest("python:3.11-slim", opener) == "sha256:" + hashlib.sha256(body).hexdigest()
    assert calls[0].full_url == "https://registry-1.docker.io/v2/library/python/manifests/3.11-slim"
    assert "service=reg" in calls[1].full_url and "scope=repository%3Alibrary%2Fpython%3Apull" in calls[1].full_url
    assert "image.index" in calls[2].get_header("Accept")


def test_the_resolver_refuses_a_digest_its_body_does_not_hash_to():
    opener, _calls = _registry(b"{}", named="sha256:" + "0" * 64)
    with pytest.raises(pin_images.PinError, match="hashes to"):
        pin_images.resolve_digest("python:3.11-slim", opener)


def test_the_resolver_refuses_a_reference_without_tag():
    with pytest.raises(pin_images.PinError, match="keeps its tag"):
        pin_images.resolve_digest("python", lambda *a, **k: None)


def test_pin_rewrites_every_reference_and_keeps_the_day_unless_refreshed(tmp_path):
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    dockerfile = root / "sub" / "Dockerfile"
    dockerfile.write_text(
        "# syntax=docker/dockerfile:1.7\nFROM python:3.11-slim AS b\nCOPY --from=b /a /a\n"
        "COPY --from=ghcr.io/astral-sh/uv:0.8.3 /uv /bin/uv\n",
        encoding="utf-8",
    )
    record = tmp_path / "base-images.json"
    body = b'{"schemaVersion":2}'
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    opener, _calls = _registry(body)

    pin_images.pin(False, opener, roots=[("x", root)], record_path=record, today="2026-01-02", log=lambda m: None)
    text = dockerfile.read_text(encoding="utf-8")
    assert text == (
        f"# syntax=docker/dockerfile:1.7@{digest}\nFROM python:3.11-slim@{digest} AS b\nCOPY --from=b /a /a\n"
        f"COPY --from=ghcr.io/astral-sh/uv:0.8.3@{digest} /uv /bin/uv\n"
    )
    assert pin_images.check(roots=[("x", root)], record_path=record) == []
    assert json.loads(record.read_text())["resolved"] == "2026-01-02"

    pin_images.pin(False, opener, roots=[("x", root)], record_path=record, today="2026-03-04", log=lambda m: None)
    assert json.loads(record.read_text())["resolved"] == "2026-01-02", "a plain pin is no re-resolve"
    assert dockerfile.read_text(encoding="utf-8") == text
    pin_images.pin(True, opener, roots=[("x", root)], record_path=record, today="2026-03-04", log=lambda m: None)
    assert json.loads(record.read_text())["resolved"] == "2026-03-04"


def test_no_registry_request_names_a_product():
    body = b'{"schemaVersion":2}'
    opener, calls = _registry(body)
    pin_images.resolve_digest("python:3.11-slim", opener)
    assert {request.get_header("User-agent") for request in calls} == {"pin-images/1"}
