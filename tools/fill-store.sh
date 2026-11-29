#!/usr/bin/env bash
# Fills this checkout's artefact store (ARTIFACT_STORE, default artifact-store/) for the tests and
# the image, with network, once: `fetch.py ensure` downloads every file the manifest pins by URL and
# checks its sha256, then each file recorded as built_from (our own wheel) is built at its recorded
# commit with tools/build-wheel.sh into its store folder, and a second `fetch.py ensure` checks it
# against its pin. The first ensure exits 1 while a built file is missing (it names it) - that exit
# is tolerated because the second ensure retries every download and must exit 0.
# Builds read the commit from the history: a clone without it fails at build-wheel.sh.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
FETCH="$ROOT/tools/artifact-store/fetch.py"
MANIFEST="$ROOT/tools/artifact-store/manifest.json"
STORE="${ARTIFACT_STORE:-$ROOT/artifact-store}"

echo "== fill-store: download the pinned files"
"$PYTHON" -I "$FETCH" ensure || echo "fill-store: ensure left files to build"

# One line per built file: <store folder> <file> <repo> <command> <commit> <build lock>
BUILT="$("$PYTHON" -I -c '
import json, sys
for item in json.load(open(sys.argv[1], encoding="utf-8"))["items"]:
    for entry in item.get("files", []):
        origin = entry.get("built_from")
        if origin:
            print(item["dir"], entry["path"], origin["repo"], origin["command"], origin["commit"], origin["build_lock"])
' "$MANIFEST")"

while read -r dir file repo command commit lock; do
  [ -n "$dir" ] || continue
  if [ -f "$STORE/$dir/$file" ]; then
    continue
  fi
  echo "== fill-store: build $file from $commit"
  (cd "$ROOT/$repo" && bash "$command" --commit "$commit" --build-wheels "$STORE/$dir" \
    --build-lock "$ROOT/$lock" --out "$STORE/$dir")
done <<< "$BUILT"

echo "== fill-store: verify every pinned file"
"$PYTHON" -I "$FETCH" ensure
echo "fill-store: ok"
