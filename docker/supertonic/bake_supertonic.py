"""Bake the supertonic model snapshot into the image at BUILD time, from the store.

The target host has no internet access, and our supertonic build refuses to
download: with an onnx/ file missing, `supertonic serve` stops with
DownloadDisabledError (loader.py) and never turns healthy. The snapshot must
therefore be complete inside the image.

The build never downloads either: the supertonic-model build context is the
snapshot in the repository's artifact-store, fetched once at its pinned commit
and sha256-verified by tools/artifact-store/fetch.py. The commit that store
folder holds is passed in and must equal the one the INSTALLED package pins
(supertonic.config), so a package bump without a store bump fails here instead
of shipping a model the library was not tested against. The ten voice styles
M1-M5 / F1-F5 are part of that snapshot - there is no separate voice download.

The baked copy is then checked file by file against model.sha256 (sha256, size
and path of all 26 files, equal to the manifest - a gate holds them together),
so the image itself proves the model is unmodified and carries its LICENSE;
the licence's paragraph 4a notice (MODEL_NOTICE.txt) is placed beside it.

Usage: bake_supertonic.py <model> <target root> <store folder> <store revision>
                          <model.sha256> <MODEL_NOTICE.txt>
"""

import hashlib
import shutil
import sys
from pathlib import Path

from supertonic.config import get_model_config, get_model_revision

# Without these six the service stops with DownloadDisabledError and never
# turns healthy - so an incomplete snapshot must fail the build rather than ship.
REQUIRED = (
    "onnx/duration_predictor.onnx",
    "onnx/text_encoder.onnx",
    "onnx/vector_estimator.onnx",
    "onnx/vocoder.onnx",
    "onnx/tts.json",
    "onnx/unicode_indexer.json",
)


def verify(target: Path, checksums: Path) -> int:
    """Every file of the checksum list in ``target`` with its size and sha256; the byte total."""

    total = 0
    for line in checksums.read_text(encoding="utf-8").splitlines():
        digest, size, name = line.split("  ")
        path = target / name
        if not path.is_file() or path.stat().st_size != int(size):
            raise SystemExit(f"[supertonic-build] {name}: missing or not {size} bytes in {target}")
        sha256 = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(1 << 20):
                sha256.update(chunk)
        if sha256.hexdigest() != digest:
            raise SystemExit(f"[supertonic-build] {name}: sha256 {sha256.hexdigest()} != {digest}")
        total += int(size)
    return total


def main() -> None:
    model, target_root, source, store_revision = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
    checksums, notice = Path(sys.argv[5]), Path(sys.argv[6])

    config = get_model_config(model)
    revision = get_model_revision(model)
    if store_revision != revision:
        raise SystemExit(
            f"[supertonic-build] the store holds {config['repo']} @ {store_revision[:12]}, "
            f"the installed package pins {revision[:12]} - pin the new commit in "
            "tools/artifact-store/manifest.json and SUPERTONIC_REVISION together"
        )
    missing = [name for name in REQUIRED if not (source / name).is_file()]
    if missing:
        raise SystemExit(
            f"[supertonic-build] the supertonic-model context lacks {missing} - pass the "
            "folder that tools/artifact-store/fetch.py contexts supertonic-cpu names as "
            "build context supertonic-model (compose.example.yml: additional_contexts)"
        )
    # SUPERTONIC_CACHE_DIR names the model directory ITSELF, not its parent
    # (config.py::get_model_cache_dir), so the runtime env var must later point
    # at exactly this path.
    target = target_root / config["cache_dir"]
    print(f"[supertonic-build] baking {config['repo']} @ {revision[:12]} -> {target}", flush=True)
    shutil.copytree(source, target)
    if not (target / "LICENSE").is_file():
        raise SystemExit("[supertonic-build] the snapshot carries no LICENSE - it must ship with the model")
    total = verify(target, checksums)
    shutil.copyfile(notice, target / "MODEL_NOTICE.txt")
    files = len(checksums.read_text(encoding="utf-8").splitlines())
    print(f"[supertonic-build] model verified: {files} files, {total} bytes, LICENSE + MODEL_NOTICE.txt", flush=True)

    voices = sorted(p.stem for p in (target / "voice_styles").glob("*.json"))
    if not voices:
        raise SystemExit("[supertonic-build] snapshot carries no voice_styles/*.json")

    print(f"[supertonic-build] voices baked: {', '.join(voices)}", flush=True)
    print(f"[supertonic-build] model dir: {target}", flush=True)


if __name__ == "__main__":
    main()
