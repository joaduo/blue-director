# BlueSmart Lab (`:lab`)

An installable bench app for evaluating Android's speech capabilities before
they ship in BlueSmart: on-device/Google `SpeechRecognizer` engines and the
ML Kit GenAI recognizer for STT, plus the platform TTS engines and voices.
It is a separate application (`com.bluesmart.lab`) that installs next to
BlueSmart — nothing here is part of BlueSmart's build, and BlueSmart never
depends on this module.

The engines it exercises live in the shared `:engines` module
(`com.bluesmart.recorder.*` packages — the same code BlueSmart uses), so
what the bench measures is what the app would run.

## Build & install

```bash
./gradlew :lab:assembleDebug        # → lab/build/outputs/apk/debug/lab-debug.apk
adb install lab/build/outputs/apk/debug/lab-debug.apk
```

Installs as "BlueSmart Lab" next to BlueSmart (own `applicationId`, own
data and prefs — SharedPreferences file and `stt_*` keys match the app's,
but per-package storage means the two never share values). Grant RECORD_AUDIO
on first launch; grant Bluetooth to run headset-mic sources.

## Screens

Navigation is a right-edge swipe drawer (same RTL `ModalNavigationDrawer`
pattern as the app shell — swipe right→left to open, left→right to close).

- **Google / On-device / ML Kit** — one entry per `EngineKind`. Each screen
  has the engine's `diagnostics()` card (recognition service, model status,
  `FeatureStatus`-style facts — unsupported engines show *why*, they are
  never hidden), a language picker with model-download flows, the source
  selector (phone mic / headset mic over the Bluetooth call link / a
  recording file), the full option matrix (partials, alternatives,
  segmented session, language detection + mid-utterance switch, silence
  window, word timing, ML Kit basic/advanced mode, pipe/mic/one-shot audio
  path, realtime/fast feed pace) and the run controls with live partials,
  level meter and per-attempt metrics (ready, first partial, end-of-speech,
  final latency, RTF on files).
- **Transcripts** — the comparison view: every attempt ever made on an
  audio, grouped per recording sidecar. Play the WAV, copy/share the JSON,
  re-run any engine on the same file — the per-attempt cards (engine,
  options, confidence, timing) line up side by side for "which engine and
  settings are good enough" verdicts.
- **TTS** — engine/voice/language matrix with quality + latency badges,
  network/not-installed flags, rate & pitch sliders, output usage and a
  per-voice play button for A/B reads.
- **Log** — the `EventLog` feed (engine events, downloads, messages) with
  per-level filtering; the history toggle shows the persistent command log.

WAVs and JSON sidecars land in
`/sdcard/Android/data/com.bluesmart.lab/files/recordings/` — push corpora
with `adb push`, pull results with `adb pull`.

## adb automation (debug builds)

`stt/SttAutomation` + the debug-manifest `SttAutomationReceiver` batch STT
runs from the shell; `../scripts/stt_bench.py` drives them (corpus pushes,
WER, CSV summary). See "Automating STT over adb" in `../README.md` — the
actions are `com.bluesmart.lab.action.STT_{RUN,DIAGNOSTICS,DOWNLOAD}`.

## Device-matrix notes

Engine availability varies by device — the diagnostics card is the source
of truth:

- **ML Kit `advanced`** needs AICore + Gemini Nano (NPU-class devices);
  on anything else it reports unsupported — expected, keep the device in
  the matrix for the `basic` mode.
- **On-device** language packs are per-OEM downloads; check their status in
  the language picker before comparing transcripts.
- Headset-mic sources need a connected Bluetooth headset and open the call
  link (call-quality audio) — phone mic results are not comparable to it.
