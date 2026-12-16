# blue-agent

Orchestrator library for [Devin CLI](https://devin.ai) and
[Claude Code](https://claude.com/claude-code) coding sessions. Gives an
external program — an orchestrator agent, another server, a script — a
single normalized API to create sessions inside a project directory,
send prompts (with an optional plan file), watch live events, answer
permission requests, and inspect session state/history afterwards.

Built on two sibling packages:

- [`devin-acp`](../devin-acp) — `devin acp` over ACP/JSON-RPC, N sessions
  multiplexed on one subprocess.
- [`claude-acp`](../claude-acp) — Claude Code via the official
  `claude-agent-sdk`, one subprocess per session.

Both emit the same neutral event vocabulary; blue-agent journals it.

Requires Python ≥ 3.10. `devin` and `claude` CLIs must be installed and
authenticated on the host.

## Install

```toml
[project]
dependencies = ["blue-agent"]

[tool.uv.sources]
blue-agent = { path = "/path/to/blue-agent", editable = true }
devin-acp   = { path = "/path/to/devin-acp", editable = true }
claude-acp  = { path = "/path/to/claude-acp", editable = true }
```

For the HTTP server also install the extra:

```toml
[project.optional-dependencies]
server = ["blue-agent[server]"]
```

## Concepts

- **`blue_id`** — session address: `<agent>-<slug>-<rand6>`
  (e.g. `devin-fix-tests-a1b2c3`). Filesystem-safe, human-readable.
- **Journal** — `<project>/.blue_agent/<agent>/sessions/<blue_id>.jsonl`.
  Line 1 is a JSON header (metadata + the keys the backends need:
  `cwd`, `cli_session_id`, `permission_mode`, `model`); the rest are
  `{seq, ts, kind, data}` event frames — the persisted slice of the
  *-acp vocabulary. Devin and Claude journals coexist under the same
  `.blue_agent/`.
- **Session index** — `~/.blue_agent/index.json` maps `blue_id` →
  `{cwd, agent, journal path}` so sessions resolve by id alone across
  projects. Override the state dir with `BLUE_AGENT_STATE_DIR`. The
  index is a rebuildable locator, not truth: a session whose entry is
  missing (index wiped, journal kept) still resolves — lookups scan
  `*/sessions/<blue_id>.jsonl` under the declared projects + worktrees
  and re-register the entry, and `list_sessions` heals every journal
  it reports.
- **Native ids** — each journal header's `cli_session_id` holds the
  CLI-native id (devin slug / claude UUID) used for resume.

## Library usage

```python
import asyncio
from blue_agent import BlueBroker

async def main():
    broker = BlueBroker()

    blue_id = await broker.create_session(
        cwd="/path/to/project",
        agent="devin",                       # or "claude"
        prompt="Fix the failing tests",
        plan_path="docs/plans/fix-tests.md", # optional
        name="fix-tests",                    # optional → blue_id slug
        permission={"mode": "bypass"},       # optional, per-session
    )

    st = await broker.status(blue_id)
    print(st["state"])                        # idle|running|waiting_permission|...

    await broker.send(blue_id, "also update the README")

    q = await broker.subscribe(blue_id)       # live {"seq","kind","data"}
    while True:
        frame = await q.get()
        if frame["kind"] == "permission_request":
            await broker.respond_permission(
                blue_id, frame["data"]["request_id"], "allow"
            )
        if frame["kind"] == "turn_result":
            break

    history = await broker.events(blue_id, since_seq=0)
    await broker.shutdown()

asyncio.run(main())
```

### API surface

| call | what it does |
|---|---|
| `create_session(cwd, agent, prompt, plan_path?, name?, permission?, model?, allowed_tools?, inline_plan?)` | writes journal header, attaches backend, sends first prompt (plan preamble prepended when `plan_path` given) → `blue_id` |
| `status(blue_id)` | `{state, pending_permission, native_id, usage, last_activity, ...}` — live when attached, journal-derived otherwise; never spawns a process |
| `send(blue_id, text)` | next turn; re-attaches via `session/load`/`resume=` if needed |
| `events(blue_id, since_seq=0)` | journal tail — full history, offline-safe |
| `subscribe(blue_id)` | live frame queue (attaches the session) |
| `interrupt(blue_id)` | cancel current turn |
| `respond_permission(blue_id, rid, decision, option_id?, message?)` | answer a `permission_request` |
| `steps(blue_id)` | history steps the session can be forked at — each carries `fork_target_node_id` (node id for devin, message uuid for claude) |
| `fork(blue_id, target_node_id)` | fork the CLI conversation at a step → NEW session `{blue_id, forked_session_id, forked_from}`; `None` forks the full transcript (claude); refuses a busy turn (`session_busy`) |
| `close(blue_id)` | detach — journal + index remain, re-attachable by id |
| `delete_session(blue_id)` | real delete — journal + index entry + CLI-side state (devin `session/delete` on the session's ACP conn — a down proc is started internally for the teardown; claude transcripts unlinked). Refuses while a turn is in flight or the `devin acp` proc cannot be started |
| `list_sessions(cwd)` | all journals under a project's `.blue_agent/`; re-registers any missing index entries it finds |
| `shutdown()` | close everything |

`state` values: `idle` (last turn finished, ready), `running`,
`waiting_permission`, `done`-equivalent is `idle` after `turn_result`,
`interrupted`, `error`, `unknown` (no events yet).

### Restart semantics

Journals are the source of truth. If blue-agent dies mid-turn, the next
attach appends `{"kind":"interrupted","data":{"reason":"backend_restart"}}`
once, then the backend resumes the native session on the next `send`.
Run **one broker per machine per project** — two live brokers on the
same session will fight over the CLI session.

### Permissions

`permission={"mode": ...}` is per-session. Defaults are unattended-safe:
`bypass` (devin) / `bypassPermissions` (claude). Valid modes:

- devin: `accept-edits`, `smart`, `ask`, `plan`, `bypass`
- claude: `default`, `acceptEdits`, `plan`, `bypassPermissions`,
  `dontAsk`, `auto` (aliases `bypass`, `accept-edits`, `normal` accepted)

Under bypass modes the CLIs never emit permission requests — that is by
design. Use a prompting mode + `respond_permission` when the
orchestrator must gate tool calls.

## HTTP server

```bash
blue-agent serve --port 8765        # or: uvicorn blue_agent.api:create_app
```

| Method | Path | Body → Response |
|---|---|---|
| POST | `/sessions` | `{cwd, agent, prompt, plan_path?, name?, permission?, model?, allowed_tools?, inline_plan?}` → `{blue_id}` |
| GET | `/sessions?cwd=<abs>` | → `{sessions: [...]}` |
| GET | `/sessions/{blue_id}` | → status dict |
| POST | `/sessions/{blue_id}/messages` | `{text}` → `{accepted}` |
| GET | `/sessions/{blue_id}/events?since=N` | → `{events: [...]}` |
| GET | `/sessions/{blue_id}/stream` | SSE of live `{seq,kind,data}` |
| POST | `/sessions/{blue_id}/interrupt` | → `{ok, interrupted}` |
| POST | `/sessions/{blue_id}/permissions/{rid}` | `{decision, option_id?, message?}` → `{ok}` |
| GET | `/sessions/{blue_id}/steps` | → `{steps: [...]}` — history steps with `fork_target_node_id` anchors (node ids for devin, message uuids for claude) |
| POST | `/sessions/{blue_id}/fork` | `{target_node_id}` → `{blue_id, forked_session_id, forked_from}` — a NEW session bound to the forked CLI session; `null` forks the full transcript (claude); `409 session_busy` while a turn is in flight |
| DELETE | `/sessions/{blue_id}` | detach → `{ok}` |
| DELETE | `/sessions/{blue_id}?purge=true` | real delete → `{ok, purged, cli_session_id, remote}`; `409 {code, message}` on refusal — `session_busy` (turn in flight) or `purge_unavailable` (devin ACP proc cannot be started / `session/delete` failed; journal + index stay for a retry) |
| GET | `/sessions/{blue_id}/raw` | raw `.jsonl` journal |
| PUT | `/config` | `{agent_users, agent_user_setup_scripts, devin_path?, claude_path?}` → `{changed, sessions_affected}` |
| GET | `/config` | current config snapshot |
| GET | `/backends` | → `{supported, agent_users_mode, backends}` — per-backend spawn/auth readiness (per agent user under `agent_users`, local env otherwise) |

No auth — bind localhost/trusted networks only.

## CLI

```bash
blue-agent serve --port 8765
blue-agent list --cwd /path/to/project
blue-agent status --blue-id devin-fix-tests-a1b2c3
blue-agent events --blue-id devin-fix-tests-a1b2c3 [--since N] [--raw]
```

`list`/`status`/`events` work offline against the journals + index.

## Events

The journal stores the persisted slice of the shared *-acp vocabulary
(see `devin-acp/README.md` for the full table): `user_message`,
`message`, `thought`, `tool_call`, `tool_result`,
`permission_request`, `permission_resolved`, `turn_result`,
`interrupted`, `error`. `turn_result` additionally carries
`usage_norm` — a canonical `{input_tokens, output_tokens,
cache_read_tokens, cache_write_tokens, total_tokens, cost_usd}` — and
`raw` with the agent-native payload.
