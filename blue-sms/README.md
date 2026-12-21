# Blue SMS

SMS transport for Blue Director: an old phone next to the server does
the actual texting, the network side lives in a dedicated client
container that bridges that phone to the director's event bus.

Two components:

- **`android/` — Blue SMS Android**: the gateway app — a full SMS app
  (reads/writes the shared SMS provider, shows all threads like a
  normal texting app) that also forwards allowlisted inbound SMS to
  the Blue SMS Client over the USB `adb reverse` link and sends SMS on
  request. Every screen badges the header app icon with the link
  state — green connected, amber reconnecting, red down or not
  configured — so the gateway is glanceable without opening Settings;
  the thread list's text strip still carries host details. Targets
  very old Android — minSdk 15 (CyanogenMod 9 / Android 4.0.3) — so it
  is deliberately dependency-light: plain framework APIs, no AndroidX.
  It is a frozen pass-through: raw payload bytes move untouched,
  codecs/policies live server-side, so the app should need no update
  when the protocol's payload handling evolves.
- **`client/` — Blue SMS Client**: standalone Python service in its own
  Docker container, publishing only its listening port (bound to
  `127.0.0.1`). It
  owns the crossing policy: which inbound SMS become prompts on the
  director, which bus events become outbound SMS, and the `__hdr`
  control headers both directions (below). It also owns both sender
  lists — `outbound_senders` (the client allowlist, the only auth gate)
  and `inbound_senders` (observe-only: logged, never served) — and
  pushes their union to the app as its allowlist.

## The director bus leg

The client connects to the director's `WS /events`
(`docs/reference/event-bus.md` is the contract) as `client:
"sms-client"` — a dedicated kind, not a spoken endpoint: its turns get
`speech_assign.target: none` and are never voiced on the Mac or web
clients. Prompts go out as bus `prompt` messages on the same socket;
`hello_ack` and `conversation_changed` keep the tracked conversation
current (v1 is a single conversation — coupled or pinned, no jumping).

**Inbound** (`sms_in` → prompt): the sender must match
`outbound_senders` — the client allowlist and the only auth gate.
Senders matching `inbound_senders` only are observed: their SMS reaches
the log, never the agent (no prompt, no `__hdr` handling, no replies).
For a client, the payload is codec-decoded (`identity` today — UTF-8
cleartext in `payload_b64`), an optional `__hdr` line is parsed and
applied, and the bare text becomes a `prompt` on the tracked
conversation with a client-chosen `sms<hex>` `turn_id`.

**Session lifecycle** (mono-session — one phone holds it at a time):

- **Open**: implicit — the first inbound SMS from an
  `outbound_senders`-matching number (a client) opens the session for
  that phone. Observed-only senders never hold it — their SMS are
  logged, not served.
- **Handoff**: an inbound SMS from a *different* outbound-allowed
  number takes the session — the new phone inherits the tracked
  conversation/pin and the pending replies of SMS-prompted turns; the
  previous phone stops receiving but keeps its stored per-number
  config (verbosity, etc.) for a future takeover.
- **Close — bus event**: the secretary's `sms_session_end` tool emits
  `sms_session {action: "end"}` on the bus; the client closes the
  session (the pin is released, replies and notifications stop).
- **Close — `ses=off`**: an inbound `__hdr ses=off` from the session
  holder ends it — the offline path for a phone with no internet.
  `ses=off` from any other number is ignored.
- **Close — idle**: `session_idle_s` seconds (default 7200 — 2h) with
  no inbound SMS from the holder closes the session; any inbound SMS
  from it resets the clock.
- Closing is always **silent** — no courtesy SMS. The next inbound
  SMS simply opens a new session.

