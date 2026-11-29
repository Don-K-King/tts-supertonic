"""compose.example.yml: the one-service example a reader copies to start the service.

One service, reached by its clients over one external network, no host port
(the style routes import and delete voice styles without authentication), a
locally built image without a registry host, a non-root user, the healthcheck
on the route and port the contract names, the imported styles on a mount, and
only variables the service or its interpreter reads - a misspelt name is
silently ignored and leaves the reader on a default. SUPERTONIC_CACHE_DIR stays
unset: the image points it at the baked model, and a mounted path would hide
it. The tests read files and write nothing.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "compose.example.yml"
HEALTH = ROOT / "contract" / "health.json"
HTTP = ROOT / "contract" / "http.json"
DOCKERFILE = ROOT / "docker" / "supertonic" / "Dockerfile"
READERS = sorted((ROOT / "supertonic").rglob("*.py"))
READ = re.compile(r"""os\.(?:getenv|environ\.get)\(\s*['"]([A-Z][A-Z0-9_]*)['"]|os\.environ\[\s*['"]([A-Z][A-Z0-9_]*)['"]""")
ENV_NAME = re.compile(r"^(?:ENV\s+|\s+)([A-Z][A-Z0-9_]*)=", re.MULTILINE)
# Read by the Python interpreter itself, not by the package.
INTERPRETER = {"PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE"}


def _compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _service() -> dict:
    services = _compose()["services"]
    assert len(services) == 1, sorted(services)
    return next(iter(services.values()))


def _variables_the_image_reads() -> set[str]:
    names: set[str] = set()
    for path in READERS:
        names |= {a or b for a, b in READ.findall(path.read_text(encoding="utf-8"))}
    return names | set(ENV_NAME.findall(DOCKERFILE.read_text(encoding="utf-8"))) | INTERPRETER


def test_the_example_runs_exactly_one_service():
    assert len(_compose()["services"]) == 1


def test_the_service_publishes_no_host_port():
    service = _service()
    assert "ports" not in service
    assert "network_mode" not in service


def test_the_service_exposes_the_contract_port_only():
    port = json.loads(HTTP.read_text(encoding="utf-8"))["port"]
    assert [str(p) for p in _service()["expose"]] == [str(port)]


def test_the_service_is_on_the_one_external_network():
    networks = _compose()["networks"]
    assert list(_service()["networks"]) == list(networks)
    assert len(networks) == 1 and all(spec.get("external") is True for spec in networks.values())


def test_the_image_is_a_local_build_without_a_registry_host():
    image = _service()["image"]
    assert re.fullmatch(r"supertonic-cpu:\$\{SUPERTONIC_IMAGE_TAG:-local\}", image), image
    assert _service()["build"]["context"] == "docker/supertonic"


def test_the_service_runs_as_a_non_root_user():
    user = _service()["user"]
    defaults = re.fullmatch(r"\$\{SUPERTONIC_UID:-(\d+)\}:\$\{SUPERTONIC_GID:-(\d+)\}", user)
    assert defaults and "0" not in defaults.groups(), user


def test_the_container_gains_no_privileges():
    assert "no-new-privileges:true" in _service().get("security_opt", [])


def test_the_healthcheck_reads_the_contract_route_on_the_contract_port():
    path = json.loads(HEALTH.read_text(encoding="utf-8"))["path"]
    port = json.loads(HTTP.read_text(encoding="utf-8"))["port"]
    test = " ".join(_service()["healthcheck"]["test"])
    assert f"http://127.0.0.1:{port}{path}'" in test, test


def test_every_variable_is_one_the_image_reads():
    environment = _service()["environment"]
    assert isinstance(environment, dict)
    assert sorted(set(environment) - _variables_the_image_reads()) == []


def test_the_reader_list_finds_the_known_names():
    """Guards the helper above: an empty or broken scan would pass any name."""

    names = _variables_the_image_reads()
    assert {"SUPERTONIC_CUSTOM_STYLES_DIR", "SUPERTONIC_CACHE_DIR", "HF_HUB_OFFLINE", "PYTHONUNBUFFERED"} <= names
    assert "SUPERTONIC_CUSTOM_STYLE_DIR" not in names


def test_the_baked_model_directory_is_left_to_the_image():
    assert "SUPERTONIC_CACHE_DIR" not in _service()["environment"]


def test_the_imported_styles_live_on_a_mount():
    target = _service()["environment"]["SUPERTONIC_CUSTOM_STYLES_DIR"]
    assert target in [entry.split(":")[1] for entry in _service()["volumes"]]
