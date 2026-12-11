# supertonic (offline build)

The Python text-to-speech package `supertonic` 1.3.1 by Supertone Inc., maintained here after
upstream archived it, and the CPU image `supertonic-cpu` that serves it (`docker/supertonic/`,
`compose.example.yml`). The image installs the wheel built from this repository.

| What | Where |
|---|---|
| Provenance, deviations from 1.3.1 | `UPSTREAM.md` |
| Who owns what, model licence | `NOTICE.md`, `LICENSE`, `weights/LICENSE-OpenRAIL-M.txt`, `docker/supertonic/MODEL_NOTICE.txt` |
| Model checksums (supertonic-3, 26 files) | `weights/supertonic-3.sha256` - the files live in the artefact store (`tools/artifact-store/`) |
| Routes and metrics the image is checked against | `contract/http.md`, `contract/metrics.txt` |
| Operations guide (German) | `docs/betrieb.md` |

This build has no network path: `download_model` and `supertonic download` refuse, `huggingface-hub`
is no dependency, and the server has no `/docs` or `/redoc` page. A missing model is an error.
Version: `1.3.1+offline.N`.

## Artefact store

```sh
tools/fill-store.sh
```

Fills `artifact-store/` (gitignored, never in a build context) once, with network: the model
snapshot and every wheel the image installs, each by its pinned URL and sha256
(`tools/artifact-store/manifest.json`), and our own wheel, rebuilt from the commit the manifest
records and checked against its pin. `tools/artifact-store/fetch.py verify` checks the store
without network; `fetch.py contexts supertonic-cpu` prints the two build contexts.

### Modelle lokal (Deutsch)

| Frage | Antwort |
|---|---|
| Wo liegt das Modell? | `artifact-store/supertonic/supertone-supertonic-3-724fb5abbf55/` (26 Dateien), die Wheels unter `artifact-store/python/supertonic-wheels-cp312/`. Revision, Grösse und sha256 jeder Datei stehen in `tools/artifact-store/manifest.json` |
| Kommt es auf GitHub? | Nie. `/artifact-store/` steht in `.gitignore`; der Ordner bleibt nur in diesem lokalen Checkout |
| Liegt es lokal vor | Der Docker-Build (`tools/artifact-store/fetch.py contexts supertonic-cpu`, so ruft ihn auch der Build-Daemon auf) nimmt es direkt aus dem Ordner und lädt nichts herunter |
| Fehlt eine Datei | Derselbe Aufruf lädt genau diese Datei einmal neu von Hugging Face (`Supertone/supertonic-3`; Wheels von PyPI), prüft Grösse und sha256 und legt sie im Ordner ab; ab dann gilt wieder die Zeile darüber. Ausnahme: unser eigenes Wheel hat keine Download-Quelle - fehlt es, bricht der Aufruf mit Exit 1 ab und `tools/fill-store.sh` baut es aus dem gepinnten Commit neu. Eine vorhandene Datei mit falschem sha256 bricht den Build ab und wird nie still überschrieben |
| Selbst prüfen | `python3 tools/artifact-store/fetch.py status` (vorhanden/fehlend), `verify` (sha256 aller Dateien) |

## Run

```sh
docker network create tts
docker compose -f compose.example.yml up -d --build
```

One service on the external network `tts`, no host port, port `7788` (`GET /v1/health`,
`POST /v1/tts`, `POST /v1/audio/speech`) and metrics on `7789`. The build reads the model and the
wheels from the store as named contexts and never downloads; every `RUN` step has `--network=none`.
Leave `SUPERTONIC_CACHE_DIR` unset: the image points it at the baked model.

## Tests

```sh
tools/check.sh
```

Runs every test in a clean clone of `HEAD`, in a throwaway Python 3.12 venv built offline from
this checkout's artefact store, with the model from the store's supertonic-3 folder and the test
tools of the hash lock `requirements-test.txt` from the uv cache. A skipped test fails the gate.
Then ruff, the store verified offline, and gitleaks over an export of `HEAD` and over the history.
Run on their own, the tests read the store named by `ARTIFACT_STORE` (default `artifact-store/`)
and the model named by `SUPERTONIC_TEST_MODEL` (default: the supertonic-3 folder of that store);
without a model the model tests are skipped with a reason.

## Continuous integration

`.github/workflows/tests.yml` runs on every push to `main`: actions pinned to commits, ruff and uv
from the hash lock `.github/ci-tools.txt`, gitleaks as a release binary checked by sha256, then
`tools/fill-store.sh` and `tools/check.sh`. Pins are watched by the clocks in
`tests/test_workflow_action_pins.py` and `tests/test_tool_pins.py`.

## Wheel

```sh
tools/build-wheel.sh --commit <sha> --build-wheels <wheel folder> --build-lock <hash lock> --out <dir>
```

Offline (`--no-index`), from `git archive <sha>`, build tools at the versions and hashes of the
build lock; two builds of one commit give the same sha256. A change to a wheel input
(`supertonic/`, `pyproject.toml`, `README.md`, `NOTICE.md`, `LICENSE`) needs a new version and a
re-pin of the store entry.

## Weights

```sh
python3 tools/weights.py verify <model folder>
```

Checks every file of `weights/supertonic-3.sha256` (size, sha256) in a folder; read-only.

## Licence

The code is MIT (`LICENSE`, `NOTICE.md`). The model `Supertone/supertonic-3` and its voice styles
are under the BigScience OpenRAIL-M licence and are not part of this repository; whoever passes on
the image passes on the model and its use restrictions (`docker/supertonic/MODEL_NOTICE.txt`).