**Outbound** (bus → `sms_out`): while a session is live, a turn in the
tracked conversation sends its last **non-quiet** `agent_message` at
`turn_end` — painted-but-never-spoken text (`quiet: true`, i.e.
`__QUIET__`/`__WAIT_ON__` bodies) never crosses the air. `v=all` (see
below) forwards every non-quiet message instead. Automated turns
(`source_kind: "automation"`) cross only when the agent marked the
message `__IMPORTANT__` — the token is stripped before sending. A
`turn_end {error}` texts `Error: <error>` back. With no live session
nothing crosses; when no app is connected, outbound frames queue in
memory and drain on the next connect.

## Wire protocol

One bidirectional TCP socket per app (the app connects), newline-delimited
JSON, UTF-8:

```
app -> client
  {"type": "hello",   "app": "blue-sms-android", "version": "0.1.0-dev"}
  {"type": "sms_in",  "from": "+54911…", "payload_b64": "…", "ts": 1733…,
                      "sim": 2}   (optional — receiving SIM's sub/slot id,
                                   absent on single-SIM / pre-API-22)
  {"type": "ack",     "to": "+54911…", "ok": true}          (legacy shape)
  {"type": "ack",     "id": "out9f3c1a", "to": "+54911…", "ok": false,
                      "state": "retrying", "attempt": 1,
                      "max_attempts": 4, "retry_in_s": 30,
                      "error": "radio_off", "error_code": 4}
  {"type": "ack",     "id": "out9f3c1a", "to": "+54911…", "ok": true,
                      "state": "sent", "attempt": 2, "max_attempts": 4}
  {"type": "ack",     "id": "out9f3c1a", "to": "+54911…", "ok": false,
                      "state": "failed", "attempt": 4, "max_attempts": 4,
                      "error": "generic_failure", "error_code": 1}
  {"type": "ping"}

client -> app
  {"type": "config",  "allowlist": ["+54911*"]}   (inbound ∪ outbound;
                                                   on connect + on change)
  {"type": "sms_out", "id": "out9f3c1a", "to": "+54911…",
                      "payload_b64": "…",
                      "sim": 2}   (echoed back — reply leaves by that SIM)
  {"type": "pong"}
```

Every `sms_out` carries a client-minted `id` (`out` + 10 hex chars)
that the app echoes on each `ack` status frame for that send. `id` is
optional on decode both ways: a legacy client sends none (status
frames then carry no `id` either) and a legacy app's bare `{to, ok}`
ack is just a log line — old and new peers interoperate. `state` is
exactly `retrying` | `sent` | `failed`; `attempt` is 1-based,
`max_attempts` the configured total; `retry_in_s` rides only
`retrying`; `error` is a stable lowercase machine string
(`no_service`, `radio_off`, `null_pdu`, `generic_failure`, `timeout`,
`exception`, `unknown`) with `error_code` the raw Android result code
when there is one. Unknown extra fields are ignored.

