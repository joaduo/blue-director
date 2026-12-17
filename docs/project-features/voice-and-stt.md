# Voice server, STT and TTS

The voice server (`bluedirector voice serve`, Port Keeper role
`blue-director/<env>/voice-server`, dev :8765) is an **optional
satellite**: it records the Mac mic, transcribes through the shared STT
service, forwards transcripts to the secretary bus and speaks assigned
replies. Remote-mic intake (browser/phone uploads) belongs to the
**director** (`POST /transcribe` there; `bluedirector/take_intake.py`
`TakeIntake` + `bluedirector/take_store.py`) — the voice server's own
`/transcribe` only forwards to it. Continuous streaming clients
(test-stt) talk **directly** to the STT service's `WS /stream` — the
satellite carries no streaming machinery of its own. The stack runs
fine without it: takes still transcribe and dispatch; only the Mac
speaker and the hardware button go quiet. All of it lives in the
`bluedirector/voice/` subpackage. The satellite surface is split by
responsibility: `server_runtime.py` (`VoiceRuntime` — the typed owner
of `recorder`, `transcriber`, `speaker`, `agent`, `latency`,
`pipeline`, `segmenter`, `bus_client`, `pa` + the button mode/path and
toggle-debounce fields; `build_runtime()` wires it from config.yaml —
peer tokens, the `.voice-token` file, the segmenter tap, the bus
connect, boot-time device resolution — and `warmup()`/`shutdown()`
own the boot/teardown order), `server_actions.py` (the request policy
behind the endpoints — recording verbs, speak/repeat, the
`/transcribe` director delegate, the `apply_runtime_config` hot-reload
sections, `dispatch_button`'s browser-vs-mac routing) and `server.py`
(thin HTTP surface only: lifespan + middleware + endpoint delegation,
one `api.state.runtime`).

Pipeline in one line:

```
POST /button (or /recording/toggle) -> recorder -> WAV -> shared STT
service -> transcript -> secretary bus prompt -> reply chunks -> TTS
```

## Recording and transcription

- `recorder.py` `Recorder` — sounddevice `InputStream` feeds a writer
  thread (`recordings/<ts>.wav`); per-take `taps` attach the VAD
  segmenter. Continuous streaming does not touch the Mac mic —
  clients stream their own audio straight to the STT service's
  `WS /stream`.
- `stt.py` `Transcriber` — a PURE client of the shared STT service
  (`stt.service_url`/`BLUEBUTTON_STT_URL`, required — no in-process
  whisper, no cloud code). `transcribe_array` posts raw f32le;
  `transcribe_blob` posts an upload VERBATIM (compressed container +
  its content type — every decode lives in the service, see
  `decode.py`, so a broker host needs no ffmpeg); `detect_speech`
  takes either. The local-STT-vs-Groq routing for takes is the
  DIRECTOR's job (`bluedirector.take_intake` `transcribe_take` +
  `bluedirector.groq_stt`: `stt.model: "groq"` = cloud-only,
  `stt.fallback: groq` = cloud on service down/unconfigured) — the
  satellite's mic path is service-only. A base whisper prompt from
  `stt.initial_prompt` + `stt.vocabulary` (built-in defaults when
  `vocabulary` is unset — any list replaces them, hot-reloadable)
  biases every path; transcript saved as `<ts>.txt`.
- `vad.py` `VadSegmenter` — local-mic energy VAD: closes speech segments
  on `stt.local_mic_vad_silence_gap_ms` and transcribes while recording;
  `local_mic_vad_silence_stop_ms` auto-ends the turn.
