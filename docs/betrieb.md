# Betrieb

Betriebsleitfaden des Dienstes `supertonic-cpu`: Abbild, Bau, Gewichte, Laufzeitwerte, Routen und Fehlersuche. Quelle: Repository `tts-supertonic`. Die Routen im Einzelnen: [`contract/http.md`](../contract/http.md), die Messwerte: [`contract/metrics.txt`](../contract/metrics.txt).

## Abbild

- Rezept `docker/supertonic/Dockerfile`, Build-Kontext ist der Ordner `docker/supertonic`, nicht die Wurzel des Repositorys. Basis `python:3.12-slim`, per Digest festgeschrieben; nur CPU (ONNX Runtime, keine GPU-Reservierung).
- Das Abbild installiert das Wheel dieses Repositorys (Version aus `pyproject.toml`, Muster `1.3.1+offline.N`). Es lädt nie nach: `download_model` und `supertonic download` brechen ab, `huggingface-hub` ist keine Abhängigkeit, die Seiten `/docs` und `/redoc` gibt es nicht (sie laden von einem CDN).
- Modell `supertonic-3` und seine zehn Stimmen `M1`-`M5`, `F1`-`F5` stecken im Abbild unter `/opt/baked-models/supertonic3`. Der Start braucht kein Internet.
- Zwei Prozesse: `supertonic serve` auf Port `7788` (PID 1) und der Nebenprozess `metrics_sidecar.py` auf Port `7789` mit `GET /metrics` - `supertonic serve` hat keine eigene Messroute.

## Bau

Der Bau lädt nichts aus dem Internet: jeder `RUN`-Schritt trägt `--network=none`. Er braucht zwei benannte Build-Kontexte:

| Kontext | Inhalt |
|---|---|
| `supertonic-model` | der Schnappschuss `supertonic-3` (Eintrag `supertonic-3` in `tools/artifact-store/manifest.json`, gepinnter Commit und sha256 je Datei) |
| `supertonic-wheels` | ein Wheel je Paket des Hash-Locks `docker/supertonic/requirements.txt`, darunter das eigene Wheel; `pip` installiert mit `--no-index --require-hashes` |

- `tools/fill-store.sh` füllt den Artefaktspeicher `artifact-store/` (nie im Git, nie im Build-Kontext) einmal mit Netz: jede Datei über ihre gepinnte Adresse und sha256, dann das eigene Wheel, gebaut am Commit, den das Manifest nennt, und gegen seinen Pin geprüft. `fetch.py ensure` allein lädt nur und nennt für das eigene Wheel den Baubefehl. `fetch.py contexts supertonic-cpu` nennt die zwei Ordner als Zeilen `name=pfad`. Fehlt ein Kontext, bricht der Bau an dieser Stelle ab und nennt ihn.
- Der Bau prüft jede der 26 Modelldateien gegen `docker/supertonic/model.sha256` und legt `LICENSE` und den Lizenzhinweis `MODEL_NOTICE.txt` neben das Modell. Danach beweist er am installierten Paket: Modell lädt ohne Netz mit mindestens zehn Stimmen, Version gleich der Lock-Zeile, kein Hugging-Face- oder HTTP-Client installiert, der Download bricht ab, keine Doku-Seiten.
- Bau-Argumente: `SUPERTONIC_MODEL` (Vorgabe `supertonic-3`) und `SUPERTONIC_REVISION` (der Commit, den der Speicher hält); der Bau bricht ab, wenn das Paket einen anderen Commit pinnt.

Beispiel (die zwei Ordner sind die Zeilen, die `fetch.py contexts supertonic-cpu` ausgibt):

```bash
docker buildx build --load -f docker/supertonic/Dockerfile \
  --build-context supertonic-model=<ordner> \
  --build-context supertonic-wheels=<ordner> \
  -t supertonic-cpu:local docker/supertonic
```

`compose.example.yml` baut dasselbe mit `additional_contexts` direkt aus dem Speicher dieses Checkouts.

