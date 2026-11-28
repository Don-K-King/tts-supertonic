# ============================================================================
# client-supertonic-cpu
# ----------------------------------------------------------------------------
# CPU-only TTS (ONNX Runtime, no CUDA, no GPU reservation). The card already
# carries three other speech models; adding a fourth model
# under VRAM pressure is a documented cause of sporadic HTTP 500.
#
# Model AND voice styles are baked in at BUILD time: the package is our build of
# supertonic 1.3.1 (sibling repository tts-supertonic, version 1.3.1+client.N),
# which never downloads - a missing onnx/ file is an error, not a fetch of
# 403 MB from Hugging Face. Every RUN carries --network=none. The build
# context is this directory (docker/supertonic), not the repository root -
# every caller passes it that way. The model itself comes from the named
# context supertonic-model: the snapshot in the repository's artifact-store,
# which the build engine and both compose files that build this image pass;
# the Python packages likewise from supertonic-wheels, one wheel per package
# of requirements.txt. The empty scratch stages stand in when a build runs
# without them, so such a build stops with that hint instead of pulling an
# image or reaching PyPI.
# ============================================================================
FROM scratch AS supertonic-model
FROM scratch AS supertonic-wheels

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# The package release (supertonic[serve]) lives in requirements.in.
ARG SUPERTONIC_MODEL=supertonic-3
# The commit the artifact-store folder holds (tools/artifact-store/manifest.json,
# item supertonic-3). The bake refuses it unless the installed package pins the
# same commit.
ARG SUPERTONIC_REVISION=724fb5abbf5502583fb520898d45929e62f02c0b

COPY requirements.txt /tmp/requirements.txt
RUN --network=none --mount=type=bind,from=supertonic-wheels,target=/wheels \
    test -n "$(find /wheels -maxdepth 1 -name '*.whl' -print -quit)" || { \
        echo "ERROR: build context supertonic-wheels is empty - build through the engine (tools/artifact-store/fetch.py contexts supertonic-cpu)"; \
        exit 1; }; \
    pip install --no-cache-dir --no-index --find-links /wheels --require-hashes -r /tmp/requirements.txt

COPY bake_supertonic.py /usr/local/bin/bake_supertonic.py

# chmod in the SAME layer, or the copy doubles the image size: the build runs
# as root while the compose files pin uid 1000 via `user:`, and an unreadable
# model directory is a start-up crash rather than a warning. model.sha256 is
# bind-mounted, not copied: the bake checks every baked file against it and it
# stays in no layer; MODEL_NOTICE.txt (licence paragraph 4a) ends up beside the model.
RUN --network=none --mount=type=bind,from=supertonic-model,target=/store/model \
    --mount=type=bind,source=model.sha256,target=/tmp/model.sha256 \
    --mount=type=bind,source=MODEL_NOTICE.txt,target=/tmp/MODEL_NOTICE.txt \
    /bin/bash -c 'set -euo pipefail; \
        python3 /usr/local/bin/bake_supertonic.py "${SUPERTONIC_MODEL}" /opt/baked-models /store/model "${SUPERTONIC_REVISION}" \
            /tmp/model.sha256 /tmp/MODEL_NOTICE.txt; \
        du -sh /opt/baked-models; \
        chmod -R a+rX /opt/baked-models'

# SUPERTONIC_CACHE_DIR is consulted on every code path and names the model
# directory itself. A compose file that sets it elsewhere points the service at
# an empty directory; the package refuses to download, so the service never
# turns healthy - keep it here.
#
# HF_HOME stays unset on purpose: nothing downloads any more, and pointing it at
# a root-owned directory only creates a PermissionError once a deployment pins a
# non-root uid.
ENV SUPERTONIC_MODEL=${SUPERTONIC_MODEL} \
    SUPERTONIC_CACHE_DIR=/opt/baked-models/supertonic3 \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    HF_DATASETS_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    DO_NOT_TRACK=1

# Proof, not promise: load the baked snapshot with downloads disabled and count
# the voices. A snapshot that is present but unusable fails the BUILD here
# instead of the first request.
RUN --network=none python3 -c "\
from supertonic import TTS; \
tts = TTS(model='${SUPERTONIC_MODEL}', auto_download=False); \
names = tts.voice_style_names; \
print('[supertonic-build] offline load OK, voices:', ', '.join(names)); \
assert len(names) >= 10, names"

# Proof that the installed package is our offline build: the version the lock
# pins, no Hugging Face or HTTP client installed, download_model refuses, and
# the server has no CDN-backed /docs or /redoc page but serves /v1/audio/speech.
RUN --network=none python3 -c "\
import importlib.util, re, unittest, supertonic, supertonic.loader, supertonic.server; \
pin = re.search(r'(?m)^supertonic==(\S+)', open('/tmp/requirements.txt').read()).group(1); \
assert supertonic.__version__ == pin, (supertonic.__version__, pin); \
found = [m for m in ('huggingface_hub', 'httpx', 'httpx2') if importlib.util.find_spec(m)]; \
assert not found, found; \
unittest.TestCase().assertRaises(supertonic.loader.DownloadDisabledError, supertonic.loader.download_model, '/nonexistent'); \
app = supertonic.server.create_app(model='${SUPERTONIC_MODEL}'); \
paths = {getattr(r, 'path', None) for r in app.router.routes}; \
assert not paths & {'/docs', '/docs/oauth2-redirect', '/redoc'}, paths; \
assert '/v1/audio/speech' in app.openapi()['paths']; \
print('[supertonic-build] offline package OK:', supertonic.__version__)"

# /metrics on 7789: `supertonic serve` has no route of ours, so a second process
# (standard library only) reports the container's cgroup and mirrors the health
# route. Copied AFTER the model layers, so a sidecar change never re-bakes 403 MB.
COPY metrics_sidecar.py /usr/local/bin/metrics_sidecar.py

EXPOSE 7788 7789

# `exec` keeps `supertonic serve` at PID 1, so the stop signal reaches the
# service and the container's end takes the backgrounded sidecar along - no
# init needed.
CMD ["sh", "-c", "python3 /usr/local/bin/metrics_sidecar.py & exec supertonic serve --host 0.0.0.0 --port 7788 --model \"$SUPERTONIC_MODEL\""]
