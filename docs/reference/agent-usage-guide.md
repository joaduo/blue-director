# bluedirector agent — usage guide

> **Purpose/ownership** — canonical operator/client walkthrough of the
> secretary server's REST API, conversations, CLI and
> `agent_config.yaml` keys. Audience: operators and client authors.
> Does not own: the bus event contract (`docs/reference/event-bus.md`),
> capability summaries (`docs/project-features/bluedirector.md`).

Voice/text secretary that turns ideas into plans for a coding agent.
All endpoints default to `http://127.0.0.1:8766`. Authentication is
mandatory (PortKeeper Bearer or client `user:H1`); for ad-hoc local
calls use `BLUEDIRECTOR_NO_AUTH=1` or the Bearer token the server drops
at `<home>/.service-token`.

## Start

- The secretary runs on a coding agent: a secagent sidecar
  (`blue-agent serve`, default `:8771`, `agent.secretary.url`) hosts
  one Devin/Claude session per conversation — the launcher's
  `secagent` window starts it.
- `blue-agent serve --port 8767` — coding-agent sidecar (Devin/Claude
  sessions, journals under `<project>/.blue_agent/`). Run it from the
  `blue-agent` repo venv; bluedirector talks REST+SSE to it.
- `uv run python -m bluedirector serve` — agent server (`agent.port`).
- `uv run python -m bluedirector chat` — debug client (typed voice).
- `uv run python -m bluedirector voice serve` — mic + TTS pipeline (separate,
  forwards transcripts to the agent as `source: "voice"`).

## Talking to it

- Replies: 1–2 short sentences — tuned for speech.
- Flow: describe idea → it interviews you → `create_plan_draft` →
  it asks → confirm → `dispatch_plan` (never without your yes).
- Dispatch needs a **project**: name the directory or it asks via
  `list_projects`. Agent defaults to `devin` (`runner.agents` gates
  the allowlist — each CLI stays off until it is installed and, for
  claude/opencode, authenticated).
- Backend selection: `dispatch_plan(agent=...)` overrides per
  dispatch; `agent_backend` (`list`/`set`) reports readiness (spawn +
  auth per agent user, live-probed via the sidecar's `GET /backends`)
  and changes the runtime default — persistence is a config edit
  (`runner.default_agent`), never implicit. Failures surface as
  `agent_unavailable` (not in `agents`), `agent_not_ready`
  (shim/wrapper/spawn broken), or `agent_auth_missing` (no claude
  credentials for the agent user). Backends: `devin`, `claude`,
  `echo` (testing), `opencode` (OpenCode's native ACP — auth is out
  of band via `opencode auth login` as the agent user; its auth
  check degrades gracefully, provider-free models work without it).
- Model selection: `dispatch_plan(model=...)` / `plan_queue
  enqueue(model=...)` pick a model per dispatch (omitted = backend
  default); `agent_backend action=models` lists each backend's
  models; a bad value fails with `invalid_model` plus the valid list.
  `agent_model` switches a session's model (devin live, claude on its
  next turn). `agent_sessions` shows each session's model.
- Ask anytime: "what plans exist?" / "agent sessions?" / a web
  question (the agent's own search).
- Manage sessions by voice: "send this to the agent" →
  `agent_message`; "stop it" → `interrupt_agent`; "what is it
  doing?" → `agent_events` (journal digest); "mute/unmute its
  notifications" → `agent_notify` (per-session — the turn-end note
  is still recorded, only the automated secretary turn is skipped).
- Session finishes → it tells you in one sentence.
- Memory: the secretary keeps per-conversation sections (`projects`,
  `goals`, …) via `memory_write` / `memory_read`, persisted as `kind:"memory"` records in the JSONL.

## Conversations

- Persisted to `.storage/conversations/YYYY-MM-DD/NNN.jsonl` (gitignored).
- Restart auto-resumes the most recently *used* conversation.
- New: say "new conversation" → `/new` → `POST /conversations/new`.
- List: "what did we talk about?" → `/conversations [date]` →
  `GET /conversations?date=` (ISO day, `today`, `yesterday`, range
  `A..B`; default = latest active day).
- Resume: "go back to conversation 3" → `/resume <ref>` →
  `POST /conversations/resume`; continues *in place*.
