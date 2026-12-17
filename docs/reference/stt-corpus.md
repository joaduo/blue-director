# STT corpus: silence gate + punctuation replay

> **Purpose/ownership** — canonical format and workflow for the
> annotated STT corpus: capture, `<take>.wav` or `<take>.upload.<ext>`
> + `<take>.expected.json`, replay scoring (gate verdicts, WER).
> Audience: anyone characterizing or regress-testing the shared STT
> service. Does not own: voice/STT feature behavior
> (`docs/project-features/voice-and-stt.md`).

A repeatable way to characterize the shared STT service on **real
takes captured through the live stack**: does the silero gate reject
takes with nobody speaking, and how far off is whisper's transcript —
punctuation included — on the ones with speech?

## 1. Capture

Run an env with `save_recordings: true` (`dev_e2e` already does, with
`recordings_dir: .storage/recordings`). Every take uploaded to the
director's `POST /transcribe` — blueclient's browser mic and Blue
Smart alike, sync or `?forward=1` — lands there as two files
(`bluedirector/take_store.py`, stored AS-IS — the director brokers
takes verbatim and all decode lives in the STT service):

| File | Content |
|---|---|
| `<ts>-<rand>.upload.<ext>` | the raw blob as the client sent it (`.ogg`/`.webm`/`.mp4`/`.wav`) — the only audio stored; the decoded take is regenerated at replay time |
| `<ts>-<rand>.json` | sidecar: intake metadata, then `outcome` + `stt` trace |

Sidecar shape:

```json
{
  "kind": "upload",
  "received_at": "2026-11-27T21:40:12",
  "upload": {"file": "20261127-214012-a1b2c3.upload.webm",
             "bytes": 18234, "content_type": "audio/webm;codecs=opus"},
  "duration_ms": 4120,
  "client_id": "webclient-1a2b3c4d", "origin": null,
  "forwarded": false, "forward_requested": false,
  "language_hint": "es", "conversation": null,
  "turn_id": "9f8e7d6c",
  "outcome": {"transcript": "Hola, ¿qué tal?", "language": "es",
              "reason": null, "speech_detected": true,
              "speech_ms": 1800, "total_ms": 4120,
              "segments": [{"start_ms": 300, "end_ms": 2100}],
              "finished_at": "2026-11-27T21:40:13"},
  "stt": {"engine": "stt-service",
          "model": "mlx-community/whisper-large-v3-turbo",
          "prompt": "Devin, Claude, Blue Director",
          "language_hint": "es",
          "params": {"language": "es", "initial_prompt": "…",
                     "no_speech_threshold": 0.7,
                     "logprob_threshold": -1.2,
                     "compression_ratio_threshold": 2.0,
                     "hallucination_silence_threshold": 1.5,
                     "condition_on_previous_text": true},
          "vad": {"enabled": true, "ran": true, "threshold": 0.5,
                  "min_speech_ms": 250, "min_silence_ms": 150,
                  "pad_ms": 100},
          "audio_ms": 4120, "whisper_audio_ms": 1800,
          "timing_ms": {"vad": 12, "whisper": 640, "roundtrip": 700},
          "service_url": "http://127.0.0.1:8773"}
}
```

`outcome.reason` is `no_speech` (gate rejected the take — whisper
never ran, `stt.timing_ms.whisper` is `null`) or `no_transcript`
(STT failed or came back empty). Takes routed to Groq cloud by the
director (`stt.model: groq` cloud-only, or `stt.fallback: groq` on
service failure) carry `stt.engine: groq`, plus
`fallback_from`/`primary_error` on the fallback path; Groq never
passes the gate (`vad.ran: false`).

With blueclient's network saver on, the `.upload.*` file is the
browser's native Opus blob at the chosen bitrate (16/24/32 kbps), so
compressed takes come out of the same capture session.

## 2. Corpus

The corpus lives **outside this repo** (audio is never published) —
the local-only `stt-corpus` project. Copy takes in by hand and
annotate each with a sibling `<take>.expected.json` (or a single
`expected.json` in a directory holding one take):

```json
{"speech_detected": true, "reference_text": "Hola, ¿qué tal?"}
```

