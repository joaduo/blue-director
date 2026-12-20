# bluedirector — secretary server

The secretary server (`bluedirector serve`, Port Keeper role
`blue-director/<env>/blue-director`, dev :8766) owns conversations,
turns, the event bus, the REST surface and the secretary's own agent
session. This file summarizes capabilities and locations; the bus
contract is canonical in `docs/reference/event-bus.md` and the operator
API walkthrough in `docs/reference/agent-usage-guide.md`.

## Conversations and turns

- `bluedirector/secretary/` — `Secretary` package: every open conversation is a
  `ConvContext` (session file, `Conversation` records, own `AgentChat`,
  `turn_lock`, active-turn count, prompt `queue`); `_ctx` is the current
  one, `_contexts` maps every open ref. `Secretary` is assembled from
  mixins: `core.py` (`CoreMixin` — `ConvContext`, `__init__`, context
  plumbing, lifecycle, the prompt queue, turn/streaming, emit/finalize),
  `tools.py` (`run_tool` + the `_tool_*` surface), `checkout.py`
  (checkouts, merges, overview probes, dispatch publish),
  `plans.py` (plan dirs/groups, queue-entry views), `oncall.py`
  (`notify_dispatch` + the on-call secretary), `waits.py` (`__WAIT_ON__`
  registry).
- Turns pin their `ConvContext` (`_turn_ctx`) and close over it: records, tool
  calls, journal frames and bus events are stamped with the turn's own
  ref (`_emit`), so `resume`/`new_session` switch at once — even mid-turn
  or from inside a tool.
- `Secretary.submit` is the per-conversation FIFO behind bus `prompt`s
  and `POST /conversations/{ref}/prompt`: a busy conversation queues the
  prompt (`turn_queued`) and a drainer runs the waiting batch as ONE
  turn; `drop_queued` (bus `unqueue` /
  `DELETE /conversations/{ref}/queued/{turn_id}`) removes a waiter.
  Queues persist in the store's `index.json` (`queued`) and re-arm at
  boot (`restore_queues`).
- Per-client conversation focus (coupled/decoupled pins,
  `focus_directive`, `conversation_identity`) — contract
  `docs/reference/event-bus.md` §11; server side in
  `bluedirector/bus_runtime.py` +
  `Secretary.new_session(activate=)`/`conversation_identity`.

## Backends and the secretary's agent session

- Backend selection: `BLUEDIRECTOR_BACKEND` env > `agent.secretary.backend`
  > `auto` (= `blue-agent`). For testing, bind conversations to the
  **echo** ACP agent (`echo-acp` — verbatim replies, `!sleep N` holds
  a turn) via `agent.secretary.agent`; it is what the e2e stack uses.
- `bluedirector/agent_chat.py` `AgentChat` — one conversation's agent
  session on the secagent sidecar: creation prompt, journal-read turns
  woken by the sidecar's SSE, `send_stream` yielding each message as the
  journal sees it; journal frames surface as stored `journal` bus events.
- Per-conversation agent + model: picked at creation
  (`POST /conversations/new {agent, model}`, `new_conversation` tool,
  client pickers), stored as `meta` records, validated against the
  sidecar's `GET /models` (proxied as `GET /secretary/models?agent=`).
- The conversation→session mapping persists as a `blue_id` meta record;
  resume rebinds the same sidecar session, and an unbound conversation
  gets a one-shot condensed transcript primer on first send.
- `AgentChat.steps()`/`fork()` rebind the conversation to a fork of the
  agent session (sidecar `GET /sessions/{id}/steps` +
  `POST /sessions/{id}/fork`; the anchor is a node id for devin, a
  message uuid for claude); the new `blue_id` lands as a
  meta record so a resume follows the fork.
- Conversation forks (`bluedirector/secretary/fork.py` `ForkMixin`)
  seed a NEW conversation from a slice of an existing one — the source
  is untouched. `fork_conversation(ref, mode=...)` has two modes over
  one anchor bubble (a stored `journal` event id — `fork_messages(ref)`
  lists the user/agent `msg` records paired to their anchor ids):
  `quote` copies the `before`/`after` window of messages (cap 50 each)
  into the new file as `msg` records interleaved with synthetic
  `journal` events in real-turn order (the stage renders the same
  bubbles and they stay anchorable for nested forks) and the fresh
  agent session gets the extract through the resume primer; `full`
  maps the anchor to the bound session's forkable step — claude pairs
  `user`/`assistant` steps to same-kind frames, devin snaps an
  agent-bubble anchor to its turn's `prompt` step — forks it
  (`POST /sessions/{id}/fork`), copies every non-meta record up to the
  anchor (fresh event ids) and binds the new conversation to the
  forked `blue_id`. On a seeded conversation only post-seed turns
  (records after `meta.forked_from`) map to the bound session — a
  quote seed was never prompted to it, a fork-bound session's journal
  starts empty and its steps are clipped at the recorded `target`
  node — so an anchor inside the seed can't map and degrades like any
  unmappable one. A full fork that can't map — no session bound, no
  forkable steps, journal or steps out of coverage — degrades to a
  `[0, anchor]` quote (`fallback: "quote"` + `fallback_reason` in the
  response) and keeps the requested `(fork)` title suffix; a busy
  source is the only refusal (409 `conversation_busy`). Session forks
  carry transcript/context only — file state is never rewound.
  Provenance rides a `meta.forked_from` record (mode, source
  ref/title, its plan names, the range/target) plus a stored `notice`
  ("Quoted N messages from…"), and the primer's system note names the
  forked source to the new agent.
