# Blue Telegram

Telegram transport for Blue Secretary: a single-user Telegram client —
the high-bandwidth sibling of [Blue SMS](../blue-sms/README.md). One
`client/` component: a Python bot service that long-polls the Telegram
Bot API (no inbound port to publish) and bridges every allowed chat to
the director's event bus.

## Chats are devices, not users

**Each Telegram chat id is treated as just another device connecting
to the secretary** — like having several browsers open. The system
stays single-user: nothing is tagged by person, and when two people
share the bot they simply decouple their conversation tracking, same
as two devices today.

Every allowed chat gets its own bus WebSocket hellod as
`client: "mobile"`, `client_id: "telegram-<chat_id>"` — a first-class
bus follower (event-bus.md §11) with its own pinned focus:

- **Coupled** (default): the chat tracks the server-current
  conversation and moves with every `conversation_changed`.
- **Decoupled**: `/use <ref>` pins the chat to a conversation
  whatever the server shows — each chat follows its own.

Because the pin is server-side, the secretary's `new_conversation` /
`resume_conversation` tools invoked from a chat's own turn isolate to
that chat (`focus_directive`) — "open a new conversation" over
Telegram moves only the Telegram chat that asked. `/list`, `/use` and
`/new` give the same powers as slash commands.

Authentication is the Telegram id itself: `allowed_chats` glob
patterns match the message's `chat_id` (a private chat's id *is* the
user's id; group chats have their own negative ids). Telegram already
verified the sender — a chat id on the list may prompt and receive;
anything else gets one "private bot" reply per hour and is ignored.

## Inbound (Telegram → prompt)

- **Text** → a bus `prompt` on the chat's tracked conversation with a
  client-chosen `tg<hex>` `turn_id`. It queues per-conversation like
  any prompt (`turn_queued` reports the position back to the chat).
- **Voice, audio, video note** → downloaded through the Bot API and
  posted verbatim to the shared STT service (`POST /transcribe` — it
  decodes ogg/mp3/mp4 itself); the transcript becomes the prompt and
  is echoed back as `Heard: <text>`. Empty or failed transcriptions
  answer with a notice, never a prompt.
- **Commands** manage the chat's own state (they never reach the
  agent): `/list` (or `/use` bare), `/use <ref>`, `/new [title]`,
  `/follow` (couple again — the leader rule may move the global
  conversation), `/interrupt` (`/i`, `/stop`), `/off`, `/on`,
  `/timeout [s|Nm|Nh|Nd|off]`,
  `/verbosity all|last`, `/auto important|all|none`, `/status`,
  `/help`. Typing `/` opens Telegram's autocomplete menu — the bot
  registers every canonical command via `setMyCommands` at startup
  (`COMMAND_SPECS`); aliases work but stay out of the menu.
