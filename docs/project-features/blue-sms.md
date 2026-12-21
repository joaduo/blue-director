# blue-sms — SMS transport

`blue-sms/` — SMS path for Blue Director: an old phone next to the
server does the actual texting; the network side lives in a dedicated
client container that bridges it to the director's event bus. Canonical
detail (wire protocol, `__hdr` header grammar, config, quick start):
`blue-sms/README.md`.

- `blue-sms/android/` — Blue SMS Android: the gateway app — a full SMS
  app (shared SMS provider, all threads) that forwards allowlisted
  inbound SMS to the client and sends SMS on request. Reassembles
  standard concatenated SMS inbound (TP-UDH 8/16-bit refs, parts
  buffered across broadcasts) and splits outbound via
  `sendMultipartTextMessage` — the wire always carries whole bodies.
  Gateway-initiated sends retry automatically (Settings: retry count,
  interval — 3×/30 s default) with per-part sent-result
  `PendingIntent`s and a 60 s attempt watchdog, reporting a
  `retrying`/`sent`/`failed` `ack` lifecycle per outbound `id`.
  Every screen badges the header app icon with the link state (green
  connected, amber reconnecting, red down/not configured).
  Targets minSdk 15
  deliberately: plain framework APIs, no AndroidX. Frozen pass-through —
  raw payload bytes move untouched; codecs/policies are server-side so
  protocol evolution needs no app update.
- `blue-sms/client/` — Blue SMS Client: standalone Python service in
  its own Docker container publishing only its listening port, bound
  to `127.0.0.1` (the phone reaches it via `adb reverse`). Owns the
  crossing policy: inbound SMS become bus `prompt`s, a
  turn's last non-quiet `agent_message` (all of them under `v=all`)
  comes back as SMS, `quiet` never crosses and automated turns only
  via `__IMPORTANT__`; the `__hdr` first-line control header carries
  settings (verbosity, coupled/decoupled pin, music mode). Also owns
  both sender lists — `outbound_senders` is the client allowlist and
  the only auth gate (prompts, `__hdr`, session, replies);
  `inbound_senders` is observe-only (logged, never served) — and
  pushes their union to the app as its allowlist. Tracks each outbound
  send by `id`: a terminal `failed` status for normal traffic submits
  one automated `system_note` bus message (docs/reference/event-bus.md)
  the secretary decides on — replies to such a note send
  non-reporting, so failures never loop. Outbound delivery is
  end-to-end logged — turn decision, every `sms_out` send/queue/drain,
  every drop and each `ack` status carry the `turn`/`sms_out` id
  (line inventory and where to tail: `blue-sms/README.md`
  "Debugging: the delivery trail"). Config file watched
  and hot-reloaded (`client/config.example.yaml`); no `director.url` =
  echo mode.
- Bus leg: the client hellos the director's `WS /events` as
  `client: "sms-client"` (its turns get `target: none` — never voiced
  on spoken endpoints) and mirrors one conversation (coupled, or
  pinned via `__hdr mode=dec`/`ref=`); reconnects with backoff.
- Mono-session: outbound traffic is bound to a session one phone
  holds at a time — implicit open on inbound SMS from an
  outbound-allowed client, handoff to the next outbound-allowed
  sender (inheriting the tracked conversation and pending replies),
  silent close on the `sms_session` bus event (the `sms_session_end`
  tool), the holder's `__hdr ses=off`, or the `session_idle_s`
  timeout (2h default).