`payload_b64` is the codec channel: today `identity` (UTF-8 cleartext
base64'd); compression/crypto translators plug into the same seam later —
a client config change, not an app update.

The same listener doubles as a loopback health probe for launchers:
`GET /health` answers `200 {"status":"ok"}` (other paths 404, other
methods 405, connection closed after one response). Protocol is
sniffed on the first bytes — an app frame always opens with `{`, an
HTTP request line with a method token; probes are never registered as
app connections and stay out of the log.

## Multipart (concatenated) SMS

Long messages cross as standard concatenated SMS both ways, so the wire
always carries whole bodies:

- **Inbound**: the app parses the TP-UDH concatenation header out of
  each SMS-DELIVER PDU (both the 8-bit and 16-bit reference IEIs) and
  buffers parts by (sender, SIM, reference) until the set completes —
  parts of one message normally arrive as separate `SMS_RECEIVED`
  broadcasts. Only the completed body becomes an `sms_in` (with the
  first part's timestamp); malformed headers degrade to single-part
  pass-through. Same approach as BlueSmart's `SmsReassembler`.
  The UDH's location varies across stacks: `getUserData()` may carry
  it or return the payload with the header already stripped, and
  `getPdu()` may be SMSC-prefixed or the bare TPDU. When the PDU's
  first octet shows UDHI the parser walks the TPDU inside the raw PDU
  (OA, PID, DCS, SCTS, UDL) and reads the UDH from its TP-UD;
  `getUserData()` is only a strict fallback — a well-formed concat
  UDH there is accepted even without UDHI evidence.
- **Outbound**: both send paths split long texts with
  `SmsManager.divideMessage` and send via `sendMultipartTextMessage`.

## Outbound retries & delivery reporting

Gateway-initiated sends (`sms_out`) are retried automatically by the
app when the radio rejects them. Two app Settings fields tune it —
`retry_count` (default `3`, retries after the first attempt, so the
default is 4 attempts total) and `retry_interval_s` (default `30`
seconds between attempts); edits apply to newly scheduled sends
immediately and never force a socket reconnect.

A send is **"sent" when the Android radio accepted every part**
(`Activity.RESULT_OK` on all sent callbacks) — carrier delivery
reports are never awaited (carrier-dependent, often never arrive). A
60 s watchdog per attempt covers callbacks that never come back
(`error: "timeout"`). Retries keep running while the TCP link is down
— the phone already accepted the send; status frames queue and drain
on reconnect — but the retry state is memory-only: if the app process
is killed mid-retry, the retry is lost. A multipart send retries the
**whole message** when any part fails — a part that actually reached
the network despite a lost/late callback may be duplicated; that is
inherent to retrying concatenated SMS through the public API.

On the client, each `ack` resolves by `id`: `retrying` and `sent`
(including success after retries) are log lines only. A terminal
`failed` for a normal outbound send submits **one automated
`system_note`** to the director on the tracked conversation — never a
user prompt — shaped like:

```
[System note: SMS delivery failure — to=<number>, attempts=<n>,
 error=<error>[, sim=<n>]. Message preview: <first 160 chars>]
```

The note runs as a normal automated turn (`source_kind:"automation"`,
`source` = `sms-client`) behind whatever turn is in flight there, and
the secretary decides what to do — stay quiet (`__QUIET__`), inform
the user (`__IMPORTANT__` crosses back per the usual rule), retry
differently, or take another action. The client never texts the user
about the failure directly. To keep reports from looping, a reply SMS
the secretary sends on a failure-report turn is sent non-reporting:
if it also fails, the failure is logged but raises no second note.
With no director configured (echo mode) a final failure is logged
only.

## Debugging: the delivery trail

Every outbound SMS leaves a log trail across the whole path —
director turn → bus → client → app → radio — so a missing reply can
be pinned to the hop that dropped it. Bus-side hops carry the
`turn <tid>`; once a frame is minted, everything carries the
`sms_out <id>` (`out` + 10 hex). Happy path is `INFO`, drops and
failures `WARNING`.

On the client (`blue-sms-client` logger):

- **Director → client** (the crossing decision at `turn_end`):
  `turn <tid> flush: N buffered msg(s) -> M sms_out to <dest>
  (source=<kind> v=<verbosity>)` — or the reason nothing crossed:
  `nothing to send to <dest> (all messages quiet | automation with no
  __IMPORTANT__ | no agent messages | no non-empty text)`,
  `no destination sender`, `<dest> not in outbound_senders`,
  `turn <tid> merged into <tid2>`, `turn <tid> unqueued`,
  `turn <tid> ended on <ref> while tracking <ref>`,
  `turn <tid> ended untracked`.
- **Client → app**: `sms_out <id> to <dest>: '<preview>'` when the
  frame goes on the socket; `queued sms_out <id> to <dest>` while no
  app is connected; `draining N queued sms_out` /
  `drained sms_out <id> to <dest>` on the next connect. Drops warn:
  `sms_out to <dest> dropped: empty body`,
  `sms_out <id> ... app send failed — queued`,
  `outbound queue full — dropped oldest sms_out <id>`,
  `delivery tracking full — evicted sms_out <id>`,
  `drain aborted: app link lost`.
- **App → radio → ack**: the app logs (`AppLog` ring buffer — the
  in-app Log screen, or logcat) `sms_out <id> accepted`,
  `attempt n/m -> <dest>`, `sent to <dest>`, `retrying in Ns`,
  `failed after n attempts`. The client mirrors each `ack` by id:
  `retrying in Ns`, `sent on attempt n/m`,
  `failed after n attempts (<error> code=N)` — plus one automated
  `system_note` when reporting traffic terminally fails
  (`non-reporting send — no delivery-failure note` marks the loop
  guard), and `unknown/evicted delivery` for stale/duplicate acks.

Where the client log actually lands:

- **Dockerized env** (`blue-sms-<env>` container):
  `bdocker -e <env> logs sms` — or `docker logs -f blue-sms-<env>`
  directly.
- **Host window** (the env's screen stack): `bdirector -<env> -x sms`
  attaches the smsclient window (via bdocker: `bdocker -e <env> -x`
  attaches the session). On the daemon supervisor backend,
  `tail -f ~/.cache/blue-director/logs/<session>-*.log` instead.

## Control header (`__hdr`)

A message's first line may be a compact control header — a
space-separated dictionary of `key=value` fields, one line, no JSON,
legible in the phone's raw SMS view:

```
__hdr v=all mode=dec
que hora es?
```

The header is parsed and stripped in both directions — it never reaches
the agent or the user's message view. A header-only message (empty
body) is pure control. Fields are end-to-end: each end applies the ones
it owns and ignores the rest (unknown keys are forward-compatible).

v1 fields:

| Field | Owner | Meaning |
|---|---|---|
| `v` | SMS client | Verbosity: `all` = every non-quiet `agent_message` crosses; `last` (default) = only the turn's last one |
| `mode` | SMS client | `dec`/`decoupled` pins the tracked conversation (bus `focus`); `cpl`/`coupled` follows server-current again |
| `ref` | SMS client | Pin a named conversation (`__hdr ref=2026-12-06#001` implies decoupled) |
| `mus` | phone | Music mode — emitted by the client on `music_mode` bus events (`mus=on` for `enter`, `mus=off` for `interrupt`) as header-only SMS |
| `ses` | SMS client | `ses=off` ends the sender's SMS session — the offline path when the phone has no internet (the online path is the `sms_session` bus event). Only the session holder's `ses=off` applies |

On first contact the phone is expected to send a header carrying all
its sendable config values; the client just applies them.

## `__IMPORTANT__`

The channel marker for unsolicited notifications: an `agent_message`
whose text opens with `__IMPORTANT__` crosses the air even from an
automated turn (nobody asked — wait fires, dispatch notes, spontaneous
agent messages). The token is stripped before sending; it is never
part of the readable SMS. Unmarked automated turns and `quiet`
messages never cross.

## Quick start

Client (local):

```sh
cd client
python3 -m pip install pyyaml websocket-client
python client.py --config config.example.yaml
```

Client (Docker — the deployment shape, managed by `bsec`, per-env like
the director — one `blue-sms-<env>` container per env):

```sh
bsec smsclient up --env dev     # build + run, publishes the keeper port on 127.0.0.1
bsec smsclient status --env dev # container, port, config path
bsec smsclient down --env dev
```

`bsec smsclient up` seeds `~/.config/blue-director/<env>.sms-client.yaml`
from `config.example.yaml` on first run (migrating a legacy shared
`sms-client.yaml`/`sms-gateway.yaml`), mounts it into the container and
resolves `BLUE_SMS_DIRECTOR_URL` + `PKEEPER_TOKEN_BLUE_DIRECTOR` from
Port Keeper — the env-vars override the file's `director:` block and
are never written into it. `bdirector -<env>` opts the env in via the
config's existence (its `sms` service key is a host window on
bare-metal stacks, the container once the env dockerizes).

The file's `director:` block is the fallback/hand-run wiring
(`http://blue-director-<env>:8766` on the docker net,
`http://host.docker.internal:<keeper-port>` or `http://127.0.0.1:<port>`
for host-mode), plus `token` or `user`/`password` when the server
gates (dev `--echo`/`--no-auth` servers need neither). With no
`director.url` the client falls back to echo mode — the bootstrap
log-and-echo behaviour, handy for verifying the app↔client leg alone.

The config file is watched and hot-reloaded; sender-list changes (the
pushed allowlist is `inbound_senders` ∪ `outbound_senders`) are
re-pushed to connected apps live and a `director:` change reconnects the
bus. See `client/config.example.yaml`.

App:

```sh
cd android
./gradlew testDevDebugUnitTest assembleDevDebug
scripts/deploy_remote.sh <host:adb-port>   # installs com.bluesms.android.dev
```

The app defaults to `127.0.0.1:8013` — the fixed phone-side port the
`adb reverse` below lands on the serving env, so a fresh install needs
zero config (`bsec android status` prints the active binding; the
Settings screen can override the pair and its Test server button
probes it). Sender filtering is server-managed — the app has no local
allowlist config.

#### USB link (`bsec android`)

When the server phone is USB-attached, `bsec android up` keeps an
`adb reverse tcp:8013 tcp:P` alive (P = the serving env's smsclient
keeper host port) so the app reaches the client at `127.0.0.1:8013`
on the device — the client's only host exposure (the port publishes
localhost-only; there is no LAN path). The phone side is a fixed port
because there is exactly one gateway phone; the env the reverse lands
on is picked by the `env:` pin in `android.yaml`, or the sole env with
a registered `blue-sms-client` keeper record (several registered envs
without a pin is an operator error; `shared`-era leftover records
never count). A detached
supervisor polls `adb devices` every `poll_interval_s` seconds (20 by
default; `$BSEC_ANDROID_POLL_S` overrides, edits are picked up on the
next tick) and re-issues the reverse on
unplug/replug, device re-enumeration or a keeper port reallocation.
`bsec smsclient
up` ensures it, and it is shared plumbing — `bsec android down` owns the
stop, `smsclient down` never kills it. `adb reverse` needs Android
5.0+ (API 21) on the gateway phone — it is host-side plumbing, so the
app's minSdk 15 is unaffected.

