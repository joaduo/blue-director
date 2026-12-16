# devin-acp

Asyncio client for the [Devin CLI](https://devin.ai)'s ACP (Agent Client
Protocol) interface. Spawns `devin acp` — JSON-RPC 2.0 over NDJSON
stdio — multiplexes any number of sessions over **one** subprocess, and
delivers normalized events you can subscribe to, persist, or translate.

Zero runtime dependencies (stdlib only). Python ≥ 3.10.

## Install

```toml
# pyproject.toml — local path (editable for development)
[project]
dependencies = ["devin-acp"]

[tool.uv.sources]
devin-acp = { path = "/path/to/devin-acp", editable = true }
```

Git alternative (once the repo is pushed):

```toml
[tool.uv.sources]
devin-acp = { git = "https://github.com/<you>/devin-acp.git", tag = "v0.1.0" }
```

Then `uv sync`. Update later with `uv lock --upgrade-package devin-acp`.

## Auth

The ACP server ignores `devin auth login` state — the host must call
`authenticate`. The key is resolved in this order:

1. `DEVIN_ACP_API_KEY` env var
2. `DEVIN_API_KEY` env var
3. `windsurf_api_key` inside `~/.local/share/devin/credentials.toml`
   (override the path with `DEVIN_CREDENTIALS`)

If none is found, `AcpConnection.ensure_started()` raises `AcpError`
with instructions.

## Minimal usage

```python
import asyncio
from devin_acp import (
    AcpConnection, DevinSession, MemoryStore, SessionConfig, devin_api_key,
)

async def main() -> None:
    conn = AcpConnection("devin", devin_api_key())
    store = MemoryStore()
    store.create_session("task-1", cwd="/path/to/project")

    session = DevinSession(
        "task-1",
        store,
        conn,
        SessionConfig(permission_timeout=300.0),
    )

    q = session.subscribe()
    await session.send("Refactor the auth module and run the tests")

    while True:
        frame = await q.get()          # {"seq", "kind", "data"}
        print(frame["kind"], frame["data"])
        if frame["kind"] == "turn_result":
            break
        if frame["kind"] == "permission_request":
            # agent is asking permission — answer it
            await session.respond_to_permission(
                frame["data"]["request_id"], "allow"
            )

    await session.close()
    await conn.shutdown()

asyncio.run(main())
```

One `AcpConnection` multiplexes many `DevinSession`s — create one per
task and they all share the single `devin acp` subprocess. If the
process dies, sessions re-attach via `session/load` on the next `send`.

## Monitoring cheatsheet

| You want to know…            | Watch for                                          |
|------------------------------|----------------------------------------------------|
| Task finished                | `turn_result` (`stop_reason`, `text`, `usage`)     |
| Turn cancelled               | `interrupted`                                      |
| Agent is asking for approval | `permission_request` → `respond_to_permission`     |
| Agent is running a tool      | `tool_call` then live `tool_call_update` statuses  |
| Possibly stuck               | `status == "running"` with no events for N minutes |
| Process died                 | `error` event / `on_down` callbacks                |

"Stuck" detection is intentionally left to the consumer: track the
timestamp of the last event while `session.status == "running"` and
alert when it exceeds your threshold. Raw `plan`, `usage_update`,
`available_commands_update`, `current_mode_update` and
`session_info_update` notifications are also forwarded live under their
own kind names for richer monitoring.

## Events

Subscribers receive `{"seq", "kind", "data"}` frames. `seq` is 0 for
live-only frames (`message_delta`, non-terminal `tool_call_update`,
`status`, raw update kinds); persisted events get a store-assigned seq.

Neutral kinds emitted by `DevinSession`:

| kind                  | data                                                        | persisted |
|-----------------------|-------------------------------------------------------------|-----------|
| `user_message`        | `{text}` — the prompt sent                                   | yes       |
| `message_delta`       | `{text}` — streamed assistant chunk                          | no        |
| `message`             | `{role: "assistant", text}` — flushed text block             | yes       |
| `thought`             | `{text}` — flushed reasoning block                           | yes       |
| `tool_call`           | `{tool_call_id, name, input, title}`                         | yes       |
| `tool_call_update`    | `{tool_call_id, status, title}` — non-terminal only          | no        |
| `tool_result`         | `{tool_call_id, content, is_error, status}` — terminal       | yes       |
| `permission_request`  | `{request_id, tool_name, input, description, options}`       | yes       |
| `permission_resolved` | `{request_id, decision, tool_name, option_id, option_name}`  | yes       |
| `turn_result`         | `{stop_reason, duration_ms, text, usage}`                    | yes       |
| `interrupted`         | `{}`                                                         | yes       |
| `error`               | `{message}`                                                  | yes       |
| `status`              | `{status: "idle"\|"running"\|"error"}`                        | no        |
| `<raw kind>`          | the raw ACP `sessionUpdate` payload (`plan`, `usage_update`, `available_commands_update`, `current_mode_update`, `session_info_update`, `config_option_update`, …) | no |

