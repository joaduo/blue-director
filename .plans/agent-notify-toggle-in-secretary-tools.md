<!-- project: blue-director -->

# Agent notify toggle in secretary tools

Status: completed

## Goal

Expose the existing per-session secretary-notification flag through the
secretary REST tool surface so the secretary can mute or unmute one agent
session on request (`agent_notify`).

## Current state

- `AgentDispatch.notify_secretary` lives in
  `bluedirector/dispatch_registry.py`; `BlueRunner.set_notify` in
  `bluedirector/dispatcher.py` flips it and emits `agent_notify_changed`.
- Clients already have the toggle: `POST /agents/sessions/{ref}/notify`
  in `bluedirector/routes/agents.py`, the Blue Client bell
  (`blueclient/src/services/api/agents.ts`,
  `blueclient/src/stores/agentChats.ts`, e2e
  `blueclient/e2e/specs/agent-notify.spec.ts`).
- `agent_sessions` already reports each session's `notify` field via
  `AgentDispatch.to_dict()`.
- Missing piece: `bluedirector/secretary/tools.py` has no `_tool_*`
  handler for notify, so `secretary-tools` / `/tools/*` cannot change it.

## Scope

- Add `_tool_agent_notify(session_id, notify)` to `ToolsMixin` in
  `bluedirector/secretary/tools.py`, next to the other agent-session
  tools. It should resolve the session through the runner, apply
  `_truthy(notify)`, and return a compact result such as
  `{"ok": True, "blue_id": ..., "notify": ...}`; unknown refs and runner
  errors return `{"error": ...}` like neighboring tools.
- Keep the existing semantics: muting still records the turn-end note
  and `notice`, but skips the automated secretary turn; it is per
  session, in-memory, and reverts to notifying on restart/adoption.
- No bulk/project-wide toggle in this plan — the user confirmed one
  session at a time is enough.

## Tests

- Add a focused test in `tests/test_sessions.py` near the other agent
  tool tests: start a dispatch, call `_tool_agent_notify` with
  `"false"`/`"true"`, assert the flag and returned payload, and assert an
  unknown session returns `error`.
- Existing coverage already proves the underlying behavior:
  `tests/test_dispatcher.py::test_set_notify_flag` and
  `tests/test_sessions.py::test_notify_dispatch_silent_when_muted`.

## Documentation impact

- Update the secretary tool surface list in
  `docs/project-features/bluedirector.md` to include `agent_notify`.
- Update the voice-management examples in
  `docs/reference/agent-usage-guide.md` so "mute/unmute secretary
  notifications for a session" maps to `agent_notify`.
- No config or protocol changes; `docs/reference/event-bus.md` already
  documents `agent_notify_changed`.

## Verification

- `.venv/bin/python -m unittest tests.test_sessions` (or the repo's
  standard unittest lane) passes.
- `scripts/secretary-tools list` shows `agent_notify` with
  `session_id` + `notify` params after the server reloads/restarts.
- Manual smoke: `agent_sessions` shows `notify: false` for a muted
  session, `agent_notify` flips it back, and a finished muted dispatch
  records the note without running the automated secretary turn.

