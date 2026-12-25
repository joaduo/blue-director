# opencode-acp

Asyncio client for [OpenCode](https://opencode.ai)'s native ACP (Agent
Client Protocol) interface. Spawns `opencode acp` — JSON-RPC 2.0 over
NDJSON stdio — multiplexes any number of sessions over **one**
subprocess, and delivers the same normalized event surface
`devin-acp`/`claude-acp` expose to the blue-agent broker.

`opencode acp` is wire-compatible with `devin acp`, so the multiplexed
transport (`AcpConnection`) and the session layer (`DevinSession`) come
from `devin-acp`; this package is the thin specialization:

- **`OpencodeConnection`** — `AcpConnection` with OpenCode's auth
  model: no `authenticate` RPC (`initialize` alone suffices).
- **`OpencodeSession`** — `DevinSession` with OpenCode's mode table
  and no `_cognition.ai/revert/*` fork extension.

Python ≥ 3.10. Runtime dep: `devin-acp` (sibling package).

## Install

```toml
# pyproject.toml — local path (editable for development)
[project]
dependencies = ["opencode-acp"]

[tool.uv.sources]
opencode-acp = { path = "/path/to/opencode-acp", editable = true }
devin-acp = { path = "/path/to/devin-acp", editable = true }
```

## Auth

Out of band — the ACP server never takes a key over the wire:

1. `opencode auth login` / the TUI's `/connect` (interactive, per OS
   user) writes the provider credential store under
   `~/.local/share/opencode/` — `auth.json` pre-2.6, `opencode.db`
   `credential` rows on 2.6.x — the spawned proc reads it itself.
   This is the documented path for any provider OpenCode supports.
2. `OPENCODE_API_KEY` env — OpenCode's own (zen) key env; reaches
   spawned sessions through the `OPENCODE_*` session-env allowlist
   prefix.
3. Neither is a spawn gate: OpenCode ships provider-free models that
   run unauthenticated. `opencode_auth_state()` resolves what a spawn
   *would* see (env → auth store → missing/unknown) for readiness
   reporting; a provider-bound model errors at prompt time.

## Modes

`session/set_mode` accepts `build` (default — executes tools per
configured permissions; the bypass equivalent) and `plan` (read-only
planning). There is no separate bypass mode — `OPENCODE_MODES`.

## Usage

Same shape as `devin-acp`: an `OpencodeConnection` pools the
`opencode acp` proc (per OS user + conversation under the broker),
`OpencodeSession` multiplexes sessions over it, and `session/load`
re-attaches persisted CLI sessions after a restart. Step listing and
forking are refused (`list_steps`/`fork_from_step` unset — OpenCode's
own `sessionCapabilities.fork` uses a different anchor model).

```python
from opencode_acp import OpencodeConnection, OpencodeSession, MemoryStore

conn = OpencodeConnection("/path/to/opencode")
store = MemoryStore()
store.create_session("s1", cwd="/work")
sess = OpencodeSession("s1", store, conn)
await sess.send("hello")
```

## Tests

```
cd opencode-acp && uv sync && uv run pytest tests -v
```
