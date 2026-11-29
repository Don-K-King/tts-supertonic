#!/usr/bin/env bash
# Repository gate, run by .githooks/pre-push: pytest, ruff, the artefact store
# verified without network, then gitleaks over an export of HEAD and over the
# history. Ruff and gitleaks read `git archive HEAD`, never the checkout (it holds
# the store and local files). pytest runs in a clean clone checked out at HEAD:
# the wheel-build tests read the history, which an archive does not carry.
# The tests run in a throwaway venv of python 3.12 (the image's interpreter): the
# runtime packages of pyproject.toml [serve] out of this checkout's store
# (supertonic-wheels-cp312, --no-index), the test tools of the hash lock
# requirements-test.txt out of the uv cache (offline). supertonic itself is never
# installed - the tests import the clone's source; the wheel tests get a wheel
# built from HEAD by tools/build-wheel.sh. A skipped test fails the gate: a
# missing prerequisite must fail, never skip.
# Never `gitleaks dir .` in the checkout - that ignores .gitignore and would read
# the store.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMPROOT="$(cd "${TMPDIR:-/tmp}" && pwd -P)"
PYTHON="${PYTHON:-python3}"
STORE="$ROOT/artifact-store"
WHEELS="$STORE/python/supertonic-wheels-cp312"
MODEL="$STORE/supertonic/supertone-supertonic-3-724fb5abbf55"
WORK=""

rm_own() {
  [ -n "${1:-}" ] || return 0
  case "$1" in
    "$TMPROOT"/tts-supertonic-check.??????????) rm -rf -- "$1" ;;
    *) echo "refusing to delete unexpected path: $1" >&2 ;;
  esac
}
trap 'rm_own "$WORK"' EXIT

for tool in git ruff gitleaks uv "$PYTHON"; do
  command -v "$tool" >/dev/null || { echo "$tool not installed" >&2; exit 2; }
done
for dir in "$WHEELS" "$MODEL"; do
  [ -d "$dir" ] || { echo "store folder missing: $dir (tools/artifact-store/fetch.py ensure)" >&2; exit 2; }
done

HEAD_SHA="$(git -C "$ROOT" rev-parse HEAD)"
WORK="$(mktemp -d "$TMPROOT/tts-supertonic-check.XXXXXXXXXX")"
EXPORT="$WORK/export"
CLONE="$WORK/clone"
VENV="$WORK/venv"
mkdir "$EXPORT" "$WORK/wheel" "$WORK/tmp"
git -C "$ROOT" archive "$HEAD_SHA" | tar -x -C "$EXPORT"
git clone --quiet --no-local --no-checkout "$ROOT" "$CLONE"
git -C "$CLONE" checkout --quiet --detach "$HEAD_SHA"
echo "== HEAD $(git -C "$ROOT" rev-parse --short=12 HEAD): export and clone"

echo "== test venv (python 3.12, runtime packages from the store)"
export UV_OFFLINE=1 UV_NO_CONFIG=1 PYTHONDONTWRITEBYTECODE=1
PY312="$(uv python find 3.12)" || { echo "python 3.12 missing: uv python install 3.12" >&2; exit 2; }
"$PY312" -m venv "$VENV"
VIRTUAL_ENV="$VENV" uv pip install --quiet --no-index --find-links "$WHEELS" -r "$CLONE/pyproject.toml" --extra serve
VIRTUAL_ENV="$VENV" uv pip install --quiet --require-hashes --find-links "$WHEELS" -r "$CLONE/requirements-test.txt" || {
  echo "the test tools are not in the uv cache: run once with network:" \
    "uv pip install --python 3.12 --target \"\$(mktemp -d)\" --require-hashes -r requirements-test.txt" >&2
  exit 2
}
if "$VENV/bin/python" -I -c "import importlib.util, sys; sys.exit(importlib.util.find_spec('supertonic') is None)"; then
  echo "supertonic is installed in the test venv; the tests must import the source" >&2
  exit 2
fi

echo "== wheel of HEAD"
WHEEL="$(TMPDIR="$WORK/tmp" bash "$CLONE/tools/build-wheel.sh" --commit "$HEAD_SHA" \
  --build-wheels "$WHEELS" --build-lock "$CLONE/docker/supertonic/requirements-build.txt" \
  --out "$WORK/wheel" | cut -d' ' -f1)"
echo "built $(basename "$WHEEL")"

echo "== pytest"
(cd "$CLONE" && TMPDIR="$WORK/tmp" ARTIFACT_STORE="$STORE" \
  SUPERTONIC_TEST_MODEL="$MODEL" SUPERTONIC_WHEEL="$WHEEL" \
  SUPERTONIC_BUILD_LOCK="$CLONE/docker/supertonic/requirements-build.txt" \
  "$VENV/bin/python" -m pytest -q -rs -p no:cacheprovider tests) | tee "$WORK/pytest.out"
if grep -qE '[0-9]+ skipped' "$WORK/pytest.out"; then
  echo "check: a test skipped - a missing prerequisite must fail, never skip" >&2
  exit 1
fi

echo "== ruff"
(cd "$EXPORT" && ruff check --no-cache .)

echo "== artefact store, offline"
env ARTIFACT_STORE="$STORE" https_proxy=http://127.0.0.1:9 http_proxy=http://127.0.0.1:9 \
  HTTPS_PROXY=http://127.0.0.1:9 HTTP_PROXY=http://127.0.0.1:9 HF_HUB_OFFLINE=1 \
  "$PYTHON" -I "$EXPORT/tools/artifact-store/fetch.py" verify

echo "== gitleaks: export of HEAD"
# gitleaks dir resolves its path against the working directory: run it from inside.
(cd "$EXPORT" && gitleaks dir . --redact --no-banner --exit-code 1 --log-level warn)

echo "== gitleaks: history"
(cd "$ROOT" && gitleaks git . --redact --no-banner --exit-code 1 --log-level warn)

echo "check: ok"