- `SessionStore.check_mode` stamps the backend family (`journal` vs
  `records`) in `index.json`; a mismatch boots unbound
  (`mode_conflict`, 409 on turn paths) rather than touching foreign-era
  files.
- `POST /chat/interrupt` halts the in-flight turn via the sidecar's
  session interrupt — clean terminal, partial reply kept with
  `interrupted: true`.

## Event bus and speech

- `WS /events` (`bluedirector/routes/events.py` +
  `bluedirector/bus_runtime.py`) carries live events only —
  `hello_ack` snapshot then live traffic; `GET
  /conversations/{ref}/events` is the only catch-up path. Event ids,
  kinds, sources, `speech_assign`, `message_end` semantics and the
  `__QUIET__`/`__WAIT_ON__` directives (`bluedirector/directives.py`) are
  canonical in `docs/reference/event-bus.md`.
- Transports for weak connections: `POST /chat` (`forget: true` returns
  early) and `POST /chat/stream` (SSE) run through the same pipeline.
- `POST /transcribe` is the canonical remote-mic intake
  (`bluedirector/take_intake.py` `TakeIntake`) — the uploaded blob goes to
  the STT service VERBATIM (all decode lives service-side, so this
  host needs no ffmpeg). The director also owns THE
  local-STT-vs-cloud routing (`transcribe_take` +
  `bluedirector/groq_stt.py`): `stt.model: groq` is cloud-only,
  `stt.fallback: groq` (the default) retries a take on Groq when the
  service is unconfigured or down — the stack transcribes with no
  local whisper horsepower. A gate REJECTION is never cloud-retried;
  preflight degrades to inconclusive when the cloud will decide.
  `?forward=1&client_id=` runs the service's `/detect-speech`
  silence preflight on the blob (422 on silence, no turn minted),
  then a background thread transcribes and submits the transcript as
  that client's turn
  (`202 {turn_id, ref?, conversation_version?}`; `&conversation=` pins
  it, drops close as the usual `notice`); the sync path answers the
  transcript + the gate's `speech_*` report. Either way the answer
  says which engine transcribed: the sync response and error details
  carry `engine` (`stt-service`/`groq`) plus `fallback_from`/
  `primary_error` when the cloud fallback fired; a forwarded take's
  turn carries the same fields as `stt` on its `speech_assign` and
  stored `turn_end` (and on the `notice` when it drops) — see
  `docs/reference/event-bus.md`. `?prompt=` overrides the
  configured whisper base prompt for that request only (ephemeral —
  applies to both paths). `take_store` persists every
  take as-is (raw blob + sidecar) while `save_recordings` is on. The
  voice server's same-named endpoint only delegates here.

## REST surface (beyond the bus contract)

- `GET /plans`, `GET|DELETE /plans/{name:path}` — plan drafts grouped per
  conversation dir under `agent.plans_dir` (`<title-slug>-<id>/`, created
  eagerly, follows renames). DELETE cascades: the draft's agent sessions
  are purged too (409 `plan_busy` while one still works) and
  `agent_delete` removes a session's draft in return — semantics in
  `agent-orchestration.md`. A draft may carry an associated project in
  a leading `<!-- project: name -->` HTML comment (`plan_paths.py`
  `plan_project`/`write_plan_project`) — the dispatch/enqueue default;
  `POST /plans/set-project {plan_path, project}` edits it (registry-
  validated, 400 `unknown_project`).
- `GET /tools` (introspected `_tool_*` surface) + `POST /tools/{name}` —
  journaled via `add_tool`; wrapped for agent CLIs by the home's
  `scripts/secretary-tools` (URL from `SECRETARY_URL` or `pkeeper get`;
  `X-Blue-Conversation` header scopes the call to a conversation).
- `GET /version` — `{sha, branch, date, dirty?}` frozen at boot from
  `BLUE_REPO_*` env (live git fallback), memoized.
- `GET /search/conversations` + `GET /search/agent-sessions` — deep
  search behind the client's opt-in pills (`bluedirector/search.py`).
