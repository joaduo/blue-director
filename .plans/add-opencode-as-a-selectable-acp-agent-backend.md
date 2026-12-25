<!-- project: blue-director -->

# Add OpenCode as a selectable ACP agent backend

**Status: completed**

## Context

Blue Director's agent sidecar (`blue-agent serve`) hosts coding agents behind one normalized API. Today the selectable backends are `devin` (via the `devin-acp` package wrapping `devin acp`), `claude` (via `claude-acp` over the Agent SDK), and `echo` (the deterministic test agent). OpenCode is a free/open-source coding agent that natively speaks ACP: `opencode acp` runs JSON-RPC 2.0 over NDJSON stdio — the same wire shape `devin acp` uses. It authenticates through its own provider credentials (OpenCode supports multiple providers/auth methods).

**Auth is deferred**: the user will authenticate the `opencode` binary manually with whichever provider/backend they choose before this plan's runtime paths are exercised. This plan covers the code integration and binary provisioning only — no API keys, no provider config, no secret plumbing. The separate xpg-admin dispatch installs the binary for the `xpg` agent user ahead of this work.

Goal: `opencode` becomes a fourth selectable backend everywhere `devin`/`claude` are offered — for BOTH roles: dispatched worker agents (`agents:` allowlist, `agent=` overrides, `agent_backend` tool) and secretary conversations (`agent.secretary.agent`, web header picker, `new_conversation` tool) — with the `opencode` binary provisioned on agent-user environments.

## Changes

### A. `opencode-acp` adapter package (new top-level package, sibling of `devin-acp/`)

- Model it on `devin-acp`: `opencode acp` is already a native ACP server, so the package is an asyncio client that spawns the binary and exposes the same normalized session surface the broker consumes (subscribe/send/interrupt/resume, modes, models).
- Check whether `devin_acp/acp.py` is a generic ACP transport that can be shared or vendored; if it is devin-specific, copy the minimal JSON-RPC/NDJSON machinery into `opencode_acp/`.
- Auth resolution order, mirroring `devin-acp` but provider-agnostic: env override → OpenCode's own auth store (`~/.local/share/opencode/auth.json`) → clear `AcpError` on `ensure_started()`. Do NOT hardcode OpenRouter or any specific provider — the user picks the provider at `opencode auth login` time.
- Session multiplexing: verify whether one `opencode acp` subprocess multiplexes `session/new` sessions like `devin acp` does; if not, fall back to one subprocess per session (the claude model).
- `pyproject.toml` + `uv.lock`, README, tests dir — match sibling packages' layout. Wire into the root `uv` workspace/lock the same way `devin-acp`/`claude-acp` are.

### B. `blue-agent` broker + API

- `blue-agent/blue_agent/broker.py`: add `"opencode"` to the `AGENTS` spawn registry, the permission-mode map (OpenCode's bypass equivalent — verify the ACP `session/set_mode` modes OpenCode advertises in `initialize`/`session/new`), and `_VALID_MODES`; add opencode model handling alongside the claude/devin model paths; extend the idle-reaper coverage if opencode procs are pooled.
- `blue-agent/blue_agent/api.py`: widen the `agent` Field pattern (`^(devin|claude|echo|opencode)$`, ~line 103) and add `opencode_path` to the config payload alongside `devin_path`/`claude_path` (~lines 157–158, 343–344).
- `blue-agent/blue_agent/cli.py`: agent choices list (~line 145) and config echo fields (~lines 63–70).
- Path resolution: `default_opencode_path()` helper like `default_devin_path`/`default_claude_path`. Verified install on the `xpg` user (2026-12-24): binary at `/Users/xpg/.opencode/bin/opencode` (v2.6.7), symlinked from `~/.local/bin/opencode`; non-login non-interactive shells may not see user PATH, so prefer the absolute `~/.opencode/bin/opencode` default and fall back to PATH lookup.

### C. `bluedirector` secretary + dispatch surface

- `bluedirector/secretary/core.py`: add `"opencode"` to `SECRETARY_AGENTS` (~line 68) and any era/backend maps keyed by agent name.
- Dispatch side: `agents:` allowlist and `agent=` overrides are already config-driven — confirm no hardcoded kind checks remain in `dispatcher.py`/`sidecar_client.py`; add `opencode_path` plumbing through whatever resolves `devin_path`/`claude_path` today.
- `blueclient`: find the agent picker (web header picker / conversation create) and add `opencode` to its backend list + any icon/label map.

### D. Provisioning: binary only — credentials deferred

- Binary install is handled OUTSIDE this plan by the xpg-admin dispatch (installs `opencode` for the `xpg` agent user). In-repo, only add what makes the binary discoverable: the `opencode_path` config plumbing (section B) and, if `bsec`/setup has a per-backend install hook for agent users, an opencode install step there — pinned to a released version ≥7 days old, landing at the resolved `opencode_path`.
- CREDENTIALS ARE OUT OF SCOPE: no `OPENROUTER_API_KEY` (or any provider key) plumbing, no secrets-allowlist entries, no seeded `opencode.json` provider block, no docker-release secret injection. The user will run `opencode auth login` (or equivalent) manually per environment once the provider is chosen; a follow-up plan can automate credential provisioning after that decision.
- `bsec user doctor` (or equivalent readiness check): report opencode binary presence like it does for the other backends; an auth-state check may be included only if it degrades gracefully when no provider is configured.
- Docker-release: binary install inside the release image's agent-user provisioning may be added IF it follows the existing per-backend pattern — but no key/secret plumbing (deferred with credentials).

### E. Tests

- `opencode-acp/tests/`: unit tests against a fake ACP server (reuse the fake-server pattern from `devin-acp/tests/` if present).
- `blue-agent/tests/`: broker tests for the new kind — spawn args, mode mapping, model passthrough, config payload round-trip.
- `bluedirector` tests: `SECRETARY_AGENTS` coverage, dispatch `agent=opencode` path.
- Run `.venv/bin/python -m unittest discover -s tests` plus the `blue-agent`/`opencode-acp` package suites per AGENTS.md §11.

## Docs impact

Yes — `docs/agent_config.example.yaml` (`agents:` list, `opencode_path`, `agent.secretary.agent` comment), `docs/project-features/agent-orchestration.md` (backend list), `docs/reference/agent-usage-guide.md` if it enumerates backends, and a provisioning note wherever devin/claude install is documented. `docs/project-features-desc.md` only if the backend list is stated there.

## Rollout notes

- opencode must be installed per agent-user environment (the `xpg` worker user via the xpg-admin dispatch, plus secretary OS users on other envs); existing environments need a manual install + manual `opencode auth login` before `agent=opencode` dispatches produce real turns — same class of rollout note as the home-skel rules change. Live end-to-end verification of an opencode turn is blocked until the user authenticates a provider; unit/integration tests must not depend on real credentials.
- OpenCode's ACP surface is younger than devin/claude's: `session/load` resume fidelity and streaming `session/update` notifications should be verified early — if resume is weak, document the limitation rather than silently degrading conversation continuity.