### Modelle lokal

| Frage | Antwort |
|---|---|
| Wo liegt das Modell? | `artifact-store/supertonic/supertone-supertonic-3-724fb5abbf55/` (26 Dateien), die Wheels unter `artifact-store/python/supertonic-wheels-cp312/`. Revision, Grösse und sha256 jeder Datei stehen in `tools/artifact-store/manifest.json` |
| Kommt es auf GitHub? | Nie. `/artifact-store/` steht in `.gitignore`; der Ordner bleibt nur in diesem lokalen Checkout |
| Liegt es lokal vor | Der Docker-Build (`tools/artifact-store/fetch.py contexts supertonic-cpu`, so ruft ihn auch der Build-Daemon auf) nimmt es direkt aus dem Ordner und lädt nichts herunter |
| Fehlt eine Datei | Derselbe Aufruf lädt genau diese Datei einmal neu von Hugging Face (`Supertone/supertonic-3`; Wheels von PyPI), prüft Grösse und sha256 und legt sie im Ordner ab; ab dann gilt wieder die Zeile darüber. Ausnahme: das eigene Wheel hat keine Download-Quelle - fehlt es, bricht der Aufruf mit Exit 1 ab und `tools/fill-store.sh` baut es aus dem gepinnten Commit neu. Eine vorhandene Datei mit falschem sha256 bricht den Build ab und wird nie still überschrieben |
| Selbst prüfen | `python3 tools/artifact-store/fetch.py status` (vorhanden/fehlend), `verify` (sha256 aller Dateien) |

Diese Tabelle steht hier und nicht im `README.md`: das `README.md` ist eine Eingabe des eigenen Wheels (`long_description`), jede Änderung daran verlangt eine neue Version, einen Neubau und einen neuen Pin.

## Das eigene Wheel

- `tools/build-wheel.sh --commit <40 hex> --build-wheels <ordner> --build-lock docker/supertonic/requirements-build.txt --out <ordner>` baut das Wheel aus `git archive <commit>`, ohne Netz, mit `setuptools` und `wheel` genau aus dem Bau-Lock. Zwei Bauten desselben Stands geben dieselbe sha256; der Zeitstempel kommt vom letzten Commit, der eine Eingabe des Wheels berührt (`supertonic/`, `pyproject.toml`, `README.md`, `NOTICE.md`, `LICENSE`).
- Das Manifest nennt das Wheel mit `built_from` (Commit, Befehl, Bau-Lock) statt mit einer Adresse. Fehlt die Datei im Speicher, baut `fetch.py` sie nicht selbst, sondern nennt den Befehl.
- `tools/artifact-store/lock-supertonic.sh` schreibt beide Locks neu und pinnt alle Wheels; das Skript braucht das Netz (Paketindex). Eine Änderung an einer Eingabe des Wheels braucht zuerst eine neue Version in `pyproject.toml`.

## Gewichte und Lizenz

- Modell `Supertone/supertonic-3`, Commit `724fb5ab`, BigScience OpenRAIL-M (`weights/LICENSE-OpenRAIL-M.txt`). Im Repository liegen nur die Prüfsummen (`weights/supertonic-3.sha256`); `python3 tools/weights.py verify <ordner>` prüft einen Modellordner, nur lesend.
- Wer das Abbild weitergibt, gibt das Modell weiter: Empfänger erhalten die Lizenz (liegt im Abbild neben dem Modell) und sind auf die Nutzungsbeschränkungen aus Anhang A hinzuweisen (Ziffer 4a und 5). `NOTICE.md` hält fest, warum der gepinnte Stand die neueste Modellfassung ist (Ziffer 7).

## Laufzeitwerte

