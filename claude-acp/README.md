# claude-acp

Asyncio client for [Claude Code](https://claude.com/claude-code) via the
official [`claude-agent-sdk`](https://github.com/anthropics/claude-agent-sdk-python)
Python package. Each `ClaudeSession` owns one SDK client subprocess,
delivers normalized events you can subscribe to, persist, or translate —
the same neutral vocabulary `devin-acp` emits, so `blue-agent` (or any
consumer) can treat both agents uniformly.

Requires Python ≥ 3.10. The SDK bundles the Claude Code CLI — no
separate install needed — but the CLI still needs auth (`claude` login
or `ANTHROPIC_API_KEY`).

## Install

```toml
# pyproject.toml — local path (editable for development)
[project]
dependencies = ["claude-acp"]

[tool.uv.sources]
claude-acp = { path = "/path/to/claude-acp", editable = true }
```

Then `uv sync`. Update later with `uv lock --upgrade-package claude-acp`.

## Minimal usage

```python
import asyncio
from claude_acp import ClaudeSession, MemoryStore, SessionConfig

async def main() -> None:
    store = MemoryStore()
    store.create_session(
        "task-1",
        cwd="/path/to/project",
        permission_mode="bypassPermissions",
    )

    session = ClaudeSession("task-1", store, SessionConfig(permission_timeout=300.0))

    q = session.subscribe()
    await session.send("Refactor the auth module and run the tests")

    while True:
        frame = await q.get()          # {"seq", "kind", "data"}
        print(frame["kind"], frame["data"])
        if frame["kind"] == "turn_result":
            break
        if frame["kind"] == "permission_request":
            await session.respond_to_permission(
                frame["data"]["request_id"], "allow"
            )

    await session.close()

asyncio.run(main())
```

Sessions persist natively under `~/.claude/projects/<cwd-slug>/
<session-id>.jsonl`. The native id is captured from the SDK's init
message into `store.set_cli_session_id`; the next `send` on a fresh
`ClaudeSession` (or after `close()`) resumes it via
`ClaudeAgentOptions(resume=...)`. If the transcript is gone, the session
silently starts fresh — same downgrade semantics as `devin-acp`'s
`session/load` → `session/new` fallback.

`list_steps()` / `fork_from_step(target)` mirror the devin-acp fork
surface on top of `claude_agent_sdk.get_session_messages` /
`fork_session`: steps are the transcript's user/assistant messages
and `fork_target_node_id` carries the message uuid (`up_to_message_id`
in the SDK — a fork slices the transcript up to that message,
inclusive; `None` forks the full transcript). `fork_from_step` returns
the forked session id; the bound session is unchanged — the fork
attaches separately via `resume=`. Both are disk-only and safe while
the session is connected-but-idle (a running turn is refused). A fork
rewinds the conversation, not the checkout — no undo/file-history
snapshots carry over.

## Process model

One `ClaudeSDKClient` (= one `claude` subprocess) **per session** — the
SDK has no multiplexing equivalent to `devin acp`. Create/destroy
sessions freely; only running turns hold a process.

`ClaudeSession` accepts a `client_factory` that receives the populated
`ClaudeAgentOptions` and returns a client — blue-agent uses this hook
to repoint `cli_path` at a root-owned `claude-sdk-runas` shim so the
CLI (including the SDK's `-v` version probe) spawns as the isolated
agent user under `sudo -n -u` (env vars `BLUE_AGENT_RUN_AS` /
`BLUE_AGENT_CLAUDE_PATH`, stderr tailed into error messages). See
`docs/reference/devin-acp-second-user.md` for the full isolation chain.

## Monitoring cheatsheet

| You want to know…            | Watch for                                          |
|------------------------------|----------------------------------------------------|
| Task finished                | `turn_result` (`stop_reason`, `text`, `usage`, `raw`) |
| Turn cancelled               | `interrupted`                                      |
| Agent is asking for approval | `permission_request` → `respond_to_permission`     |
| Agent is running a tool      | `tool_call` then `tool_result`                     |
| Possibly stuck               | `status == "running"` with no events for N minutes |
| Process died                 | `error` event / exception from `send`'s ensure     |

## Events

Subscribers receive `{"seq", "kind", "data"}` frames — identical
vocabulary to `devin-acp`:

| kind                  | data                                                        | persisted |
|-----------------------|-------------------------------------------------------------|-----------|
| `user_message`        | `{text}` — the prompt sent                                   | yes       |
| `message_delta`       | `{text}` — streamed assistant chunk                          | no        |
| `message`             | `{role: "assistant", "text"}` — flushed text block           | yes       |
| `thought`             | `{text}` — flushed reasoning block                           | yes       |
| `tool_call`           | `{tool_call_id, name, input, title}`                         | yes       |
| `tool_call_update`    | unused by the SDK path (kept for vocabulary parity)          | no        |
| `tool_result`         | `{tool_call_id, content, is_error, status}`                  | yes       |
| `permission_request`  | `{request_id, tool_name, input, description, options}`       | yes       |
| `permission_resolved` | `{request_id, decision, tool_name, option_id, option_name}`  | yes       |
| `turn_result`         | `{stop_reason, duration_ms, text, usage, raw}`               | yes       |
| `interrupted`         | `{}`                                                         | yes       |
| `error`               | `{message}`                                                  | yes       |
| `status`              | `{status: "idle"\|"running"\|"error"}`                        | no        |
| `usage_update`        | `{usage}` — per-AssistantMessage SDK usage                    | no        |
| `system_<subtype>`    | non-init `SystemMessage` forwarded raw                       | no        |

`turn_result.usage` is normalized:
`{input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
cost_usd}`; `turn_result.raw` carries the SDK-native fields
(`subtype`, `is_error`, `num_turns`, `errors`, `terminal_reason`,
`session_id`, `total_cost_usd`, `sdk_usage`).

### Permission modes

`SessionConfig.permission_mode` / session-row `permission_mode` accept
the SDK modes — `default`, `acceptEdits`, `plan`, `bypassPermissions`,
`dontAsk`, `auto` — plus aliases `normal`→`default`, `bypass`→
`bypassPermissions`, `accept-edits`/`auto-accept`→`acceptEdits`.

Under `bypassPermissions` (and rules that pre-approve a tool) the SDK
never calls `can_use_tool`, so no `permission_request` events fire —
that is by design, not a bug. Use `default`/`acceptEdits` when you need
the approval flow.

`respond_to_permission(rid, decision, option_id=...)` accepts the same
decision vocabulary as devin-acp (`allow`, `auto`, `always`, `deny`).
`always` maps to `PermissionResultAllow` plus a session-scoped
`addRules` update — best-effort; the CLI owns the final say.

## SessionStore

Same protocol as `devin-acp` (structural typing — `MemoryStore`,
blue-agent's journal store, or your own all satisfy it):

```python
class SessionStore(Protocol):
    def get_session(self, sid: str) -> dict | None: ...
    def set_cli_session_id(self, sid: str, cli_session_id: str | None) -> None: ...
    def set_title(self, sid: str, title: str) -> None: ...
    def add_event(self, sid: str, kind: str, data: dict) -> int: ...
```

The session row is a plain dict; `ClaudeSession` reads `cwd`,
`cli_session_id`, `permission_mode`, `model` and `allowed_tools` from
it. `SessionConfig` fields override row values when the row lacks them.