Optional keys: `language` (replay hint), `prompt` (replay with this
whisper prompt; `""` = none), `max_wer` (fail above this WER),
`strict_punctuation` (fail on any punctuation error). Takes without an
annotation are replayed and listed as `unannotated`. A take needs a
wav OR an upload blob — a wav-less `.upload.*` take (what today's
take_store produces) is discovered by stem and decoded locally at
replay through the same ffmpeg decode the service runs. Keep the
take_store sidecar next to the audio: its live `stt.prompt` /
`language_hint` are replayed so the take is transcribed the way it was
live.

## 3. Replay

```sh
scripts/utils/stt-corpus-replay.sh --corpus ~/src/stt-corpus
STT_CORPUS_DIR=~/src/stt-corpus scripts/utils/stt-corpus-replay.sh --source raw --json /tmp/out.json
scripts/utils/stt-corpus-replay.sh --test ~/src/stt-corpus   # unittest wrapper
```

The runner (`bluedirector/voice/corpus.py`) boots the STT service app
in-process — real silero gate + real whisper, configured from the
live `config.yaml` `stt` block (`--config other.yaml` overrides) —
and POSTs every take to `/transcribe`. Flags: `--source wav|raw`
(decoded wav when present, or force the uploaded blob when a wav
sits next to it — both decode locally through `decode.py`'s ffmpeg
path), `--prompt-mode auto|base|none`, `-k <substr>` to filter.

The replay model follows the service's normal resolution —
`BLUEBUTTON_STT_MODEL` env > `stt.model` — so a low-memory host can
replay against the smallest multilingual model:

```sh
BLUEBUTTON_STT_MODEL=mlx-community/whisper-tiny \
  scripts/utils/stt-corpus-replay.sh --corpus ~/src/stt-corpus
```

Per take it reports:

| Verdict | Meaning |
|---|---|
| `ok` | gate verdict matches; WER/punctuation within any bar set |
| `GATE-MISS` | expected silence, gate passed it (the transcript column shows what whisper hallucinated) |
| `GATE-DROP` | expected speech, gate rejected it |
| `SILENCE-SIGNAL` | gate said no speech but the reply isn't a clean silence take (text present or whisper ran) |
| `NO-REPORT` | gate didn't run (disabled / backend unavailable) |
| `WER` / `PUNCT` | over the annotation's `max_wer` (or `STT_CORPUS_MAX_WER`) / `strict_punctuation` |

The table shows `speech/total ms`, WER (case- and
punctuation-insensitive), punctuation errors as `errors/reference
marks` and each error anchored to the preceding word — `hola [,→.]`
(substituted), `tal [-.]` (missing), `qué [+,]` (spurious). The exit
code is 1 when any annotated take fails.

The silence-take contract the harness checks is the one clients rely
on: a take that passed the client's local energy threshold but has no
speech must come back `speech_detected: false` with an empty
transcript, so blueclient counts it as a silence take (hands-free
silence budget) and Blue Smart's forwarded take closes as a
`no_speech` notice.

## 4. Host smoke lane

`scripts/utils/stt-host-smoke.sh` is the other real-model check — a
smaller companion to corpus replay that needs no corpus. It boots the
shared STT service on localhost (ephemeral port, or `--port`) with
`BLUEBUTTON_STT_MODEL=mlx-community/whisper-tiny`, a disposable HOME
(empty config — all defaults) and `BLUEDIRECTOR_NO_AUTH=1`, then runs
`scripts/utils/stt_host_smoke.py` against `POST /transcribe`: HTTP
200, the `{text, language, …, trace}` shape, the silence-gate report
fields (`speech_detected`/`speech_ms`/`total_ms`/`segments`) when the
gate ran, a non-empty transcript for clear speech (never an exact
match — the tiny model is approximate) and `trace.model`/`timing_ms`.
`--stream` additionally proves the `WS /stream` ready → audio → final
flow on raw f32le.

Prerequisites: the repo `.venv` (`uv sync`), `mlx_whisper` (a Mac
host), `ffmpeg` and `curl`; speech audio comes from `--audio <file>`
or, on macOS, a `say`-rendered clip converted through ffmpeg. The
script prints `SKIP: <reason>` and exits 0 when a prerequisite is
missing — including a `say` that renders empty on a host without a
speech session — and the first run needs network for the tiny-model
download. It never runs as part of the unit suite; each run prints
the exact commands it executed.