- `stt_app.py` `create_stt_app()` + the production `api` — the shared
  STT service (`bluedirector voice stt`, Port Keeper role
  `blue-director/shared/stt-server`): one whisper model copy for every
  env's voice server — and, since the intake moved, the director itself.
  The service surface is split by responsibility: `whisper_engine.py`
  (`WhisperEngine` — lazy model use, the idle reaper and unload
  semantics, with the silero gate and speaker verifier riding the same
  idle clock), `stt_batch.py` (`POST /transcribe` +
  `POST /detect-speech` — upload intake, decode, the VAD gate, the
  `trace` reproduction record), `stt_settings.py` (`GET`/`PATCH
  /settings` + `POST /settings/save`) and the `streaming/` package
  (`WS /stream` pipeline — `stt_app` wires the lifespan, `AuthGate`
  middleware and routers together; `stt_server.py` stays as the thin
  public entrypoint with compat re-exports and the
  `python -m bluedirector.voice.stt_server` startup). The `streaming/`
  package owns the `WS /stream` pipeline:
  `streaming/config.py` (`STREAM_FIELDS`/`StreamConfig`, the
  per-connection settings snapshot also consumed by the settings
  endpoints), `streaming/vad_backend.py` (silero construction + the
  probability tap), `streaming/segmenter.py` (VAD window segmentation
  and the stream-relative sample clock), `streaming/worker.py`
  (`TranscriptionWorker`: FIFO finals, latest-wins partials,
  cross-utterance prompt chaining), `streaming/annotations.py`
  (`SegmentAnnotator`), `streaming/session.py` (`StreamSession`
  orchestration) and `streaming/transport.py` (`serve_stream` — codec
  selection, decode into the bounded intake queue, socket teardown).
  `POST /transcribe` accepts EITHER the raw f32le 16 kHz mono contract
  or the client's original compressed blob (webm/ogg/mp4/wav/…): a
  declared media `Content-Type`, or container magic on an undeclared
  body, routes it through ffmpeg (`decode.py` `needs_decode`/`decode_f32`)
  before the VAD gate — the trace's `intake` records which path ran and
  `timing_ms.decode` its cost. `?language=`/`?prompt=` as before; the
  response is `{text, language}` plus the silence gate's report and a
  `trace` reproduction block.
  `POST /detect-speech` is the detection-only twin (same intake, same
  gate, no whisper — the director's forwarded-take silence preflight);
  `GET /status`, `POST /unload`, `GET /health`. A reaper drops the
  cached models after `stt.idle_timeout_s` idle seconds.
  `WhisperEngine.decode_params` carries the `stt.whisper_*` decode
  knobs (mlx-whisper thresholds + `condition_on_previous_text`,
  defaults tuned against hallucination failure modes — see
  `config.example.yaml`) onto every `mlx_whisper.transcribe` call;
  both the batch path and the `/stream` worker share the dict, and
  `trace.params` records the effective values per take. The batch
  path turns `word_timestamps` on whenever
  `whisper_hallucination_silence_threshold` is set (the heuristic
  only runs under word timestamps); `/stream` keeps using
  `stream_word_timestamps`.
- `speech_filter.py` `SpeechFilter` — service-side silero-VAD silence gate
  (`stt.vad_filter*`, `BLUEBUTTON_VAD_FILTER` override) runs inside
  `/transcribe` before whisper; a no-speech take short-circuits, the
  report rides the response; disabled/failed backend = unfiltered
  passthrough.
- `WS /stream` on the service is the continuous endpoint —
  **experimental**: clients (e.g. test-stt) connect to it
  DIRECTLY now (no voice-server hop, no bus relay —
  the JSON events are the transcript stream); the code stays separable
  and the endpoint may go away again. Per-connection silero
  `VADIterator` (`stt.stream_*` keys), rolling partials, final per
  utterance, per-segment `annotations` (boundaries, word timings, vad
  confidence, pauses, energy, rate, language, question flag,
  `speaker`/`speaker_score` when `stt.speaker_ref` is set —
  `speakerverify.py` `SpeakerVerifier`, ECAPA-TDNN via speechbrain) and
  `audio_ms`/`whisper_ms`/`lag_ms` timing. `?codec=` picks the binary
  contract: `pcm`/`f32le` (default) is raw f32le 16 kHz mono frames;
  `opus` takes **one raw Opus packet per binary message** (no
  container — the packet duration rides in the packet), `opus.py`
  `OpusStreamDecoder` decodes to the same f32le blocks before the
  queue — libopus emits 16 kHz natively, no resampler (decoder:
  `opuslib` + system `libopus`, macOS `brew install opus`, Ubuntu
  `libopus0`); an unknown codec gets an `error` message + close 1003.
  Streaming has NO cloud fallback — Groq exposes no streaming API,
  so a dead service means dead streams (takes fall back; streams
  don't).
  Incoming audio lands on a bounded drop-oldest queue of fixed-size
  blocks (`rt_queue.py` `DropOldestQueue`; the bound is in audio time),
  so a slow whisper pass sheds oldest audio as a glitch instead of
  growing lag. Each connection runs its own session pipeline, so
  concurrent streams never share a session. Auth is the shared
  `AuthGate` — `Authorization: Bearer <service-token>` or `?token=`
  (browser WebSocket APIs can't set headers; same credential, checked
  constant-time). Live settings API:
  `GET/PATCH /settings` (`{effective, persisted, shared}`, validated
  all-or-nothing) + `POST /settings/save` — global across envs.
- Testing split: the unit suite (`tests/test_stt_*.py`) is hermetic —
  fake VADs and a mocked `WhisperEngine._engine_transcribe`, so no HF
  repo resolution, no model download, no audio hardware. The satellite
  suite (`tests/test_voice_satellite.py`) is hermetic the same way: a
  fake-filled `VoiceRuntime` mounted on `api.state.runtime` (the
  `TestClient` never enters the production lifespan), plus lifespan and
  `build_runtime` coverage through patched `server.build_runtime`, a
  fake `bus_client_factory`/`peer_token_fn`, a tmp `BLUEDIRECTOR_HOME`
  and a mocked `sounddevice` — no mic, speaker, bus socket or `say`.
  Real-model validation is explicit host-only lanes, both pinned to
  the smallest
  multilingual model `mlx-community/whisper-tiny` (never the default):
  `scripts/utils/stt-host-smoke.sh` boots the real service on
  localhost and checks `POST /transcribe` (optionally `WS /stream` —
  see `docs/reference/stt-corpus.md` §4), and corpus replay for
  gate/WER regression: `python -m bluedirector.voice.corpus` /
  `scripts/utils/stt-corpus-replay.sh` (`tests/test_stt_corpus.py`);
  format canonical in `docs/reference/stt-corpus.md`.

## Turn orchestration and speech

- `pipeline.py` `TurnPipeline` — local-mic only now: transcript →
  `.txt` → fire-and-forget `prompt` over the secretary bus
  (`bus_client.submit_prompt`) → reply bus events → `SentenceChunker` →
  speaker, only while `speech_assign.target == "voice-server"`. The
  reply's `lang` — detected once on the director (lingua-py,
  `tts.language_detection`) — rides `agent_message`/`message_end` and
  wins over the transcript's STT language for chunks spoken after it
  lands (held last-message speech, later messages, `repeat`'s stored
  reply); streamed sentence chunks that precede it keep the STT
  language. Remote
  `?forward=1` takes run on the director (`bluedirector/take_intake.py`
  `TakeIntake.forward_take` → the conversation queue + `notice` drops).
  Every take reports which engine transcribed it — the sync
  `/transcribe` response's `engine`/`fallback_from`/`primary_error`
  fields (mirroring the trace the take's sidecar persists), and a
  `stt` companion field with the same content on a forwarded take's
  `speech_assign`/`turn_end`/`notice` events (`stt_client_fields` in
  `bluedirector/take_intake.py`).
- `agent.py` — `AgentClient` (REST bits to `agent.url`), `SentenceChunker`.
- `lang_detect.py` — `LanguageDetector`/`detect_language`: lingua-py
  reply language detection, one ISO 639-1 code (`und` fallback) per
  text under an optional allowlist. The director runs it once per
  reply and stamps `lang` on the reply's bus events; the satellite
  reuses it for texts that arrive without one (a fetched last
  reply).
- `tts.py` `Speaker` — macOS `say` rendered to a temp WAV on a worker
  thread, played on a lazily opened `sd.OutputStream` released after
  `Speaker.STREAM_IDLE_S`; `Speaker.stop()` / `POST /speak/stop` drains
  utterance + audio queues and cancels in-flight synthesis (barge-in).
  Beep events render through `build_beep_buffer` (`beeps.<event>.*`
  config).
- `audio.py` `PortAudio` — shared lock + device-list re-init after BT
  re-pairing; `resolve_device` accepts an index or name substring.
- `latency.py` `Latency` — per-turn marks (`turn_end`, `stt_done`,
  `tts_first_audio`) logged as one `latency:` line.
- Button routing: `button.mode` (`auto`/`browser_mic`/`mac_mic_browser_tts`)
  picks browser vs macOS capture by web-client count on the bus
  (`voice.button_press` delegates the take); the secretary's
  `speech_assign` picks who speaks (`docs/reference/event-bus.md`).

## REST API (default `http://127.0.0.1:8765`)

- `POST /recording/start|stop|toggle`, `GET /recording/status` — toggle
  has a 300 ms debounce; stop returns `{recording, file, transcript,
  language}`.
- `POST /speak`, `POST /speak/stop`, `GET /speak/status`.
- `POST /transcribe` — compat delegate: forwards the blob + query
  string (`forward`/`client_id`/`conversation`/`language`/`origin`/
  `prompt`) to the director's `/transcribe` (the canonical endpoint;
  see the director feature doc). Clients post to `/agent/transcribe`
  directly.
- `POST /button {action}` — `toggle`, `press`/`release`,
  `stop_speaking`, `repeat`, `reload_config`; routed per `button.mode`.
- `GET /health`.

CLI: `bluedirector voice serve|stt|devices|set-device|output-devices|
set-output-device|status` (`bluedirector/voice/cli.py`, mounted as
`voice` in `bluedirector/cli.py`). Interactive docs at `/docs`.

## Recording artifacts

- `<home>/.storage/recordings/` — `<ts>.wav` + `<ts>.txt` (dir via
  `recordings_dir`/`BLUEBUTTON_RECORDINGS_DIR`).
- Uploaded takes (`bluedirector/take_store.py`, written by the director)
  while `save_recordings` is on — stored AS-IS: the raw
  `<ts>-<rand>.upload.<ext>` blob (the director brokers, never decodes)
  plus a `<…>.json` sidecar — intake metadata, then `outcome`
  (transcript, gate report, drop reason, `duration_ms` from the
  report's `total_ms`) and the `stt` trace once STT finishes. The
  decoded 16 kHz take is regenerated at replay time (corpus
  `load_audio`), not stored.
- `save_recordings: false` (default) = transient takes in a per-process
  temp dir, deleted once the turn closes.

## Configuration

- Device precedence: `--device`/`--output-device` flag > `config.yaml` >
  system default.
- Knobs: `stt.enabled/model/language/fallback/service_url/timeout_s/
  idle_timeout_s/initial_prompt/vocabulary/local_mic_vad_*/vad_filter*/
  whisper_*/stream_*/speaker_*`, `tts.enabled/language/echo/say_voice/
  language_detection.{enabled,languages}`,
  `button.mode`, `beeps.<event>.{freq,ms,count,gap_ms,vol}`,
  `recordings_dir`, `save_recordings`. Canonical reference:
  `docs/config.example.yaml`.
- `POST /button {action:"reload_config"}` hot-reloads device, VAD and
  voice-server-side keys; service-side keys (model, `idle_timeout_s`,
  `vad_filter*`, `whisper_*`) need an STT-service restart.