- `GET /bookmarks` (`?q=` greps text/context/note/title,
  `?sort=date|conversation|text` + `?order=asc|desc`, `?ref=` scopes
  to one conversation), `POST /bookmarks` (`{ref, event_id}` — the
  stored journal event the bubble renders from; idempotent per
  event), `PATCH|DELETE /bookmarks/{id}` (the optional user note),
  `GET /bookmarks/{id}/target` — saved message bubbles
  (`bluedirector/bookmarks.py`): `index.json`'s `bookmarks` map holds
  each bubble's text snapshot, its prompting user message
  (`context`), the conversation title and creation time. Entries
  outlive conversation deletion — reads recompute `dead` flags and
  `target` 404s `{code: "dead_bookmark"}`. Mutations emit
  `bookmarks_changed`.
- `GET /projects/overview[/stream]` — progressive project/checkout probe
  (skeleton SSE event first, per-project events as probes finish).
- `POST /conversations/{ref}/fork` — create a NEW conversation seeded
  from a slice of `ref` (`{mode: "quote"|"full", anchor_event_id,
  before, after, title?, activate?}`); `GET
  /conversations/{ref}/fork/messages` lists the anchorable messages
  (fork semantics above — 400 `ForkError` detail, 409 while busy).
- `POST /conversations/{ref}/...` — rename, delete (two-phase with
  preview), prompt-queue ops; `GET /conversations/{ref}/identity`.
  Filing: `POST /conversations/organize {ref, projects, tags}` (project
  names validate against the registry, tags are free-form),
  `projects` on `POST /conversations/new`, and `project=`/`tag=` AND
  filters on `GET /conversations` — entries and identities carry
  `projects`/`tags`; changes emit `conversation_organized`.
- `POST /tools/host_sleep` — host sleep + `pmset` wake alarm
  (`bluedirector/host_sleep.py`; sudoers fragment from
  `scripts/setup/setup_wake_schedule.sh`).
- `GET|PUT|DELETE /secrets` — the human secret write path
  (`bluedirector/routes/secrets.py`): verified client logins only
  (the `AuthGate` stamps `scope["auth"] = {"kind", "user"}` — service
  Bearer gets 403), the `agent.secrets` config allowlist maps each
  writable NAME to a vault target, and the director brokers into the
  keeper's `PUT|DELETE /credentials/…` with its own identity. Status
  is names-only; values transit but never return; each write is
  audited to `<home>/secrets-audit.jsonl`.

## Secretary tools and memory

- `Secretary._tool_*` surface includes `dispatch_plan`, `plan_queue`,
  `agent_message`, `interrupt_agent`, `agent_delete`, `agent_events`,
  `agent_history`, `agent_sessions`, `list_projects`, `project_status`,
  `repo_status`/`repo_sync`/`repo_branch`, `worker_exec`,
  `new_conversation` (`projects` files it at create),
  `resume_conversation`, `rename_conversation`,
  `delete_conversation`, `list_conversations` (`project`/`tag`
  filters), `conversation_history` (read-only message pages of ANY
  conversation — `ref` + `n`/`before` paging — so a forked or quoted
  conversation can look its source up), `organize_conversation`,
  `set_plan_project`
  (`create_plan_draft` takes `project` too), `agent_backend`,
  `agent_model`, `host_sleep`,
  `gitserver_mirror`, `version`, `memory_read`/`memory_write`.
- Memory lives as `kind:"memory"` records inside the conversation JSONL
  (`Conversation.memory()`/`set_memory()`), injected into the system
  instruction on session (re)create.
- Tool calls scope to a conversation: `create_session`'s `conversation`
  is exported to the session env (`BLUE_CONVERSATION_ID`) and forwarded
  by `secretary-tools` as `X-Blue-Conversation`.
- Titling: after `agent.sessions.title_reminder_user_msgs` user messages
  on a default-titled conversation (default 1 — the reminder rides the
  first user turn), the director appends a one-shot system note asking
  the secretary to rename via `rename_conversation` — and, when the
  topic clearly belongs to a registry project, to file it via
  `organize_conversation`; every rename emits `conversation_titled`,
  every filing `conversation_organized`.

## Configuration and secretary home

- Config: `~/.config/blue-director/config.yaml` + `agent_config.yaml`
  (`<env>.`-prefixed variants via `--env`/`BLUEDIRECTOR_ENV`, strict).
  Canonical key reference: `docs/config.example.yaml` +
  `docs/agent_config.example.yaml`.
- `bluedirector/config.py` `ConfigWatcher` hot-reloads both files
  (`agent.config_poll_s`); `Secretary.apply_config` covers secretary
  agent/model defaults, `BlueRunner.apply_config` covers `agent.runner.*`
  minus `url`/`kind`; `POST /config/reload` triggers manually; YAML
  errors keep the last good config (`config_error` bus event).