- Refs: `YYYY-MM-DD#N`, `YYYY-MM-DD/N`, bare `N` (latest day),
  `latest`, or a title substring.
- Labels: every conversation gets a default title at creation
  (`"Friday Oct 30 - N2"`); an LLM title replaces it once the chat
  passes 3 user messages; explicit titles always win.
- Rename: "rename this conversation" → `/rename <ref> <title>` →
  `POST /conversations/rename` (writes meta in the JSONL + index).
- Archive: `POST /conversations/archive {ref, archived}` hides a
  conversation from listings (a `kind:"meta"` record — visual only,
  everything else keeps working); `GET /conversations` drops archived
  rows by default, `?archived=only` lists them, `?archived=all` mixes.
- `index.json` lists every stored conversation, most recently used
  first — old chats stay listed and resumable until deleted.

## CLI slash commands

- `/new` — close current, start fresh.
- `/conversations [date]` — list stored conversations.
- `/resume <ref>` — continue a stored conversation.
- `/rename <ref> <title>` — rename a conversation.
- `/history` — current conversation.
- `/tasks` — coding-agent sessions (alias of `/agents/sessions`).
- `/quit` — exit.

## HTTP API

- `POST /chat` `{text, source?}` → `{reply}`.
- `POST /chat/stream` — SSE deltas, terminal `{done, reply}`.
- `WS /events` — live events only; `hello_ack` snapshot first
  (see `docs/reference/event-bus.md`).
- `GET /conversations/{ref}/events?after=|before=&limit=&kinds=` —
  stored events of a conversation in a range (`ref=current`).
- `DELETE /conversation` — new conversation (alias).
- `POST /conversations/new` (`{title, agent, model}`),
  `POST /conversations/agent`, `GET /secretary/models?agent=`,
  `POST /conversations/resume`,
  `POST /conversations/rename` `{ref, title}`,
  `POST /conversations/archive` `{ref, archived}`.
- `POST /conversations/{ref}/fork` `{mode, anchor_event_id, before,
  after, title?, activate?}` — new conversation seeded from a slice of
  `ref` (quote range copy or agent-session fork);
  `GET /conversations/{ref}/fork/messages` lists the anchorable
  bubbles for the range picker.
- `GET /conversations`, `GET /conversations/{ref:path}`.
- `POST /dispatch` `{plan_path, project?, agent?}` — run a plan file
  on a project (`project` = directory name from `GET /projects`). The
  plan is copied into the checkout's `.plans/` (the agent's plan
  contract dir; `git branch-close` archives it into history and the
  gitignored `.plans-history/`).
- `GET /projects` — dispatchable project directory names.
- `GET /agents/sessions?project=` — all sidecar sessions (journal
  truth, live-enriched).
- `GET /agents/sessions/{ref}` — one session status (dispatch id or
  `blue_id`).