- **Tools-backed commands** call the director's `POST /tools/{name}`
  surface directly (event-bus §tools) instead of prompting the
  secretary: `/projects` (`list_projects`), `/plans` (`list_plans` —
  the tracked conversation's drafts), `/queue [project]`
  (`plan_queue action=list`), `/sessions [project]`
  (`agent_sessions`), `/dispatch <plan> <project> [agent]
  [key=value …]` (`dispatch_plan` — the plan arg resolves by name or
  basename against `/plans`; extra args are tool options verbatim).
  Every tools call carries `X-Blue-Conversation: <tracked ref>` so
  conversation-scoped tools resolve against what the chat follows —
  pinned or server-current — and tool `error`/`message` payloads are
  relayed verbatim. A `project_dirty` answer to `/dispatch` replies
  with the offered remedies; retry as `/dispatch <plan> <project>
  pre_setup=wipe|preserve`.

## Outbound (bus → Telegram)

No SMS-era budget: replies ride Telegram's real formatting and its
4096-character limit is split on line/word boundaries. A turn in the
chat's tracked conversation (or one the chat itself prompted) sends
its non-quiet `agent_message`s:

- `verbosity: all` (default) — every non-quiet message crosses as it
  lands, one Telegram message each.
- `verbosity: last` — only the turn's final non-quiet message, at
  `turn_end`.
- Automated turns (`source_kind: "automation"`) cross per `automation`:
  `important` (default) keeps the SMS rule — only `__IMPORTANT__`
  -marked messages (token stripped); `all` lets every non-quiet one
  through; `none` silences them.
- `quiet` messages (`__QUIET__`/`__WAIT_ON__`) never cross. A
  `turn_end {error}` texts `Error: <error>` back. `notice`s bound to a
  chat's own turn (e.g. a dropped take) are relayed.

Text sends try Telegram's legacy `Markdown` (`**` translated to `*`)
and fall back to plain text when the entity set won't parse. Voice
replies are out of scope for v1 — users wanting audio out should use
BlueSmart.

## Notification lifecycle

Each chat's bus leg has an explicit on/off lifecycle — the per-chat
twin of the SMS client's mono-session ([blue-sms](../blue-sms/README.md)),
with per-chat independence where SMS is one shared session:

- **On by default**: an allowed chat's first contact connects its bus
  leg and it receives until told otherwise.
- **`/off`** drops the leg: no `agent_message`, automation push,
  error or notice crosses, and the chat stops influencing
  server-side follower/focus state. Pin, verbosity, automation and
  timeout are kept; commands keep working (replies are
  Telegram-local). Turn buffers and any queued outbox die with the
  leg — a prompt sent just before `/off` never drains after `/on`.
- **`/on`** reconnects the leg, restoring the pinned focus when one
  exists (the fresh `hello` carries it) and otherwise coupling to
  the server-current conversation. Missed traffic is not replayed —
  it is a live socket, like a network reconnect.
- **Implicit reopen**: a plain text message or voice/audio from an
  off chat flips receiving back on *before* prompting — the SMS
  "next inbound opens a new session" rule. Other commands never
  reopen the leg; `/on` is the explicit path.
- **Idle close**: `idle_timeout_s` seconds without accepted inbound
  activity disconnects the leg silently (the SMS no-goodbye rule —
  no courtesy message). Any inbound update refreshes the clock;
  `/timeout` reports or sets it per chat (`/timeout 30m`, `2h`,
  a bare seconds count; `0`/`off` disables expiry so the chat
  receives until `/off`). New chats inherit
  `defaults.idle_timeout_s` (7200 — the SMS `session_idle_s`
  default). `/status` shows receiving state, the timeout and the
  remaining idle budget.

`/off`, `/on`, `/timeout` and activity persist in `state_file`, so
the lifecycle survives client restarts.

## Deployment

One client **per environment** — a sibling of the env's
`blue-director`, not shared infra (the SMS client stays shared: one
phone). Each env has its own bot: its own `TELEGRAM_BOT_TOKEN`, its
own `blue-telegram-<env>` container or host window, its own config.

```sh
bsec telegram up --env dev      # build + reconcile blue-telegram-dev
bsec telegram status --env dev  # container, config, token presence
bsec telegram down --env dev
```

`bsec telegram up --env <env>` seeds
`~/.config/blue-secretary/<env>.telegram-client.yaml` from
`client/config.example.yaml` on first run, registers the env's keeper
role `blue-secretary/<env>/blue-telegram-client` (its only payload is
the `TELEGRAM_BOT_TOKEN` named secret — the client long-polls, so
nothing listens on the "port"), resolves the whole wiring from Port
Keeper and composes `blue-telegram-<env>` on the shared `blue-agent`
network — outbound to `api.telegram.org` only, no published ports.
With no bot token it seeds the config, warns and skips — the env
keeps the client off until the secret exists:

```sh
port-keeper secret set blue-secretary/<env>/blue-telegram-client TELEGRAM_BOT_TOKEN
```

Wiring is **never config** — the launcher resolves it from Port
Keeper at bring-up and injects it as environment variables, so a
`.telegram-client.yaml` holds policy only (`allowed_chats`, defaults,
`state_file`):

- `TELEGRAM_BOT_TOKEN` — the env's bot token (its keeper role's only
  secret).
- `BLUE_TELEGRAM_DIRECTOR_URL` + `PKEEPER_TOKEN_BLUE_DIRECTOR` — the
  env director's URL and access token (`blue-director-<env>` by name
  on the docker net when the director is dockerized, the host
  gateway + keeper port when host-mode).
- `BLUE_TELEGRAM_STT_URL` + `PKEEPER_TOKEN_STT_SERVER` — the shared
  STT service (`stt-server` on `shared`); voice notes are posted
  verbatim to `POST /transcribe`.

With no director URL the client falls back to echo mode — the
bootstrap behaviour, handy for verifying the bot leg alone.
`state_file` persists per-chat pins, settings and notification
lifecycle (receiving, `idle_timeout_s`, last activity) across
restarts (the container bind-mounts `/var/lib/blue-telegram`). The config file is
watched and hot-reloaded; the env wiring is fixed per launch — an env
that gains a token or a new director restarts the service to pick it
up.

Bare-metal envs run the same client as a `telegram:<env>` host window
(the `tg` service in `run_blue_director.sh`); dockerized envs get the
container through `docker_bringup`/`bdocker` (`bdocker.telegram:
true`).

Local (no docker, no launcher):

```sh
cd client
python3 -m pip install pyyaml websocket-client "python-telegram-bot>=21,<23"
TELEGRAM_BOT_TOKEN=… \
BLUE_TELEGRAM_DIRECTOR_URL=http://127.0.0.1:8766 \
BLUE_TELEGRAM_STT_URL=http://127.0.0.1:8010 \
python client.py --config config.example.yaml
```

## Tests

```sh
cd client && python -m unittest discover -s tests
```

Fake-bus + fake-sender policy tests: the auth gate, per-chat tracking,
crossing policy (verbosity/automation/quiet/`__IMPORTANT__`), commands,
merge/queue handling, state persistence.
