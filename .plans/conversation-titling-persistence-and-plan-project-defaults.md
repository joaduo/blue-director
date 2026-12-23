<!-- project: blue-director -->

# Drop the title-reminder feature; move titling and plan-project guidance into secretary rules

**Status: completed**

## Context

The director injects a one-shot `TITLE_REMINDER_NOTE` into the first eligible user turn's prompt (`bluedirector/secretary/core.py`), gated by `agent.sessions.title_reminder_user_msgs` (default 1) and `title_source == "auto"`. It fires exactly once per conversation (`self._title_reminded`); if the secretary ignores it, the conversation keeps its auto title forever — observed live. Rather than grow this into a persistent reminder feature, the guidance belongs in the secretary's own rules (the persona layer), where titling and plan-project behavior already live.

## Changes

### A. Remove the title-reminder feature

- `bluedirector/secretary/core.py`
  - Delete `TITLE_REMINDER_NOTE`, `_title_reminder()`, the `_title_reminded` set, the `title_reminder_min`/`title_min_user_msgs` parsing in `Secretary.__init__`, and the note injection in `_turn_prompt()` (keep the on-call prompt path).
  - `bluedirector/secretary/__init__.py`: drop the `TITLE_REMINDER_NOTE` export.
- Config: remove `title_reminder_user_msgs` (and legacy `title_min_user_msgs`) handling; decide whether unknown keys are tolerated — check `config.py` strictness before deleting docs keys. Update `docs/agent_config.example.yaml` (remove the key + comment) and any mention in `docs/config.example.yaml`.
- Docs: update the "Titling" paragraph in `docs/project-features/bluedirector.md` and `docs/reference/agent-usage-guide.md` (`agent.sessions.*` bullet) to say titling is the secretary's own behavior driven by its rules, not a director-injected note.

### B. Secretary rules — titling guidance

- `home-skel/AGENTS.md`: expand the existing titling paragraph to the agreed policy — retitle unprompted as soon as the topic is clear (usually within the first message or two) via `scripts/secretary-tools rename_conversation` with ref `$BLUE_CONVERSATION_ID`; don't announce it; if the topic stays ambiguous after a few messages, propose a title or ask the user. Word it imperatively — a passive "may retitle" was observed to be ignored by the agent.
- `home-skel/.devin/rules/secretary.md`: mirror the same guidance under Interview style (or a short Plans/Titling note) so it's unmissable.
- Note for rollout: `home-skel` seeds NEW secretary homes; existing homes carry their own copies of `AGENTS.md`/rules, so already-provisioned environments need the same edit applied by hand (or a documented sync step) — call this out in the plan's rollout notes, no code migration needed.

### C. Secretary rules — plan project guidance

- `home-skel/.devin/rules/secretary.md` (and `AGENTS.md` if it fits better there): add the rules already proven in the beta home — (1) when creating a plan draft via `create_plan_draft`, always pass `project` when the target project is evident (exact name from `list_projects`); skip only when nothing fits, and ask the user when in doubt; (2) file the conversation itself under its project via `organize_conversation` as soon as it's clear — conversations are essentially always about one project, so this is unprompted default behavior, skipped only for genuinely project-less chats.
- No code change to `_tool_create_plan_draft` in this pass — the rules layer is the chosen fix; revisit a code-level default later only if rules prove insufficient.

### D. Tests

- `tests/test_sessions.py`: remove the `test_title_reminder_*` tests (lines ~1531–1610) and the `TITLE_REMINDER_NOTE` import; keep/adjust `test_midturn_switch.py` if it references the note.
- Run `.venv/bin/python -m unittest discover -s tests` per AGENTS.md §11.

## Docs impact

Yes — `docs/agent_config.example.yaml` (key removal), `docs/project-features/bluedirector.md`, `docs/reference/agent-usage-guide.md`. No `project-features-desc.md` change.
