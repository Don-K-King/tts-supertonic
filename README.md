# supertonic (offline build)

The Python text-to-speech package `supertonic` 1.3.1 by Supertone Inc., maintained here after
upstream archived it, and the CPU image `supertonic-cpu` that serves it (`docker/supertonic/`,
`compose.example.yml`). The image installs the wheel built from this repository.

| What | Where |
|---|---|
| Provenance, deviations from 1.3.1 | `UPSTREAM.md` |
| Who owns what, model licence | `NOTICE.md`, `LICENSE`, `weights/LICENSE-OpenRAIL-M.txt` |
| Model checksums (supertonic-3, 26 files) | `weights/supertonic-3.sha256` - the files live in the artefact store (`tools/artifact-store/`) |

This build has no network path: `download_model` and `supertonic download` refuse, `huggingface-hub`
is no dependency, and the server has no `/docs` or `/redoc` page. A missing model is an error.
Version: `1.3.1+offline.N`.

## Tests

```sh
tools/check.sh
```

Runs every test in a clean clone of `HEAD`, in a throwaway Python 3.12 venv built offline from
this checkout's artefact store (`artifact-store/`, filled by `tools/artifact-store/fetch.py ensure`),
with the model from the store's supertonic-3 folder. A skipped test fails the gate. Run on their
own, the tests read the store named by `ARTIFACT_STORE` (default `artifact-store/`) and the model
named by `SUPERTONIC_TEST_MODEL` (default: the supertonic-3 folder of that store); without a model
the model tests are skipped with a reason.

## Wheel

```sh
tools/build-wheel.sh --commit <sha> --build-wheels <wheel folder> --build-lock <hash lock> --out <dir>
```

Offline (`--no-index`), from `git archive <sha>`, build tools at the versions and hashes of the
build lock; two builds of one commit give the same sha256.

## Weights

```sh
python3 tools/weights.py verify <model folder>
```

Checks every file of `weights/supertonic-3.sha256` (size, sha256) in a folder; read-only.