```sh
bsec android up        # reverse now + spawn the supervisor
bsec android status    # supervisor, target serial, binding, app settings
bsec android devices   # adb devices annotated with the target
bsec android down      # stop supervisor + remove the reverse
bsec and …             # short alias for the same group
```

Prereqs: `adb` on PATH (`brew install --cask android-platform-tools` or
`blue-smart/scripts/setup_macos_dev_env.sh`) and USB debugging enabled
on the phone (one-time authorization prompt). With several devices
attached, pin the phone as `device_serial` in
`~/.config/blue-director/android.yaml` (seeded on first `up`, also
carries `env`, `phone_port` and `poll_interval_s`; WiFi-adb `host:port`
serials work too).
`bsec android status` shows the active binding
(`phone :8013 → <env> (host <port>)`) and the app's expected pair
(`127.0.0.1:8013` by default).

## Verifying the loop

1. Point the app at the client (Settings → host/port — `127.0.0.1:8013`
   by default; Test server probes it).
2. Text the server phone from a handset (or `adb emu sms send <num> <text>`
   on an emulator). The client logs `sms_in from=…` either way.
3. With a director configured, the text becomes a prompt and the turn's
   last spoken reply comes back as an SMS — only for senders matching
   `outbound_senders` in `config.yaml` (e.g. `["+54911*"]`). Senders
   matching `inbound_senders` only are logged (`observed only`), never
   served. Without a director, the client echoes `Echo: <text>` under
   the same outbound gate.

## Tests

```sh
cd client && python -m unittest discover -s tests
```

Fake-bus + fake-app policy tests (filtering, headers, verbosity,
notifications, queue drain) plus wire tests over the real TCP socket.
An emulator round-trip check lives in
`blue-sms/scripts/e2e_emulator_echo.sh`.
