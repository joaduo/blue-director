# blue-smart — Android app

`blue-smart/` — Kotlin + Jetpack Compose app: a hands-free voice client
for the secretary plus a standalone WAV recorder. The bus contract it
implements is canonical in `docs/reference/event-bus.md`; tests are
summarized in `docs/project-features/testing-and-development.md`.

Three Gradle modules: `:app` (the app), `:engines` (the shared STT/TTS
engines — `stt/`, `tts/` — plus the mic helpers, `EventLog` and the
bench-style UI primitives both apps use) and `:lab` (BlueSmart Lab,
`com.bluesmart.lab`: a separate installable bench app that exercises the
engines — per-engine diagnostics, full option matrix, transcript
comparison, TTS voice matrix — see `blue-smart/lab/README.md`). The app
never depends on `:lab`.

## Service and capture

- A foreground service owns a Media3 session, so a smartwatch's
  play/pause (and other media keys) toggles a take. The keys route by
  chat view (`blue_media_keys_route`: AUTO — the last-opened view,
  `blue_last_view`, is also the app's start destination — or a pinned
  SMS/Blue route; Audio settings → Takes). Routed to SMS, a record slot
  runs a take on the local `SttHub` (the SMS screen's own STT settings).
  With the SMS view up it runs through the screen's take path and
  resolves by the take-end rule — into the composer while the field is
  up, sent on finish when it isn't; with no view up the hub's direct
  take always sends
  (`sms/SmsHub.kt` `TakeDriver`/`toggleTake`, SMS dispatch in
  `service/MediaActionRouter.kt`). The armed flag
  (`blue_media_buttons`) stays global either way — one headset, one
  session — and its toggle in either bar writes the same pref.
- `ServiceMode`: `RECORDER` saves WAV files; `BLUE` encodes the take in
  memory (`audio/OpusOggSink.kt` platform Opus encoder + hand-written Ogg
  muxer `audio/OggWriter.kt`; WAV fallback) and uploads it with
  `blue/BlueUploader.kt` → `POST <base>/agent/transcribe?forward=1&
  source=blue-smart&conversation=<ref>` (pinned to the take's
  conversation so a mid-take switch can't reroute it). One base URL per
  env (`blue/BluePrefs.kt`, Connection screen).
- Every media control is a named slot (`service/MediaSlot.kt`:
  `play_pause`, `previous`, `next`, `lockscreen_left`,
  `lockscreen_right`) resolved at tap time to a persisted
  `service/MediaAction.kt` (`blue_media_map_<slot>` prefs); the
  notification card renders each slot's mapped action; dismissal only
  turns media buttons off — the service keeps running.
- The session reports the logical state, not the silent stream's: idle
  reads "paused" and recording reads "playing", so the lockscreen card's
  transport button is a real control (▶ records, ⏸ stops and sends)
  instead of a dismissal gesture — only an idle (paused) card can be
  swiped away, which still turns the media buttons off. The reporting
  and command split live in `service/RecorderPlayer.kt`.
- `service/MediaTitle.kt` follows the turn (`Sent…`, `Thinking…`, reply
  preview, `● <s>` take counter counting down to the take limit).

## Replies over the bus

- `blue/SecretaryBus.kt` (OkHttp) keeps a live-only WebSocket to
  `<base>/agent/events` (hello `client: "mobile"`, backoff reconnect);
  sends made while a connect is in flight queue in
  `blue/PendingSends.kt` and flush right after the `hello` — the server
  attributes nothing that lands before it. Each `hello_ack` triggers a
  REST catch-up of
  `/agent/conversations/{ref}/events` with live events buffered and
  deduped by id. A silently dead socket (half-open TCP the OkHttp ping
  can't see) is covered two ways: `blue/ReplySync.kt` polls the same
  endpoint every 3 min (`checkGap`) and applies missed stored events —
  reconnecting the bus when a miss is too old to be latency — and
  opening the chat (`BlueChat.onViewed` → `BlueReplies.chatOpened`)
  kicks the reconnect backoff and runs one gap check immediately.
  `blue/BlueChat.kt` inserts messages by `at`, not arrival order, so a
  late catch-up page lands in position instead of after newer bubbles
  (queued prompts still own the tail).
- `blue/TurnTracker.kt` follows own turns (SENT → HEARD → ANSWERING →
  DONE, plus LOST/FAILED/DROPPED/QUEUED states); `blue/PromptQueue.kt`
  mirrors every conversation's server-side queue.
- `blue/ReplySpeaker.kt` — one queue, status phrases first, markdown
  cleaned by `blue/SpeechText.kt`; speak-last (default) holds the last
  eligible reply for `turn_end`. A reply's server-detected `lang`
  (docs/reference/event-bus.md) picks its voice: the language's own
  pick from the Voice screen (`TtsPrefs.voices`, ISO 639-1 → voice
  name — Automatic there stores nothing) wins; otherwise the first
  OFFLINE installed voice of that language, else any matching voice.
  When no voice resolves, `lang` switches the engine's language via
  `setLanguage` — only on change, and a locale with no usable voice
  data keeps the current language (logged once). A legacy single
  `tts_voice` pick folds into the map under its voice's language the
  first time the voices list can name it. Tap-to-read a bubble speaks
  it in its stored `lang` too.
- `blue/ConversationSync.kt` — coupled/decoupled focus, `focus_directive`
  handling, title sync.
- While the agent works, the chat shows a transient centered work line
  fed by live `journal` frames — one letter per event (`T` thought,
  `C` command, `E` edit, `W` web, `R` read, `P` permission wait) plus
  elapsed time; it clears at the next reply bubble or `turn_end`
  (`blue/BlueChat.kt`, `ui/blue/ChatText.kt`).
- `__QUIET__` replies are excluded from speech, "repeat" and the
  hands-free mic wake (see the message-directives contract in
  `docs/reference/event-bus.md`).

## Hands-free mode

- The `Blue` screen is the app's start screen: fused top row (connection
  dot, env dropdown, conversation picker, plan drafts — the shown
  conversation's groups, so the pinned conversation's while decoupled),
  edge-to-edge message list, bottom row of user-pinned quick-settings toggles
  (`QuickSection`/`QuickPanel` registry in `blue/BluePrefsUi.kt`,
  `ui/blue/QuickSettings.kt`). Every section header on a settings
  screen carries two pins — gear for the Blue panel
  (`blue_quick_show_*`), SMS glyph for the SMS panel
  (`blue_quick_sms_show_*`, seeded once from the shared flags); the
  panels are independent but the settings they edit stay shared.
  Each chat view's bottom row is its own decoupled configuration:
  `BluePrefs.bottomButtons` (`blue_bottom_buttons`) for the Blue bar,
  `SmsPrefs.bottomButtons` (`sms_bottom_buttons`) for the SMS bar —
  both pick from the shared `BottomBarButton` set (settings gear,
  hands-free, text prompt, media keys, mute; the record/cancel buttons
  always stay) and both bars render in their own order — gear, media
  keys, hands-free, text prompt, mute on Blue; gear, hands-free, text
  prompt, media keys, mute on SMS.
- Hands-free loop (`blue/HandsFree.kt` + `audio/SpeechGate.kt`/
  `SpeechActivity.kt`): reopens the mic once idle, but only when a
  reopen is owed — owed by the turn's LAST auto read running to
  completion (`ReplySpeaker` flags it at `turn_end`: the reply
  released from the speak-last hold, or the last one enqueued when
  speak-last is off) or by the user arming the loop itself. Manual
  bubble reads, repeats and reads cut short never wake it; neither do
  suppressed replies (quiet, muted, dead engine). Silent takes,
  cancels, a tap on the speaking bubble, stop-speaking, agent
  interrupts and send failures brake it; user takes resume it.
  Mechanics in `service/HandsFreeLoop.kt` (`micReopenOwed`, `armed`,
  `pause`/`resume`).
- The global mute (`blue_muted`; bottom-row speaker, expanded
  notification panel, or any media slot mapped to `MediaAction.MUTE`)
  drops every sound — speech, prompts, earcons — while takes keep
  recording and sending. It does not clear `handsFree`: the loop stays
  selected but suspended (the toggle renders selected-but-disabled on
  the bottom bar and the panel) and the mic never reopens while muted;
  unmuting restores the loop without opening a take — the next spoken
  reply re-arms it.
- Earcons for reply/no-reply/take-limit plus take beeps
  (`blue/BeepSynth.kt`, `blue/Earcons.kt`), rendered like the voice
  server's `BEEP_DEFAULTS`.

## SMS mode dictation

Details in `blue-sms.md`; the SMS chat's take pipeline:

- The composer field (`sms_text_prompt`, toggled by the bar's keyboard
  icon while `TEXT_ENTRY` is in the SMS bar) decides whether a take is
  tracked: field up → partials stream at the cursor and finishing lands
  the text (`TakeSpan`) — a visible composer means review-then-send
  however the take was started, hands-free and media keys included;
  field hidden → the take is untracked and finishing sends it ("no text
  prompt" mode). Hiding it mid-take
  detaches the span — the take still sends on completion; showing it
  mid-take just appends the final text at the draft's end.
- Pressing the composer send while a take records reads dictate &
  send: `sendOnTakeEnd` flags the finish, the take's final text lands
  and the whole resulting draft ships (the button tints pending —
  "Send dictated text" — and `cancelTake` clears the flag).
- While a take is live the record button's glyph previews the finish:
  a stop square when the text lands in the field, a send arrow when it
  ships (a queued dictate-&-send, or no composer to land in) —
  `SmsUiState.takeSendsOnFinish`/`resolveTakeEnd` in
  `ui/sms/SmsTakeSession.kt`.
- The top bar leads with the session dot (`sessionLive` in
  `ui/sms/SmsTakeSession.kt`): green while the last *sent* outbound sits
  inside the server's `session_idle_s` window (`SESSION_IDLE_MS`
  mirrors the 2h default) and is newer than `SmsPrefs.sessionEndedAt`
  — gray when never sent, expired, or ended. Tapping it sends a
  header-only `__hdr ses=off` (`SmsHub.send(text, extraFields)` — a
  send with a one-shot control field and empty body is pure control)
  and writes the marker; a later send believes the session live again.
  The server-number chip opens the SMS settings.

## Variants and deploy

- `app/build.gradle.kts` `env` flavor dimension: `beta`
  (`com.bluesmart.recorder`, stable) and `dev`
  (`com.bluesmart.recorder.dev`, "Blue Smart Dev") install side by side;
  `BuildConfig.DEFAULT_ENV` sets the pref default per flavor.
- `blue-smart/scripts/deploy_remote.sh` runs `testDevDebugUnitTest` +
  `assembleDevDebug`, then `adb connect` + installs only the dev APK over
  wireless ADB (Tailscale); never installs the stable package. Phone-side
  wireless debugging + `adb pair` are manual one-time steps.
- The drawer's Changelog entry (`ui/AppShell.kt` →
  `ui/changelog/ChangelogScreen.kt`) shows the build hash and the last 10
  meaningful repo commits. The data is baked in at build time: the
  `generateChangelog` task in `app/build.gradle.kts` runs
  `scripts/gen_changelog.py` (skips merges, plan-only and mechanical
  commits) into a generated `changelog.json` asset, so the installed app
  never needs `.git`. No-git builds fall back to a pre-generated
  `app/changelog.json` (gitignored; `gen_changelog.py --out app/changelog.json`),
  else the screen marks the commit list unavailable.
- Auth: per-env username + H1 in settings (`BluePrefs`/`ClientAuth.h1`) —
  Basic on REST and on the WS handshake (credential model in
  `docs/project-features/port-keeper.md`).