- `blue-smart/` — BlueSmart's SMS mode: the user-side view — a drawer
  chat screen on the owner's phone that texts the secretary through the
  gateway's number (single persisted thread, raw `__hdr` shown, replies
  spoken with the header stripped — `__QUIET__` bodies stay silent — in
  the language picked under SMS settings' "Speech language" (Auto/system
  follows each reply's `__hdr lng=`, then the on-device detected
  language — bundled ML Kit Language ID — then the take's language),
  own STT on the mic button — SMS settings → STT picks the engine,
  its languages as chips fed by the engine's own offer (saved tags it
  doesn't list survive as "custom" picks; the first pick is the take's
  primary language) and the mic source — transcribing live into the composer at
  the cursor while the "Text prompt" toggle shows it, sending straight
  away otherwise; send-while-recording is dictate & send. Media keys
  can route to SMS takes — see `blue-smart.md`). Sends
  the `v=` verbosity field and honors `mus=` (music mode) from the
  server; an empty history makes the next send a first-session config
  dump. On dual-SIM phones the sending subscription is picked in SMS
  settings — a "Sending SIM" dropdown that asks for
  `READ_PHONE_STATE`+`READ_PHONE_NUMBERS` and explains itself while
  denied (an "Open system settings" shortcut appears once a request
  comes back still denied) or single-SIM. The top bar's session dot
  emits a header-only `__hdr ses=off` to end the held session (the
  offline close path) and greens up while a sent outbound sits inside
  the `session_idle_s` window. The pick persists and the
  send path resolves it per message: a removed SIM falls back to the
  platform default, and a SIM whose number the platform refuses still
  lists under a "Carrier · SIM n" label. Its quick settings render
  every section pinned for
  the SMS panel — pin flags are per-panel and the panel shares the Blue
  panel's section bodies; a teal accent (`RecorderColors.smsAccent`)
  marks the mode (drawer icon, pin toggles, panel header). Phone code
  under `blue-smart/app/.../sms/` +
  `ui/sms/`.
- Wire protocol: one bidirectional TCP socket per app (the app
  connects), newline-delimited JSON — `hello`, `sms_in`, `sms_out`,
  `ack`, `ping`/`pong`, `config` allowlist pushes; `payload_b64` is the
  codec channel (`identity` today). The same listener also answers
  `GET /health` with a 200 JSON body — a loopback readiness probe for
  the launchers (other paths 404, non-GET methods 405); probe traffic
  is never registered as an app connection and stays out of the log.
- Lifecycle: `bsec smsclient up|down|status --env <env>`
  (`bsec/smsclient.py`) — per-env like the director: one
  `blue-sms-<env>` container in its own compose project and one
  `blue-director/<env>/blue-sms-client` keeper record per env, whose
  port is the app's listen port (localhost-published — the phone's
  only path in is `adb reverse`, never the LAN). `up` is the opt-in:
  it seeds
  `~/.config/blue-director/<env>.sms-client.yaml` on first run
  (migrating a legacy shared `sms-client.yaml`/`sms-gateway.yaml`),
  resolves the director URL + access token from Port Keeper and
  injects them as env vars — never written into the config file.
  The stack launcher manages it as the `sms` service key: a host
  window on bare-metal envs, the container when the env dockerizes;
  it joins only for envs that have a config (the opt-in marker).
- USB link: `bsec android up|down|status|devices` (`bsec/android.py`,
  alias `bsec and`) — a detached supervisor that keeps
  `adb reverse tcp:PHONE tcp:P` alive for the server phone. The app is
  the connecting side and always dials the fixed device-side port
  (`PHONE` = 8013, the app's `DEFAULT_PORT` — zero config on a fresh
  install, `phone_port` in `android.yaml` overrides); `P` is the
  serving env's `blue-sms-client` keeper port, re-resolved each
  reconcile so reallocations re-issue the reverse. One device port
  maps to one host port, so the env is picked by the `env:` pin in
  `~/.config/blue-director/android.yaml` or by the sole registered
  env (several unpinned envs is an operator error; `shared`-era
  leftover records never count); cadence is
  `poll_interval_s` (20 s default) in the same file, overridable via
  `$BSEC_ANDROID_POLL_S`; an optional `device_serial` pin covers the
  multi-device case. `bsec smsclient up` ensures the
  supervisor; it is shared plumbing — `bsec android down` owns the
  stop, `smsclient down` never kills it. `status` also scans
  machine-wide for `bsec android run` processes (any user, any env —
  the pidfile only names the calling user's) and flags extras as
  strays racing the one phone's reverse; `up` warns likewise when it
  spawns alongside a live one. The stack launchers expose it
  as the `and`/`android` service key (shared scope): `-s and` brings it
  up, an `env_services` member rides it up with the env's launch, and
  env teardown never stops it. `adb reverse` needs Android 5.0+ on the
  phone.
- Tests: `client/tests/`; instrumented app tests via
  `blue-sms/android/scripts` (see
  `docs/project-features/testing-and-development.md`).