`tool_result.content` is the best display text available for a
terminal `tool_call_update` — for exec calls that is usually the real
command output now. What Devin puts on the wire:

- `read`/`grep`-style calls — a summary text block (`"42 lines"`),
  not the file body.
- `exec`-style calls — usually an agent-owned `terminal` block
  (`{type: "terminal", terminalId}`) plus `_meta.terminal_exit`
  (`{terminal_id, exit_code}`). ACP v2's display-only
  `terminal_update` / `terminal_output_chunk` session updates carry
  the real output (base64); `DevinSession` accumulates it per
  `terminalId`, strips ANSI escapes, and serves the tail capped at
  ~3 KB with a truncation notice — the v1 `terminal/*` pull methods
  stay undeclared since they're *client-hosted* (they would run the
  agent's shell commands as the sidecar's OS user). When a
  `terminal_update` lands *after* the completed `tool_call_update`
  (ACP doesn't order them), a supplemental `tool_result` with the
  same `tool_call_id` is emitted — consumers correlate by id and the
  last frame wins. Fallbacks: `_meta["cognition.ai/terminalPreview"]`
  when present, else an honest `Exited with code N` note (from
  `terminal_exit` meta or the terminal's `exitStatus`).
- `edit`/`write` — a `diff` block (`{path, oldText, newText}`),
  flattened into a `-`/`+` text rendering.
- Failures (`is_error`) get the same extraction, so error messages
  land in `content` too.

ACP's `rawOutput` (the canonical unstructured-output field) is
honored first whenever an agent sends it.

### Translating events

Pass `SessionConfig(event_adapter=...)` to rewrite or drop events
before they reach subscribers and the store — e.g. to render them in a
different vocabulary:

```python
def my_adapter(kind: str, data: dict):
    if kind == "message_delta":
        return "assistant_delta", data          # rename
    if kind == "thought":
        return None                             # drop reasoning
    return kind, data                           # passthrough
```

## Session store

`DevinSession` needs a `SessionStore` — four methods persisting session
metadata (`get_session` → dict with `cwd` / `cli_session_id` /
`permission_mode` / `model` keys, `set_cli_session_id`, `set_title`)
and the event log (`add_event`). `MemoryStore` ships in the box;
anything structurally matching the protocol works (e.g. a SQLite store
in the host app).

```python
store = MemoryStore()
store.create_session("task-1", cwd="/proj", permission_mode="accept-edits")
```

`permission_mode` accepts the ACP mode ids in `DEVIN_MODES`
(`accept-edits`, `smart`, `ask`, `plan`, `bypass`); `model` is applied
via `session/set_config_option` on session creation.

## API surface

- `AcpConnection(bin_path, api_key)` — the shared subprocess.
  `ensure_started()`, `shutdown()`, `request(method, params)`,
  `notify(method, params)`, `register_session` / `unregister_session`,
  `on_down` / `off_down`, `ensure_model_options(cwd)`,
  `loaded_sessions`, `model_options`, `protocol_version` (the version
  the agent picked in `initialize` — we offer `ACP_PROTOCOL_VERSION`,
  a v1-only agent answers 1, an outright refusal retries at
  `ACP_MIN_PROTOCOL_VERSION`).
- `DevinSession(sid, store, conn, config)` — `subscribe()`,
  `unsubscribe(q)`, `send(text)`, `interrupt()`, `close()`,
  `respond_to_permission(rid, decision, message=None, option_id=None)`,
  `list_steps()`, `fork_from_step(target)`,
  `.status`, `.subscribers`.
  `list_steps` / `fork_from_step` wrap the
  `_cognition.ai/revert/listSteps` / `forkFromStep` extension —
  negotiated by advertising `cognition.ai/revert` in
  `clientCapabilities._meta` at `initialize` (the agent's echo lands
  on `conn.revert_supported`). Steps normalize to snake_case;
  `fork_from_step` takes a `fork_target_node_id` (or a step dict) and
  returns the forked CLI session id — the bound session is unchanged,
  the fork attaches separately via `session/load`.
- `SessionConfig(default_cwd="", permission_timeout=120.0,
  event_adapter=None)`.
- `MemoryStore`, `SessionStore` (Protocol), `EventAdapter`.
- `devin_api_key()`, `devin_credentials_path()`, `AcpError`,
  `ACP_PROTOCOL_VERSION`, `ACP_MIN_PROTOCOL_VERSION`, `DEVIN_MODES`,
  handler type aliases.

## Development

```sh
uv sync
uv run pytest
```
