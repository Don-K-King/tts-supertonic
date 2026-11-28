#!/usr/bin/env bash
# Recompiles the Supertonic image's two locks and pins one wheel per locked
# package into the artefact store (item supertonic-wheels-cp312), from which
# docker/supertonic/Dockerfile installs with --no-index. The package supertonic
# itself is OUR wheel: built from the HEAD commit of this repository (its
# tracked files must be committed) by tools/build-wheel.sh, with the build tools
# of docker/supertonic/requirements-build.txt; the manifest records it with
# built_from instead of a URL. Its bytes depend on the package inputs and that
# build lock only (build-wheel.sh dates it by the last commit touching the
# inputs), so a re-lock without a change there re-pins the stored wheel; a
# changed package needs a new version in pyproject.toml first.
#
# Order: (1) build lock; (2) its wheels, hash-checked, into a scratch folder;
# (3) our wheel; (4) the runtime lock, uv finding our wheel through
# UV_FIND_LINKS - a scratch folder holding that one wheel, so no other pin can
# move, and an environment variable rather than --find-links, so the lock
# header records no checkout path; (5) pin-wheels over both locks.
# The interpreter is the one of its base image (python:3.12-slim); glibc 2.36
# like the backend, so the wheels also run should that tag move back to Debian
# 12. Needs uv, pip, git and the network. Extra arguments go to every
# `uv pip compile` (e.g. --upgrade); --upgrade also records today as the
# wheelhouse's resolve day.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
REPO_DIR="$(pwd)"

PYTHON_VERSION="3.12"
UV_FLAGS=(--universal --python-version "${PYTHON_VERSION}" --generate-hashes --quiet "$@")
BUILD_LOCK="docker/supertonic/requirements-build.txt"

# The day the six-month clock of tests/test_python_locks.py counts from: only a
# full --upgrade re-resolves every pin, so only it moves the recorded day.
RESOLVED=()
for arg in "$@"; do
    if [[ "${arg}" == "--upgrade" || "${arg}" == "-U" ]]; then
        RESOLVED=(--resolved "$(date +%F)")
    fi
done

# Inside the build context, so the lock headers record the same relative paths
# the image sees.
(
    cd docker/supertonic
    uv pip compile "${UV_FLAGS[@]}" requirements-build.in -o requirements-build.txt
)

if [ -n "$(git -C "${REPO_DIR}" status --porcelain --untracked-files=no)" ]; then
    echo "ERROR: ${REPO_DIR} has uncommitted changes - the wheel is built from a commit" >&2
    exit 1
fi
COMMIT="$(git -C "${REPO_DIR}" rev-parse HEAD)"

work="$(mktemp -d "${TMPDIR:-/tmp}/lock-supertonic.XXXXXX")"
trap 'rm -rf "${work:?}"' EXIT
python3 -m pip download --quiet --no-deps --only-binary=:all: --require-hashes \
    -r "${BUILD_LOCK}" -d "${work}/build-wheels"
built="$(bash "${REPO_DIR}/tools/build-wheel.sh" --commit "${COMMIT}" \
    --build-wheels "${work}/build-wheels" --build-lock "${BUILD_LOCK}" --out "${work}/own")"
read -r WHEEL _size _sha256 <<<"${built}"
echo "[lock-supertonic] built ${built}"

(
    cd docker/supertonic
    UV_FIND_LINKS="${work}/own" uv pip compile "${UV_FLAGS[@]}" requirements.in -o requirements.txt
)

python3 tools/artifact-store/fetch.py pin-wheels \
    --name supertonic-wheels-cp312 --dir python/supertonic-wheels-cp312 \
    --target supertonic-cpu --context supertonic-wheels \
    --lock "${BUILD_LOCK}" \
    --lock docker/supertonic/requirements.txt \
    --built "supertonic=${WHEEL}@${COMMIT}" --built-lock "${BUILD_LOCK}" --built-repo "${REPO_DIR}" \
    --python "${PYTHON_VERSION}" --glibc 2.36 "${RESOLVED[@]}"