| Variable | Wert | Warum |
|---|---|---|
| `SUPERTONIC_CACHE_DIR` | nicht setzen | das Abbild setzt sie auf `/opt/baked-models/supertonic3`; sie benennt das Modellverzeichnis selbst. Auf einen gemounteten, leeren Pfad gesetzt, findet der Dienst kein Modell, lädt nicht nach und wird nie gesund |
| `SUPERTONIC_CUSTOM_STYLES_DIR` | ein Volume, z. B. `/voices/custom` | zur Laufzeit importierte Stimmen; ohne die Variable legt der Dienst sie im Modellverzeichnis ab: mit fester Benutzer-ID (`user: 1000:1000`) ist es schreibgeschützt und der Import schlägt fehl, als root liegen sie in einer Schicht des Abbilds und sind nach dem Neuerstellen weg |
| `HF_HUB_OFFLINE`, `TRANSFORMERS_OFFLINE`, `HF_DATASETS_OFFLINE`, `HF_HUB_DISABLE_TELEMETRY`, `DO_NOT_TRACK` | `1` | setzt das Abbild selbst; eine Compose-Datei darf sie wiederholen |

Der Container läuft auch mit einer festen Benutzer-ID (`user: 1000:1000`): das Modellverzeichnis ist für alle lesbar.

## Routen und Gesundheit

- `GET /v1/health` antwortet `200` mit `"status":"ok"`, sobald das Modell geladen ist (`503` während des Ladens), und meldet `version` (die Version aus `pyproject.toml`) und `voices_loaded` (zehn eingebaute plus die importierten). Diese Route liest der Healthcheck.
- Synthese: `POST /v1/tts` (Felder `text`, `voice`, `lang`, `speed` `0.7`-`2.0`, `steps` `1`-`100`, `response_format` `wav`/`flac`/`ogg`) und `POST /v1/audio/speech` (OpenAI-kompatibel). Alle Routen: [`contract/http.md`](../contract/http.md).
- `GET /metrics` auf Port `7789`: Erreichbarkeit von `/v1/health` als Messwert und, wo cgroup v2 lesbar ist, CPU und Speicher des Containers ([`contract/metrics.txt`](../contract/metrics.txt)).

Prüfung im Netz `tts` der Beispiel-Compose:

```bash
docker run --rm --network tts curlimages/curl:8.7.1 \
  -fsS http://supertonic-tts:7788/v1/health

docker run --rm --network tts curlimages/curl:8.7.1 \
  -fsS -o /tmp/supertonic.wav -w "%{http_code} %{content_type}\n" \
  -X POST http://supertonic-tts:7788/v1/tts \
  -H "Content-Type: application/json" \
  -d '{"text":"Hallo Test.","voice":"M1","lang":"de","response_format":"wav"}'
```

Erwartet: `{"status":"ok",...}` und `200 audio/wav`.

## Stimmen importieren

- Eigene Stimm-Dateien (JSON) liegen im Ordner von `SUPERTONIC_CUSTOM_STYLES_DIR`. Der Dienst liest beim Start jede gültige Datei dort ein und überspringt eine ungültige mit einer Warnung; eine neue Datei wirkt also nach einem Neustart.
- Ohne Neustart nimmt `POST /v1/styles/import` eine Stimme entgegen und legt sie im selben Ordner ab. Ein vorhandener eigener Name antwortet `409`, ausser mit `overwrite=true`; die Namen der eingebauten Stimmen sind gesperrt (`400`).

## Fehlersuche

- `Could not resolve host: supertonic-tts`: der aufrufende Container ist nicht im Netz `tts`, oder der Dienst läuft nicht.
- Healthcheck wird nicht gesund: Containerlog lesen; meist zeigt `SUPERTONIC_CACHE_DIR` auf einen gemounteten Pfad (siehe Laufzeitwerte).
- Synthese antwortet `4xx`: Felder prüfen; `response_format: "mp3"` gibt es nicht, ein anderes `model` als das geladene lehnt `/v1/audio/speech` mit `400` ab.
- Bau bricht mit «build context supertonic-wheels is empty» oder «the supertonic-model context lacks» ab: die zwei Kontexte fehlen, siehe «Bau».
