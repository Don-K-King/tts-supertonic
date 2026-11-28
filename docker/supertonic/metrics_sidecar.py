"""/metrics of the supertonic image: a second process beside `supertonic serve` (the
package's server, no route of ours) that reads the container's cgroup v2 files and mirrors GET /v1/health
as a gauge. Standard library only. The backend sampler reads these families BY NAME -
contract: tests/fixtures/metrics/supertonic_metrics.txt.
"""

import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HEALTH_URL = "http://127.0.0.1:7788/v1/health"
HEALTH_INTERVAL_SECONDS = 5.0
# Below the interval, so a hanging service never stacks probes behind each other.
HEALTH_TIMEOUT_SECONDS = 3.0

# (name, type, help, file, parser). An unreadable file drops its family, never a 0: a
# kernel without memory.peak must read as "not measured", not as an idle container.
_CGROUP_FAMILIES = (
    (
        "client_cgroup_cpu_seconds_total",
        "counter",
        "CPU seconds of the container, usage_usec of /sys/fs/cgroup/cpu.stat divided by 1e6.",
        "cpu.stat",
        lambda text: _usage_usec(text) / 1e6,
    ),
    (
        "client_cgroup_memory_bytes",
        "gauge",
        "Memory of the container now, /sys/fs/cgroup/memory.current.",
        "memory.current",
        lambda text: float(text.strip()),
    ),
    (
        "client_cgroup_memory_peak_bytes",
        "gauge",
        "Highest memory of the container, /sys/fs/cgroup/memory.peak.",
        "memory.peak",
        lambda text: float(text.strip()),
    ),
)

_state = {"up": 0}


def _usage_usec(text):
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key == "usage_usec":
            return float(value)
    raise ValueError("usage_usec missing from cpu.stat")


def probe_health(url=HEALTH_URL, timeout=HEALTH_TIMEOUT_SECONDS):
    """1 when the service answers 2xx, 0 for anything else (refused, timeout, 5xx)."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return 1 if 200 <= response.status < 300 else 0
    except Exception:
        return 0


def render(cgroup_root, up):
    """Exposition text: client_supertonic_up, then every readable cgroup family."""
    lines = [
        "# HELP client_supertonic_up 1 when supertonic serve answers its health route, 0 otherwise.",
        "# TYPE client_supertonic_up gauge",
        f"client_supertonic_up {float(up)!r}",
    ]
    for name, kind, help_text, filename, parse in _CGROUP_FAMILIES:
        try:
            value = parse((Path(cgroup_root) / filename).read_text(encoding="ascii"))
        except (OSError, ValueError):
            continue
        lines.append(
            f"# HELP {name} {help_text}\n# TYPE {name} {kind}\n{name} {value!r}"
        )
    return "\n".join(lines) + "\n"


def _health_loop():
    while True:
        _state["up"] = probe_health()
        time.sleep(HEALTH_INTERVAL_SECONDS)


def make_server(port, cgroup_root, host="0.0.0.0"):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?", 1)[0] != "/metrics":
                self.send_error(404)
                return
            body = render(cgroup_root, _state["up"]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        # One access line per scrape would bury the service's own log lines.
        def log_message(self, format, *args):
            pass

    return ThreadingHTTPServer((host, port), Handler)


def main():
    port = int(os.environ.get("CLIENT_SIDECAR_PORT", "7789"))
    cgroup_root = os.environ.get("CLIENT_CGROUP_ROOT", "/sys/fs/cgroup")
    threading.Thread(target=_health_loop, daemon=True).start()
    server = make_server(port, cgroup_root)
    print(f"[metrics-sidecar] /metrics on :{port}, cgroup {cgroup_root}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
