# blue-telegram — Telegram transport

`blue-telegram/` — Telegram path for Blue Secretary: one `client/`
service **per environment** — a `python-telegram-bot` bot that
long-polls the Bot API (no inbound port to publish) and bridges every
allowed chat to *its env's* director event bus. Canonical detail
(commands, policies, config, deployment): `blue-telegram/README.md`.

- **Chats are devices**: each allowed `chat_id` opens its own bus
  WebSocket hellod as `client: "mobile"`,
  `client_id: "telegram-<chat_id>"` — a first-class follower with its
  own server-side pinned focus (event-bus §11). Coupled by default;
  `/use <ref>` decouples and pins the chat to a conversation,
  `/follow` couples again. `new_conversation`/`resume_conversation`
  tools invoked from a chat's own turn isolate to that chat
  (`focus_directive`). With one human user, nothing is tagged by
  person.
- **Inbound**: text → `prompt` on the chat's tracked conversation;
  voice/audio/video note → downloaded via the Bot API and posted
  verbatim to the shared STT `POST /transcribe` (the service decodes
  ogg/mp3/mp4), transcript becomes the prompt. `/list`, `/use`,
  `/new`, `/interrupt`, `/off`, `/on`, `/timeout`, `/verbosity`,
  `/auto`, `/status`, `/help`
  manage per-chat state and never reach the agent. A second command
  family — `/projects`, `/plans`, `/queue`, `/dispatch`, `/sessions`
  — calls the director's `POST /tools/{name}` surface directly with
  `X-Blue-Conversation: <tracked ref>` so conversation-scoped tools
  resolve against what the chat follows; `/dispatch` is a
  secretary-interview-free `dispatch_plan` whose `project_dirty`
  answer retries with `pre_setup=wipe|preserve`. Canonical commands
  are also registered with `setMyCommands` so Telegram's "/" menu
  autocompletes them (aliases excluded).
- **Outbound**: a turn's non-quiet `agent_message`s cross to the chat,
  Telegram `Markdown` first with plain-text fallback, split on
  boundaries under the 4096 limit. `verbosity: all|last`, automated
  turns per `automation: important|all|none` (the SMS `__IMPORTANT__`
  rule by default), `quiet` never crosses.
- **Notification lifecycle** (the SMS session model, per chat):
  `/off` disconnects the chat's bus leg — nothing bus-sourced crosses,
  the chat drops its server-side follower/focus slot, commands keep
  working Telegram-locally; `/on` reconnects it (pinned focus
  restored, no replay), and any plain message or voice note from an
  off chat implicitly reopens it. `idle_timeout_s` of inbound silence
  disconnects silently (per-chat `/timeout`, `0`/`off` = never; new
  chats inherit `defaults.idle_timeout_s`, default 7200 = the SMS
  `session_idle_s` value). Receiving, timeout and activity persist in
  `state_file`.
- **Auth is the Telegram id**: `allowed_chats` glob patterns match
  `chat_id` (a private chat's id is the user's id). Denied chats get
  one "private bot" reply per hour, then silence.
- Lifecycle: `bsec telegram up|down|status --env <env>`
  (`bsec/telegramclient.py`) seeds
  `~/.config/blue-secretary/<env>.telegram-client.yaml` and composes
  the `blue-telegram-<env>` container on the `blue-agent` network —
  outbound to `api.telegram.org` only, no published ports. The bot
  token lives on the env's keeper role
  `blue-secretary/<env>/blue-telegram-client` as the
  `TELEGRAM_BOT_TOKEN` named secret; `up` resolves the rest of the
  wiring (env director + shared STT URLs and access tokens) from Port
  Keeper and injects it as env vars — the config file holds policy
  only (`allowed_chats`, defaults). `up` self-skips with a warning
  when no token exists. Bare-metal envs run the same client as a
  `telegram:<env>` host window (the stack launcher's `tg`
  service — `scripts/blauncher`); dockerized envs ride `docker_bringup`/`bdocker`
  (`bdocker.telegram`). Per-chat pins, settings and notification
  lifecycle persist in a bind-mounted `state_file`.
- Tests: `client/tests/` — fake-bus + fake-sender policy tests.