- Secretary home: own git repo (`dev`/`beta` branches) cloned into the
  secretary OS user's project dir (`kind: secretary-home`); holds the
  persona (`AGENTS.md` + `.devin/rules/` seeded from `home-skel/`),
  `scripts/secretary-tools`, agent workspace dirs, and `.storage/`
  server-managed state (`conversations/`, `recordings/`, `voices/`).
  Resolution: `--home` > `BLUEDIRECTOR_HOME` > cwd;
  `scripts/setup/create_secretary_home_repo.sh` mints new homes.
- Secrets: `~/.config/blue-director/local.env` (in-home `.local.env` is
  a deprecated fallback).

## Module map — who owns what

Server side (the director process):

- `server.py` — thin wiring only: the `lifespan` that builds the stack,
  `api`, middleware, the `ModeConflictError` handler, and the
  re-exports tests/intra-package callers use. Everything mounted on
  `api.state` is the typed `AppState` dataclass from `app_state.py`
  (the `state` singleton routes and the bus runtime share).
- `routes/` — one `APIRouter` per domain (`chat`, `events`,
  `conversations`, `tools`, `plans`, `projects`, `agents`, `search`,
  `bookmarks`, `misc`); no business logic beyond
  request→call→status mapping.
- `bus_runtime.py` — the `/events` peer layer: presence, per-client
  focus, speaker selection, the turn lifecycle
  (`_announce_turn`/`_end_turn`/`_drain_turn`), prompt queueing
  (`_submit_prompt`/`run_queued_turn`) and the bus message handlers.
- `dispatcher.py` `BlueRunner` — dispatch facade over the secagent
  sidecar: `start`/`send`/`interrupt`/`status`, session cap, checkout
  preparation. The machinery around it lives in focused modules:
  `dispatch_registry.py` (`AgentDispatch`, `SessionRegistry` — the
  registry of live dispatches), `session_watcher.py` (per-session SSE
  pump thread), `session_reaper.py` (poll loop + terminal
  finalization/turn notices), `boot_adoption.py` (`adopt_running` boot
  recovery).
- `secretary/` — the `Secretary` mixins (see *Conversations and
  turns*). `oncall.md` next to `oncall.py` is the shipped on-call
  decision prompt — a prompt asset loaded by
  `Secretary._oncall_prompt` (a `conversations/oncall.md` in the
  secretary home overrides it).
- `sessions.py`/`conversation.py`/`lazy_io.py` — the conversation
  event store; `conversation.py` also owns the shared `slugify` used
  for plan-dir and memory-section names.
- `take_intake.py`/`take_store.py`/`groq_stt.py` — uploaded-take
  intake (see *Event bus and speech*).
- `auth.py`/`net_access.py`/`keeper.py` — credentials, middleware
  gates, PortKeeper access.
- `log_setup.py` — the `uvicorn.run` log config adding the
  `bluedirector` logger (modules log to `getLogger(__name__)`).

The voice/STT services are separate processes, not part of the
director's map: the voice server (`voice/server.py` endpoints +
`voice/server_runtime.py` `VoiceRuntime`/`build_runtime` +
`voice/server_actions.py` request policy) and the shared
STT service (`voice/stt_app.py` `create_stt_app` — split into
`whisper_engine.py`, `stt_batch.py`, `stt_settings.py`,
`streaming/`) are owned in `docs/project-features/voice-and-stt.md`.

Repo layer — four modules with deliberately separate scopes (merging
them would couple the host and docker paths, so the boundary is
documented instead):

- `bsec/gitserver.py` — the canonical git store's lifecycle (host
  side: up/grant/seed/mirror) and the host-side caller of the
  guarded wire verbs (`delete_merged_branch`, `remote_refs`, …).
- `repo_manager.py` — director-side repo administration for
  `docker_git: secagent`: every op is a `scripts/repo/blue-repo`
  subprocess against the mounted worker volumes.
- `git_workspace.py` — secretary-side scratch clones inside the
  director container, incl. the in-container twin of
  `delete_merged_branch` over the seeded ssh identity (`bsec` isn't
  staged there — `secretary/tools.py` picks the right one).
- `repo_refs.py` — read-only `git -C` probes ("did this head land?",
  divergence guard) shared by dispatch and plan queues.

HTTP clients — one convention per side, intentional:

- `sidecar_client.BlueClient` (httpx) — every call to the secagent
  sidecar; the director process may take httpx.
- `voice/agent.AgentClient` (urllib) + `voice/bus_client.py`
  (websocket-client) — the voice server stays stdlib-light at
  startup (it boots on button press, before heavy imports); only the
  bus socket is a third-party dep because there is no stdlib
  WebSocket client.
