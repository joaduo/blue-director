# blue-hud — HUD transcript app

`blue-hud/` — minimal Vue 3 + Vite + Tailwind app showing a rolling live
transcript of whatever the mic hears. Milestone 0 of a proactive-
assistant HUD (plain page — the overlay shell is a later milestone).

- Vendored `services/ws.ts`/`auth.ts` from blueclient; same `/agent` +
  `/voice` proxy contract on the env's `blue-hud` Port Keeper record
  (passed as `--port`, nothing baked into `vite.config.ts`); `pnpm`
  deps; hello `client: "other"`.
- Opt-in service in the stack launcher (`blauncher -s hud` /
  `--start-hud`) — never booted by a bare launch or `-r env`; `-b hud`
  runs `pnpm install`.
- Rolling transcript view: partial events rewrite the open line in
  place, finals append; lag badges break each event's `lag_ms` into
  queue wait (`queue_ms`) + whisper time (`whisper_ms`).
- The mic button IS the session lifecycle — no start/stop REST: it
  opens `src/services/audio.ts` `startAudio()`, which getUserMedia's
  the browser mic and runs an AudioWorklet
  (`public/capture-worklet.js`) that downmixes to mono. The audio goes
  **straight to the shared STT service's `WS /stream`** — the
  experimental streaming path is direct client↔service (no
  voice-server hop, no `hud_transcript` bus relay): `?codec=opus`
  sends one raw Opus packet per binary message (the raw `pcm`/`f32le`
  contract also works), transcript events are the socket's own JSON
  (`start`/`partial`/`final`/`error`), and auth is the service token
  as `?token=` (browsers can't set WS headers). Socket open starts
  the session, socket close ends it; each connection is its own
  session. Server side: `docs/project-features/voice-and-stt.md`.
- Annotations toggle swaps the clean view for a debug view rendering
  each segment's `annotations` (boundaries, word timings, VAD confidence,
  pauses, energy, rate, language, question flag, speaker label +
  similarity score, queue/speaker timing) as chips under the line.
- Collapsible settings drawer (`src/components/SettingsPanel.vue`)
  live-tunes the shared STT service on its `/settings` API directly:
  speaker toggle/ref/threshold (with the last utterance's score as a
  tick), VAD segmentation, partial cadence, word timestamps — debounced
  PATCHes, amber dots on fields that differ from `config.yaml`,
  Revert/Save in the footer. The settings API is shared, so edits are
  global across envs.
- Bus reference: `docs/reference/event-bus.md`.
