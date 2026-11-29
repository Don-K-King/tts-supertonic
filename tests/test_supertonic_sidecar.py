"""The /metrics sidecar of the supertonic image against the metrics contract.

`docker/supertonic/metrics_sidecar.py` runs beside `supertonic serve` in the same
container; the consumer reads its families by name. contract/metrics.txt is the
contract the build daemon also checks a built image against: a missing file
fails, it never skips.
"""

import importlib.util
import json
import re
import socket
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SIDECAR = REPO / "docker" / "supertonic" / "metrics_sidecar.py"
CONTRACT = REPO / "contract" / "metrics.txt"


def _load_sidecar():
    spec = importlib.util.spec_from_file_location("supertonic_metrics_sidecar", SIDECAR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sidecar = _load_sidecar()


def _parse(text):
    """{name: {"type", "help", "value"}} from Prometheus text without labels."""
    families = {}
    for line in text.splitlines():
        if line.startswith("# HELP "):
            name, _, help_text = line[len("# HELP ") :].partition(" ")
            families.setdefault(name, {})["help"] = help_text
        elif line.startswith("# TYPE "):
            name, _, kind = line[len("# TYPE ") :].partition(" ")
            families.setdefault(name, {})["type"] = kind
        elif line and not line.startswith("#"):
            name, _, value = line.partition(" ")
            families.setdefault(name, {})["value"] = float(value)
    return families


def _fake_cgroup(root, peak=True):
    (root / "cpu.stat").write_text(
        "usage_usec 4410750000\nuser_usec 4000000000\nsystem_usec 410750000\n"
    )
    (root / "memory.current").write_text("1600000000\n")
    if peak:
        (root / "memory.peak").write_text("2100000000\n")
    return root


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_exposition_from_fake_cgroup(tmp_path):
    families = _parse(sidecar.render(_fake_cgroup(tmp_path), up=1))

    assert families["supertonic_up"]["value"] == 1.0
    assert families["cgroup_cpu_seconds_total"]["value"] == 4410.75
    assert families["cgroup_memory_bytes"]["value"] == 1600000000.0
    assert families["cgroup_memory_peak_bytes"]["value"] == 2100000000.0

    # A kernel without memory.peak must read as "not measured", not as a zero peak.
    without_peak = tmp_path / "no-peak"
    without_peak.mkdir()
    families = _parse(sidecar.render(_fake_cgroup(without_peak, peak=False), up=1))
    assert "cgroup_memory_peak_bytes" not in families
    assert families["cgroup_memory_bytes"]["value"] == 1600000000.0


class _Health(BaseHTTPRequestHandler):
    status = 200

    def do_GET(self):
        self.send_response(self.status)
        self.end_headers()

    def log_message(self, format, *args):
        pass


def test_health_gauge_zero_when_serve_unreachable(tmp_path):
    refused = f"http://127.0.0.1:{_free_port()}/v1/health"
    up = sidecar.probe_health(refused, timeout=1.0)
    assert up == 0
    assert "supertonic_up 0.0" in sidecar.render(tmp_path, up).splitlines()

    # Control: the same probe gives 1 against a 2xx route and 0 against a 503,
    # so the 0 above is the unreachable case and not a probe that always fails.
    for status, expected in ((200, 1), (503, 0)):
        handler = type("Health", (_Health,), {"status": status})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/v1/health"
            assert sidecar.probe_health(url, timeout=2.0) == expected
        finally:
            server.shutdown()
            server.server_close()


def test_names_match_the_metrics_contract(tmp_path):
    assert CONTRACT.is_file(), f"{CONTRACT} is missing"
    contract = _parse(CONTRACT.read_text(encoding="utf-8"))

    # Scraped over HTTP from the real server, so the route and the content type are
    # proven along with the names.
    server = sidecar.make_server(0, _fake_cgroup(tmp_path), host="127.0.0.1")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/metrics"
        with urllib.request.urlopen(url, timeout=5) as response:
            content_type = response.headers["Content-Type"]
            served = _parse(response.read().decode("utf-8"))
    finally:
        server.shutdown()
        server.server_close()

    assert content_type.startswith("text/plain; version=0.0.4")
    assert sorted(served) == sorted(contract)
    for name, family in contract.items():
        assert served[name]["type"] == family["type"], name
        assert served[name]["help"] == family["help"], name


def test_dockerfile_starts_sidecar_and_execs_serve():
    dockerfile = SIDECAR.parent / "Dockerfile"
    lines = dockerfile.read_text(encoding="utf-8").splitlines()

    assert "COPY metrics_sidecar.py /usr/local/bin/metrics_sidecar.py" in lines
    assert "7789" in next(line for line in lines if line.startswith("EXPOSE ")).split()

    cmd = json.loads(next(line for line in lines if line.startswith("CMD "))[4:])
    assert cmd[:2] == ["sh", "-c"]
    script = cmd[2]
    # Backgrounded BEFORE the exec: whatever follows `exec` never runs, and
    # without `exec` the shell, not the service, would receive the stop signal.
    sidecar_at = script.index("python3 /usr/local/bin/metrics_sidecar.py &")
    assert sidecar_at < script.index("exec supertonic serve")
    assert "--port 7788" in script


def test_every_family_is_the_services_or_the_containers(tmp_path):
    """Family names carry no deployment prefix: supertonic_* for the service, cgroup_* for
    the container (the same cgroup_* names as the other speech services)."""

    families = re.findall(r"(?m)^# TYPE (\S+) \S+$", CONTRACT.read_text(encoding="utf-8"))
    assert families
    assert [f for f in families if not re.match(r"(supertonic|cgroup)_[a-z_]+$", f)] == []
    assert set(families) == set(_parse(sidecar.render(_fake_cgroup(tmp_path), up=1)))