- `POST /agents/sessions/{ref}/messages` `{text}` — follow-up.
- `POST /agents/sessions/{ref}/interrupt` — stop current turn.
- `POST /agents/sessions/{ref}/merge` — the agent-finish "merge to
  main": the session's project and checkout resolve server-side
  (checkout claim first, then the session's working dir), then the
  checkout merge gate applies. On an ssh-backed `repo:` the merge
  runs on the gitserver itself (`blue-gitserver-merge` — the
  default ref fast-forwards onto the published `<agent>/<branch>`
  tip, no worktree touched), so busy/dirty checkout refusals don't
  apply and a still-running session may merge its last pushed head.
  Successful finishes only: 404 unknown session, 409
  `session_busy`/`not_successful` (`session_busy` only on local-path
  repos), 409 `checkout_superseded` when a later dispatch claimed
  the session's checkout (its plan-queue entry survives — merging
  would land the new owner's work under this ref), or an inherited
  checkout-gate refusal (`{"detail": {"code", "reason", …}}`) — verb
  refusals like `non_fast_forward`/`target_moved`/`merge_refused`
  map onto the same contract (409/409/400).
- `GET /agents/sessions/{ref}/merge-status?offer_id=` — the stored
  `merge_offer`'s live status: `{status, detail?}` with status
  `pending`/`merged`/`gone`/`error`/`expired` — derived on read
  (session + checkout claim, or the session's plan-queue entry when
  a later dispatch superseded the claim, + merge gate; `offer_id` is
  the offer event's id — its timestamp supplies the ~7-day expiry).
- `GET /agents/sessions/{ref}/events?since=N[&limit=&kinds=&before_seq=]`
  — journal tail (windowed).
- `GET /agents/sessions/{ref}/history?view=turns|messages&n=5
  [&before_seq=&kinds=&max_chars=]` — summarized session history:
  per-turn summaries or a kind-filtered message stream.
- `GET /tasks`, `GET /tasks/{id}` — legacy aliases over dispatches.
- `GET /tools` — introspected tool surface (name/doc/params).
- `POST /tools/{name}` `{...args}` — run a secretary tool by name;
  the call+result is journaled via `add_tool` (consumed by
  `<home>/scripts/secretary-tools`).
- `POST /config/reload` — re-read `config.yaml`+`agent_config.yaml`
  and hot-apply (same path the file watcher takes on save).
- `GET /health` — healthcheck.

## echo agent (testing)

The `echo-acp` package ships a deterministic ACP agent — `echo` —
that replies verbatim to each prompt (a leading `!sleep N` first
sleeps N seconds, so tests can hold a turn open). It runs as a stdio
subprocess of the `blue-agent` sidecar (`blue-agent serve`); bind the
secretary to it with `agent.secretary.agent: echo` — this is what the
Playwright e2e stack uses (`blueclient/e2e/agent.sh`).

## Config (`agent_config.yaml`)

Hot-reload: a `ConfigWatcher` polls `config.yaml`+`agent_config.yaml`
every `agent.config_poll_s` (default 1 s, `0` disables) and applies
changes on the fly — `POST /config/reload` triggers the same path
manually. Hot keys: `agent.secretary.agent`/`model` (defaults for
conversations opened from then on — bound ones keep theirs) and
`agent.runner.*` (except `url`/`kind`). YAML errors keep the last
good config and emit a `config_error` bus event (`config_reloaded`
on success). Restart-only: `agent.port`, `agent.sessions.*`,
`agent.plans_dir`, `agent.runner.url`/`kind`,
`agent.secretary.backend`/`url`.

- `agent.secretary.*` — the secretary's own backend:
  `backend` (`blue-agent`; `auto`/unset = `blue-agent`;
  `BLUEDIRECTOR_BACKEND` env wins),
  `url` (the dedicated blue-agent sidecar hosting the secretary agent
  sessions, default `http://127.0.0.1:8771`;
  `BLUEBUTTON_SECAGENT_URL` env wins), `agent` (`devin`|`claude`|
  `echo`|`opencode`) and
  `model` (unset = the agent's default) — the defaults of new
  conversations, `permission`, `poll_s`, `timeout_s`. The persona is
  the home's `AGENTS.md` + `.devin/rules/` (seeded from `home-skel/`,
  loaded by the agent CLI on every turn) — there is no prompt key.
- Per-conversation agent/model: every conversation owns one sidecar
  session, created lazily on its first turn, on the agent + model
  picked at creation — `POST /conversations/new {title, agent,
  model}` (400 with `detail.code` `unknown_agent` | `invalid_model`
  (+ `valid`) | `unsupported_backend`), the `new_conversation` tool's
  `agent`/`model` params, or the web header picker. The choice is
  stored as a `{"kind": "meta", "agent", "model"}` record (again with
  the `blue_id` once the session exists), so resume/restart rebinds
  the same session; `GET /session` and the conversation list carry
  `agent`/`model` (`/session` also `default_agent`/`default_model`).
  `POST /conversations/agent {ref?, agent, model}` re-picks while the
  session doesn't exist yet (400 `session_bound` after).
  `GET /secretary/models?agent=` proxies the secagent's `GET /models`
  (+ `agents`, `default_agent`, `default_model`) for the picker.
  Conversations run in parallel, each on its own agent/model.
- `agent.plans_dir` — home-relative root for plan drafts (`plans`,
  in the secretary home — unrelated to a project checkout's `.plans/`);
  each conversation gets its own `<title-slug>-<id>/` subdir that
  follows renames. `list_plans` only sees the active conversation's
  dir.
- `agent.config_poll_s` — config watch interval (default 1 s;
  `0` disables).
- `agent.sessions.*` — `dir`, `resume_latest`,
  `write_delay_s` (append batching), `index_delay_s` (index flush).
- `agent.runner.*` — `kind: blue`, `url` (sidecar, default
  `http://127.0.0.1:8767`), `agents` allowlist, `default_agent`,
  `permission.mode` (`bypass` = unattended), `max_sessions` (in-flight
  cap, default 4), `poll_s` (reaper interval), `projects_paths`
  (roots scanned one level deep; each subdir/symlinked dir is a
  project named by its entry name), `agent_users`,
  `agent_user_setup_scripts`, `devin_path` (pushed to the sidecar via
  `PUT /config`).
- Agent-user git: checkouts belong to the main user, so before an
  isolated agent starts, the sidecar registers each checkout it hands
  out as `safe.directory` in **that agent's** `~/.gitconfig`. This
  covers the main clone, `<project>-N` worktrees and repo-admin
  targets. It goes through the sudoers-pinned
  `/usr/local/libexec/blue-agent/git-safe-directory` helper, so git
  never fails with "dubious ownership". `BLUE_AGENT_GIT_SAFE_DIRECTORY`
  on the sidecar picks the mode: `paths` (default), `all` (single `*`
  entry) or `off`. If registration fails, the session gets a setup
  warning and the dispatch still goes ahead. `bsec user doctor <name>`
  checks `git status` as the agent in every checkout; `--fix`
  installs the helper and registers whatever is missing. Details:
  `docs/reference/devin-acp-second-user.md`.
- Full annotated example: `docs/agent_config.example.yaml` — `bsec init`
  seeds it to `~/.config/blue-director/agent_config.yaml`
  (`--env` seeds the `<env>.`-prefixed variant).

### blue-agent backend (secagent)

With `agent.secretary.backend: blue-agent`, the secretary runs as an
agent CLI session (Devin or Claude — `agent.secretary.agent`) on a
dedicated sidecar (the `secagent` launcher window). Unlike the shared
coding sidecar, this one boots `blue-agent serve --config` with a
one-user `agent_users` block generated from `agent.secretary.user`
— the session spawns as the dedicated secretary OS user
(`secretary` for dev, `secretary-beta` for beta) with cwd pinned to
the declared secretary-home project (`kind: secretary-home`), so it
never sees `/Users/myuser` or the other env's home. `permission.mode:
bypass` stays — OS-user containment, not config file rules, is the
boundary.

The `agent.secretary.user` block in `agent_config.yaml` declares the
OS user, the project path under it, the clone source repo, and the
home branch:

```yaml
agent:
  secretary:
    user:
      name: secretary            # beta env: secretary-beta
      path: "~/projects/dev"     # /Users/secretary/projects/dev
      repo: "/Users/myuser/src/secretary-home"
      branch: "dev"              # beta env: beta
```

Provisioning and day-to-day commands:

```bash
bsec user add secretary --is-secretary   # create OS user + clone home
bsec user setup secretary                # idempotent re-run of home setup
bsec user doctor secretary               # type-aware checks
bsec config --for secagent               # the JSON the launcher feeds
                                         # to `blue-agent serve --config`
```

`--is-secretary` is fail closed: adding a config-declared secretary
name without it is refused with a hint, `--is-secretary` on an
undeclared name errors, and an unresolvable `agent_config.yaml`
(`--config` flag > `BSEC_AGENT_CONFIG` env >
`~/.config/blue-director/[<env>.]agent_config.yaml` — `--env` or
`BLUEDIRECTOR_ENV` picks the `<env>.`-prefixed file, strictly) is a hard
error for every user command.

The session's `AGENTS.md` + `.devin/rules/` in the home set the
persona; tools come back over `GET /tools` + `POST /tools/{name}`
(the same `_tool_*` handlers), wrapped for the agent by
`<home>/scripts/secretary-tools` (which resolves the director
through the Port Keeper HTTP daemon — `SECRETARY_URL` env wins).
Each conversation records its sidecar `blue_id` in a `blue_id` meta
record and resume rebinds it.
