"""The service contract under contract/: what the build daemon's contract verb checks.

http.json (routes with status and answer fields), health.json (health route and
the sidecar's metrics port), metrics.txt (metric families) and baked.json (what
the image must carry) are the sources the daemon judges a built image by. These
cases hold them to the server, the Dockerfile, the sidecar and the store manifest
of this commit, so a contract cannot promise what the service does not answer,
and http.md stays the rendering of the JSON files. The app is the real
supertonic.server app on the real supertonic-3 snapshot (conftest.py links it
from the store into a session directory): no network, nothing written outside
that directory and tmp_path.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from supertonic.server import create_app

REPO = Path(__file__).resolve().parents[1]
CONTRACT = REPO / "contract"
RENDER = REPO / "tools" / "render-contract.py"
MANIFEST = REPO / "tools" / "artifact-store" / "manifest.json"
RECIPE = REPO / "docker" / "supertonic"
DOCKERFILE = RECIPE / "Dockerfile"
SIDECAR = RECIPE / "metrics_sidecar.py"
MODEL_DIR = "/opt/baked-models/supertonic3"


def _json(name: str) -> dict:
    return json.loads((CONTRACT / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def client():
    """The app `supertonic serve --model supertonic-3` runs, with its lifespan
    (the model load) done once for the module."""

    with TestClient(create_app(model="supertonic-3")) as test_client:
        yield test_client


def _answer_fields(response) -> set[str]:
    try:
        document = response.json()
    except ValueError:
        return set()
    if isinstance(document, list):
        document = document[0] if document else {}
    return set(document or {})


def test_every_contract_file_is_present():
    for name in ("http.json", "http.md", "health.json", "metrics.txt", "baked.json"):
        assert (CONTRACT / name).is_file(), f"contract/{name} is missing"


def test_the_ports_are_the_ones_the_image_serves_and_exposes():
    text = DOCKERFILE.read_text(encoding="utf-8")
    port = _json("http.json")["port"]
    metrics_port = _json("health.json")["metrics_port"]
    assert re.search(rf"--port {port}\b", text)
    assert re.search(rf"(?m)^EXPOSE {port} {metrics_port}$", text)
    sidecar = SIDECAR.read_text(encoding="utf-8")
    assert f'"CLIENT_SIDECAR_PORT", "{metrics_port}"' in sidecar
    assert f'HEALTH_URL = "http://127.0.0.1:{port}{_json("health.json")["path"]}"' in sidecar


def test_every_route_answers_with_the_declared_status_and_fields(client):
    """Requested as the daemon requests them: a JSON body where one is given."""

    routes = _json("http.json")["routes"]
    assert routes, "http.json lists no routes"
    for route in routes:
        method = route.get("method", "GET")
        response = client.request(method, route["path"], json=route.get("body"))
        assert response.status_code == route.get("status", 200), (route, response.content[:200])
        fields = route.get("fields", [])
        if fields:
            assert set(fields) <= _answer_fields(response), (route, response.content[:200])
        if route.get("status", 200) == 200 and method == "POST":
            assert response.headers["content-type"].startswith("audio/"), route
            assert len(response.content) > 1000, route


def test_the_health_route_answers_200_with_its_fields(client):
    health = _json("health.json")
    response = client.get(health["path"])
    assert response.status_code == 200
    assert set(health.get("fields", [])) <= _answer_fields(response)
    assert response.json()["status"] == "ok"


def test_the_health_route_is_the_one_the_compose_healthcheck_reads():
    compose = (REPO / "compose.example.yml").read_text(encoding="utf-8")
    port = _json("http.json")["port"]
    assert f"http://127.0.0.1:{port}{_json('health.json')['path']}" in compose


def test_the_metrics_contract_names_its_families_on_type_lines():
    """The daemon reads family names from `# TYPE` lines only when there are any."""

    families = re.findall(r"(?m)^# TYPE (\S+) \S+$", (CONTRACT / "metrics.txt").read_text(encoding="utf-8"))
    assert len(families) == len(set(families)) == 4


def _model_files() -> dict[str, str]:
    (item,) = [i for i in json.loads(MANIFEST.read_text(encoding="utf-8"))["items"] if i["name"] == "supertonic-3"]
    return {f"{MODEL_DIR}/{entry['path']}": entry["sha256"] for entry in item["files"]}


def _copied_files() -> dict[str, Path]:
    """Container path -> recipe file, for every plain `COPY <file> <dest>`."""

    copied: dict[str, Path] = {}
    for line in DOCKERFILE.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if parts[:1] != ["COPY"] or any(p.startswith("--") for p in parts[1:]) or len(parts) != 3:
            continue
        copied[parts[2]] = RECIPE / parts[1]
    return copied


def test_every_baked_entry_is_checkable_and_true_for_this_commit():
    """A file entry is a model file with the sha256 the store pins, the notice the
    bake places beside it, or a file the Dockerfile copies with that sha256."""

    entries = _json("baked.json")["entries"]
    assert entries, "baked.json lists nothing"
    pinned = _model_files()
    copied = _copied_files()
    notice = RECIPE / "MODEL_NOTICE.txt"
    for entry in entries:
        path = entry["path"]
        assert path.startswith("/"), entry
        assert ("sha256" in entry) != ("min_count" in entry), entry
        if "min_count" in entry:
            assert isinstance(entry["min_count"], int) and entry["min_count"] >= 1, entry
            prefix = path.rstrip("/") + "/"
            inside = {p for p in pinned if p.startswith(prefix) and "/" not in p[len(prefix):]}
            assert len(inside) >= entry["min_count"], (path, len(inside))
        elif path in pinned:
            assert entry["sha256"] == pinned[path], path
        elif path == f"{MODEL_DIR}/MODEL_NOTICE.txt":
            assert entry["sha256"] == hashlib.sha256(notice.read_bytes()).hexdigest(), path
        else:
            assert path in copied, f"{path}: neither a model file nor COPYed by the Dockerfile"
            assert entry["sha256"] == hashlib.sha256(copied[path].read_bytes()).hexdigest(), path
    paths = {entry["path"] for entry in entries}
    for required in ("duration_predictor.onnx", "text_encoder.onnx", "vector_estimator.onnx", "vocoder.onnx",
                     "tts.json", "unicode_indexer.json"):
        assert f"{MODEL_DIR}/onnx/{required}" in paths, required


def test_the_baked_model_folder_is_the_one_the_image_serves():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert f"SUPERTONIC_CACHE_DIR={MODEL_DIR}" in text
    assert "/opt/baked-models /store/model" in text


def test_http_md_is_the_rendering_of_the_json_files():
    done = subprocess.run(
        [sys.executable, "-I", str(RENDER), "--stdout"], capture_output=True, text=True, check=False, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout == (CONTRACT / "http.md").read_text(encoding="utf-8"), (
        "contract/http.md is stale - run python3 tools/render-contract.py"
    )
