# blue-smart

Android proof of concept: use a smartwatch's media buttons (e.g. a Garmin in
media-control mode) as a physical trigger to record voice — instead of
controlling music.

How it works: a foreground service hosts a Media3 `MediaSession` whose
`ExoPlayer` loops a bundled silent track, so this app is the active media
session. The session exposes a wrapper player (`RecorderPlayer`) that turns
transport commands into recorder actions, whatever their source: the Garmin
Connect app (how a Garmin watch's buttons arrive), the lockscreen widget,
headset keys or adb.

| Command | Action |
| --- | --- |
| `play` (session shows "paused" = idle) | start recording |
| `pause` (session shows "playing" = recording) | stop recording, save WAV |
| `pause` while idle / `play` while recording | a stray or System UI command — the service decides (a System UI idle pause dismisses the card) |
| previous / next / seek | their remapped slot action / logged only |

A Garmin watch only sends a play/pause toggle, so the state the session
reports decides what the button means. The reported state follows the
recorder — idle shows "paused", recording shows "playing" — so the
lockscreen card's transport button is a real control both ways: ▶ records
while idle, ⏸ stops and sends while recording. An idle (paused) card is
also the one System UI can dismiss: swiping it away turns the media
buttons off and the notification becomes the control panel.

Features:

- **blue** screen: takes go to the secretary's voice server instead of a
  file (see "blue: send takes to the voice server" below)
- Microphone input selectable (built-in / Bluetooth SCO / wired / USB / BLE)
- WAV recordings saved in app-specific external storage (reachable with
  `adb pull` / `adb push`, see below)
- Big red pulsing record button with a timer — a send glyph while a take
  is open (tap to record without the watch)
- Spotify-style media controls in the notification shade and on the lockscreen:
  artwork, `● REC mm:ss` title, play/pause, and Record / Exit buttons
- Live event log of every media command (also mirrored to logcat, see below)
- Jetpack Compose UI with a navigation drawer on the **right**: swipe
  right→left (or tap the menu icon) to open it, swipe back / tap outside /
  Back to close. Screens: Blue, SMS (chat + its settings), Audio, Voice,
  Connection and Log.
  **Exit** stops the service and closes the app.

Modules: `:app` (the app), `:engines` (shared STT/TTS engines plus their
support kit: `stt/`, `tts/`, `audio/` mic pieces, `log/`, `recordings/`,
shared bench-style `ui/` primitives) and `:lab` (BlueSmart Lab, a separate
STT/TTS bench app — see `lab/README.md`). The app never sees lab classes.

Code layout (`com.bluesmart.recorder`): `service/` (media service, session
player wrapper, `ServiceStatus` flow), `audio/` (recorder, take sinks,
Opus/Ogg encoder, mic picker, Bluetooth call link), `blue/` (server
lookup, upload, spoken report, settings), `log/` (`EventLog` flow), `recordings/` (recordings dir),
`ui/` (Compose theme, app shell, screens).

## Setup (macOS)

```bash
./scripts/setup_macos_dev_env.sh
```

Installs a JDK (if missing), the Android SDK + platform-tools (adb) into
`~/Library/Android/sdk`, Gradle, and adds a marked env block to `~/.zshrc`.
`--with-emulator` also installs the emulator, an API 35 `google_apis` system
image (arm64-v8a on Apple Silicon, x86_64 on Intel) and the AVD
`blue-smart-test` used by the instrumented e2e tests (~2 GB the first time).
Run `./scripts/setup_macos_dev_env.sh --uninstall` to remove what it installed.

## E2E tests on the emulator

```bash
./scripts/e2e_android.sh                  # all instrumented tests
./scripts/e2e_android.sh --fast           # @Fast-annotated only
./scripts/e2e_android.sh --keep-emulator  # leave the emulator up for reruns
./scripts/e2e_android.sh -- -Pandroid.testInstrumentationRunnerArguments.class=com.bluesmart.recorder.e2e.LaunchTest
```

The runner boots `blue-smart-test` headless (or reuses an emulator already
running it), starts an echo secretary (`scripts/e2e_agent.py` — `bluedirector`
echo backend, no auth, throwaway home, served under `/agent`) on the Port
Keeper port `blue-secretary/test/blue-smart-agent`, maps it into the emulator
with `adb reverse`, and runs `connectedDevDebugAndroidTest` against that
emulator only (`ANDROID_SERIAL` — a connected phone is never touched). The
URL reaches the tests as the `agentUrl` instrumentation argument; tests seed
it into the prefs before the activity starts. Needs the repo's `.venv`
(`uv sync`) and `pkeeper`.

Tests live in `app/src/androidTest/java/com/bluesmart/recorder/e2e/`: launch
(both main screens render), buttons (service toggle, record/stop, cancel,
hands-free toggle, settings gear), connection (bus connects to the echo
server; offline with nothing listening) and a silent take recorded for a few
seconds and dropped on-device. Tag cheap ones `@Fast`.

## Build & install on a device

```bash
exec zsh                      # pick up ANDROID_HOME / PATH
./gradlew assembleBetaDebug   # → app/build/outputs/apk/beta/debug/app-beta-debug.apk
```

On the phone: enable **Developer options → USB debugging**, plug it in, accept
the RSA fingerprint prompt (`adb devices` should list it), then:

```bash
adb install -r app/build/outputs/apk/beta/debug/app-beta-debug.apk
```

Open the app, grant the permissions (mic, notifications, Bluetooth), pick the
mic input in Settings, switch the service on from the blue screen, then use
the watch's play/pause buttons to record. Keep the app/service alive; if
another music app starts playing it may take media-key routing away (by
design — it behaves like a normal music app). The lockscreen/shade media
card follows the same mapping: its transport button records while idle
and stops-and-sends while recording; swiping the idle card away turns the
media buttons off.

Note: media-key and Bluetooth behavior must be tested on a physical device —
the emulator does not exercise AVRCP.

### Dev variant

The app has two build flavors that install side by side on the same phone,
each with its own data and settings:

| Flavor | Package | Launcher name | Default server env |
|---|---|---|---|
| `beta` | `com.bluesmart.recorder` | Blue Smart Recorder | beta |
| `dev` | `com.bluesmart.recorder.dev` | Blue Smart Dev | dev |

`beta` is the stable app; `dev` is where work-in-progress builds go
(`./gradlew assembleDevDebug`, unit tests: `./gradlew testDevDebugUnitTest`).
The env default only applies until a different one is picked in Settings.

### Remote deploy over ADB (Tailscale)

```bash
scripts/deploy_remote.sh [--skip-tests] [--skip-install] [--launch] [host:port]
```

Runs the unit tests, builds the dev APK and — only if both pass — installs it
on the phone over wireless ADB. It only ever installs `com.bluesmart.recorder.dev`;
the stable app is never touched. `--skip-tests` redeploys a build already known
to be green, `--skip-install` stops after the build (no phone needed),
`--launch` opens the app after installing.

The target `host:port` is resolved in this order: the argument,
`$BLUE_SMART_ADB`, then `scripts/.adb-target` (gitignored, one `host:port`
line). Use the phone's Tailscale IP and the port shown under Wireless debugging.

Manual, one-time steps on the phone (not done by the script): enable
**Developer options → Wireless debugging**, then pair this computer with
**Pair device with pairing code** and `adb pair <ip>:<pairing-port>`. The
pairing persists, but the connect port can change each time wireless
debugging is turned on — that is why it lives in `.adb-target` rather than in
the repo. Exit codes: 2 tests, 3 build, 4 device unreachable/offline,
5 unauthorized (accept the prompt on the phone / pair again), 6 install.

### Recording with the screen off

Start the service from the open app. A microphone foreground service may only
be started while the app is visible; once running, it keeps mic access with
the screen locked. If the system kills it, open the app and switch the
service on again (it does not restart itself).

On Xiaomi / POCO (HyperOS / MIUI), also set: Settings → Apps → Blue Smart
Recorder → **Battery saver: No restrictions**, and enable **Autostart**.

### Bluetooth headset mic

Headsets connected for music (A2DP) only send audio to the ear. Their mic
works only over the **call link** (HFP/SCO or LE Audio). When a Bluetooth mic
is selected, the app opens that link before recording:

- The record button turns **amber** ("Connecting headset mic…") for ~0.5–3 s,
  then red when capture really starts. Pressing again while connecting
  cancels (no file). If the link doesn't open within 4 s, the take falls
  back to the phone mic (logged).
- Quality is call quality (16 kHz or 8 kHz, mono). While the link is open,
  anything else playing goes to the earbuds in call quality too.
- **"Keep headset in call mode"** switch (experiment): keeps the link open
  while the service runs, so takes start instantly and there's no mode
  jump on every take. The cost is that the earbuds stay in call mode the
  whole time. OFF = open/close the link around each take.

### blue: send takes to the voice server

Drawer → **Blue**. The service has two modes; the app always starts it in
`blue`, and the drawer chip shows it (`blue` / `recorder`):

- **Recorder**: a take is saved as a WAV file (everything above). No screen
  arms this mode anymore; it remains for service starts without a mode
  (e.g. adb).
- **blue**: a take is encoded in memory (Opus in Ogg, nothing is written to
  disk), uploaded to the voice server, and the phone says "Sent" or
  "Error, …" with the voice chosen in **Voice**.

The blue screen has a power button (blue = armed in blue mode) and a large
record button; the watch's play/pause does the same as the record button. A
ring around the button means an upload is in flight, and a new take can
start meanwhile. The icon at the top right opens the secretary's web client
in the browser. Takes shorter than 0.3 s, or silent because the OS blocked
the mic, are not sent. A take that fails to upload is reported and dropped.

Drawer → **Settings** (below blue):

| Setting | Notes |
| --- | --- |
| Microphone, Keep headset in call mode | Input for takes and STT |
| Codec | `Opus / OGG` (Android 10+, default) or `WAV`; WAV is also the automatic fallback when the Opus encoder is missing |
| Quality | Opus bitrate: 16 / 24 / 32 kbps (24 kbps ≈ 180 KB per minute) |
| `dev` / `beta` | Which secretary stack receives the takes; each has its own URL |
| Server URL | Base URL of that stack. Defaults: `https://example.ts.net:8443` (dev), `https://example.ts.net` (beta). `https://` is assumed when no scheme is typed |
| Check icon | Asks `/voice/health` and `/agent/health` behind that URL |

How a take travels: the app posts the audio to
`<server URL>/voice/transcribe?forward=1&client_id=<this phone>`. The voice server
transcribes it and hands the text to the secretary; the reply shows up in the
web client, which the globe button opens at `<server URL>`. The phone follows
the turns it started on the secretary's event bus
(`wss://<server>/agent/events`) and reads their replies aloud.

Drawer under **blue**:

| Screen | What it does |
| --- | --- |
| blue | Service toggle, big record button; bus dot + `dev`/`beta` chip, chat icon with an unread badge; while recording, the time, seconds left near the limit and who started the take |
| Chat | Last 50 messages on the bus (memory only). Tap a reply to hear it again, long-press to copy |
| Voice | Speak replies, say "Sent", catch-up limit; TTS engine, language, voice, rate, pitch, output, test |
| Hands-free | Conversation loop plus the full chat block; a gear opens the settings in one scrolling block: hands-free and media-buttons switches mirroring the bottom row, one silence window, optional voice threshold (measure-only calibration — the slider ratchets up to the loudest level heard), pause trimming |
| Settings | Mic, codec, server URL; max take length (blue takes stop and are sent at the limit, default 3 min); "Start a take from" switches per sender (watch, phone, Bluetooth buttons, Android Auto, other), all on by default |

Every settings screen's section header carries two pin toggles: the gear
mirrors the section into the Blue view's quick settings, the teal SMS
glyph into the SMS view's. The panels keep independent pin sets — the SMS
panel renders every section pinned for it (any screen's, not only the SMS
settings') — while the settings themselves stay shared, so an edit in one
panel lands on the section's own screen and in the other panel. The teal
accent marks SMS mode throughout: the drawer's SMS icon, the pin toggles
and the SMS panel's header.

Watch controls in blue mode are remappable in the Takes settings — the
defaults: play/pause records, **previous** repeats the last reply,
**next** cancels an open take or queues behind a running reply. The
lockscreen card's two side buttons and transport control follow the same
mapping; one of the actions any slot can hold is **Mute on/off** — it
flips the app's global mute (no speech, prompts or earcons; takes keep
working) and shows the state as its icon: a slashed speaker while
muted, a plain one while the app can be heard. The watch's track title follows the
turn: `Sent…`, `Thinking…`, then the first words of the reply.

Who started each take (the media controller's package) goes to a persistent
command log: Log screen → history icon.

**Hands-free conversation** (Drawer → **Hands-free**, default off): the loop
the web client's voice mode has, on the phone. Once nothing is recording,
speaking or queued to speak, uploading or waiting for a turn, the mic
reopens by itself — speak, and the reply is read while the next take waits
for you. The screen is the loop controls on top — record button, a
hand-icon toggle for the loop and a cancel X while a take is open —
with the full chat block below; the bottom row reads settings gear, the
media-keys (headset) toggle, the hand toggle, the Text prompt
(keyboard) toggle and the mute (speaker) toggle, in the settings' order. Text prompt opens an input row
to type or paste a prompt; send submits it to the followed conversation
like a transcribed take, and the keyboard shrinks the chat rather than
covering the controls.
The gear opens one scrolling block whose switches are grouped on top:
"Media Buttons for Record" (mirror of the headset toggle), "Hands Free"
(alias of the hand toggle — voice detection is implicit in hands-free),
"Silence that ends the take" and "Rearm when agent replies" (greyed out
while Hands Free is off), then "Music ducking" — one of Off,
Duck (transient may-duck audio focus; Medium = the system's normal duck,
High = the same request with assistant usage for the strong duck), Pause
(transient audio focus — music apps pause and resume when it is abandoned;
a play key is sent if nothing resumed 1.5 s later — with media buttons on,
a play that lands on our own session within 1 s of it is dropped, never a
take)
or Volume (`STREAM_MUSIC` lowered to a % of its index — 0–60 % in 1 %
steps — restored unless you moved it meanwhile); only the picked mode's
own knob shows. The one criterion applies both while a take records and
while Blue speaks, whenever another app's media is playing, and is undone
once the take closes or the speech ends; the "Different while Blue speaks"
switch splits it into two — "While you record" and "While Blue speaks",
each with its own mode and knob. The armed silent loop never takes the
audio focus, so another player's music keeps sounding with the media
buttons on — takes and speech duck or pause only *their* playback (ours
never counts). Below them sit the voice-threshold slider
(optional — off hands every voice call to the server VAD; the crosshair
button toggles a measure-only mic capture — no take, nothing is sent — and
the slider ratchets up to the loudest level heard until it is tapped
again) with a live mic-level meter and a silence-run countdown, then the
take-detection report and the audio options. One window, `vadSilenceMs`
(default 1.2 s), rules the cut:
that much quiet after voice closes and sends the take; that much quiet
before any voice discards it. Takes that never cross the voice threshold
(`silenceThreshold`, RMS ×1000 — when enabled) are dropped as "Nothing
heard", and the first silent take pauses the loop — a silent take is one
with no voice in it: a voiced take that transcribes to nothing does not
count. Connecting (starting the service in blue mode) leaves the loop
paused too, so the mic never opens by itself on connect — the first take
comes from you (record button or media keys). Stopping speech (the
**stop speaking** media action) brakes it too — Blue does not ask for a
take afterwards, though a later reply is still read normally and the loop
resumes from there. Muting the app (bottom-row speaker, notification
panel, or a media key mapped to **Mute**) suspends the loop instead: the
hands-free toggle stays selected but disabled, and unmuting restores it —
unmute never opens a take by itself; the first take is always yours.
While a call owns the audio route the mic does
not reopen — it resumes by itself once the call ends, without counting as
a pause. Another app's music does not hold it back: hands-free wins over
their music (staying quiet while it plays is music mode's job), so the mic
reopens normally and the "Music ducking" setting decides what happens to
the music during the listen window — a silent window is a silent take and
pauses the loop like any other. Any take you start resumes it — and with "Rearm when
agent replies" on (default off), a reply meant for this phone resumes
it too, the mic reopening once the reply has been read; the toggle off
never re-arms. The blue screen and the
chat's record button show "hands-free paused" meanwhile. Loop reopens are
the app itself — "Start a take from" switches do not gate them. Saying
"stop" or "parar" alone turns hands-free off without sending a turn. Long
pauses in a take collapse to a short breath before upload when "Trim long
pauses" is on (`trimPauseMs`, default 1 s). Hands-free takes take a two-phase
path — transcribe first (`POST /voice/transcribe` without `forward`), then
submit the prompt over the phone's own bus socket — so the stop-word check
can drop a take before it becomes a turn; while the socket is still
reconnecting the prompt queues behind the `hello` (the server attributes
nothing that lands before it), and if the bus is down the blob is
re-uploaded with `forward=1` like a normal take.

**Server side:** `scripts/bdirector` publishes each stack through Tailscale
Serve on its own HTTPS port of the Mac's tailnet name (beta 443, dev 8443):
`/` is the web client, `/voice` the voice server, `/agent` the secretary. The
servers themselves listen on localhost only. This needs HTTPS certificates
enabled for the tailnet, and Tailscale running on the phone.

Plain HTTP is allowed only to `127.0.0.1`, for testing over USB: run
`adb reverse tcp:8022 tcp:<client port>` and set the server URL to
`http://127.0.0.1:8022` (the web client's dev server proxies the same paths).

### SMS: text the secretary over plain SMS

Drawer → **SMS**. The user-side view of the `blue-sms` path (see
`docs/project-features/blue-sms.md`): the Blue SMS Android gateway +
client next to the server do the talking to the director; this screen is
the user's thread — one conversation with the secretary over standard
SMS, for when the phone has no data connection.

- One dumb thread, persisted across restarts (no conversation switching —
  the client tracks the active conversation server-side). Bubbles show
  the raw wire text, `__hdr` control line included; a header-only SMS
  (`__hdr mus=…`) lands in the thread without a spoken body.
- The top bar leads with the session dot: green while the session is
  believed live — the last *sent* outbound sits inside the server's
  `session_idle_s` window (2h default) and is newer than the last
  `ses=off`; gray when never sent, expired, or ended. Tapping it texts
  a header-only `__hdr ses=off` — the holder's offline close path —
  and marks the session ended. The server-number chip next to it opens
  the SMS settings.
- Multiline composer + send button; the mic button dictates live into
  the field at the cursor (partials stream in, the final text lands
  editable before send — no auto-send outside hands-free) with the SMS
  screen's own STT settings — engine, languages and mic source,
  defaulting to the on-device recognizer. While a take is live an X
  button cancels it and lifts its text back out of the field. Under the
  hands-free toggle, recognized text sends straight away and the mic
  re-arms after each reply has been read.
- Inbound replies are read aloud with the header stripped (`__QUIET__`
  bodies are painted, never spoken), each in its own language — an
  explicit `__hdr lng=` wins, then the bundled ML Kit Language ID
  (~1 MB, fully on-device: no `lang` needs to cross the air) guesses
  it under a 0.5 confidence floor, and an undetermined guess falls
  back to SMS settings' "Speech language" (Auto: the take's first
  language); tap a reply to hear it again (or
  stop it), long-press to copy, tap a failed send to resend. The
  speaker icon reads/stops the queued replies; the hand icon is the
  loop; the gear opens the quick settings. The bottom status line
  carries server-side state only — send results, quiet replies, the
  missing-number warning.
- The `__hdr` first line carries phone→client config: `v=last|all`
  (how many of a turn's spoken replies cross the air) rides the next
  send whenever it changes — and an empty thread makes the next send a
  first-session config dump. `mus=on|off` header-only SMS from the
  server switches music mode: replies are painted, not spoken. The
  session dot's tap emits the other way — a header-only `ses=off`
  ends the holder's session.
- Dual-SIM: which SIM outbound SMS leaves on is picked in SMS settings
  — "Sending SIM", a dropdown once ≥2 active subscriptions list
  ("Default SIM" is the platform's own choice). The control asks for
  `READ_PHONE_STATE` + `READ_PHONE_NUMBERS`, explains itself while
  denied or single-SIM, and offers an "Open system settings" shortcut
  once a request comes back still denied. The pick persists and the
  send path resolves it per message: without the permission the default
  SIM sends, a SIM whose number the platform refuses still lists as
  "Carrier · SIM n", and a picked SIM that is later removed falls back
  to the default rather than failing the send.
- Settings (drawer → **SMS** below Connection, or pinnable into either
  view's quick settings like every other section): server phone number,
  sending SIM, the all-vs-last spoken preference, clear history, and
  the record button's STT.
- Standard SMS both ways: outbound multipart is automatic, inbound
  parts are reassembled by concatenation reference before they reach
  the thread.

Not yet checked on a phone: the pre-skip the platform Opus encoder reports,
and how the spoken report shares the audio output with the silent stream and
with the headset's call mode.

### Automating STT over adb (debug builds)

The automation hooks live in **BlueSmart Lab** (`:lab` module,
`com.bluesmart.lab`) — build and install it first
(`./gradlew :lab:assembleDebug && adb install lab/build/outputs/apk/debug/lab-debug.apk`).

```bash
scripts/stt_bench.py --diagnostics                                  # engines, languages, model status
scripts/stt_bench.py --files rec_20261114_093149.wav --engines all --languages es-ES
scripts/stt_bench.py --corpus corpus/ --engines android-ondevice,android-google --languages es-US,en-US
scripts/stt_bench.py --live 8 --engines android-google --languages es-US   # phone unlocked, speak
```

`--corpus` pushes `*.wav` (with optional `*.txt` reference transcripts for
WER) and writes `out/<time>/summary.csv` plus the pulled sidecars. Under the
hood:

```bash
PKG=com.bluesmart.lab
adb shell am start -n $PKG/.MainActivity        # MIUI won't start the process from a broadcast
adb shell am broadcast -n $PKG/.stt.SttAutomationReceiver -a $PKG.action.STT_RUN \
  --es engine android-ondevice --es file rec_x.wav --es languages es-ES,en-US \
  --es options '{"maxResults":3,"pace":"fast"}' --es runId r1
adb logcat -s BlueSmartStt     # STT_RESULT {...} per attempt, STT_DONE {...} per run
```

Actions: `STT_RUN` (`engine` = id or `all`, `file` or `source` =
`phone-mic`/`headset-mic` + `seconds`, `languages`, `options`, `runId`),
`STT_DIAGNOSTICS` (writes `files/stt/diagnostics-<runId>.json`),
`STT_DOWNLOAD` (`engine`, `languages`). Recordings work with the screen
locked; live mic runs need the app in the foreground (send them to the
activity with `am start … -a $PKG.action.STT_RUN`). The receiver only
exists in debug builds.

### Debugging over adb

```bash
adb logcat -s BlueSmart                          # event log: commands, sender app, takes
adb shell cmd media_session dispatch play        # simulate "record" (idle)
adb shell cmd media_session dispatch pause       # simulate "stop & send" while recording (records while idle)
adb shell cmd media_session dispatch next        # its mapped action (default: cancel/queue)
adb shell dumpsys media_session | grep -A14 com.bluesmart   # state, metadata, buttons
adb shell ls -l /sdcard/Android/data/com.bluesmart.recorder/files/recordings/
adb pull /sdcard/Android/data/com.bluesmart.recorder/files/recordings/ ./recordings/
adb shell am start-foreground-service -n com.bluesmart.recorder/.service.RecordingMediaService
```

Each saved take logs its duration and peak amplitude. `peak 0` means the OS
silenced the microphone (typically: service started from the background).
