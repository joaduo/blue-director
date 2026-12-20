<!-- project: blue-director -->

# Quote-fork and conversation fork UX in blueclient

## Goal

Add user-facing fork/quote affordances in blueclient that create a NEW
conversation seeded with a user-chosen slice of an existing one. Two
modes share the same UX:

1. **Full fork** — anchored at a user-chosen message (including older
   ones, to diverge from an earlier point). Uses the agent-session fork
   plumbing (Devin ACP revert/fork, Claude ACP `fork_session` /
   `up_to_message_id`): everything up to the anchor is preserved and
   the agent continues from there in a new session.
2. **Quote fork ("cita")** — pick any message bubble (user's or the
   agent's), choose how many messages backward and forward to include
   (sliders, default 0, up to ~50), and start a new conversation whose
   context is: the quoted message range + provenance (source
   conversation title and its plans) + a fresh agent session.

Both modes produce a new conversation; the original is untouched.
A new agent session is always created for quote forks — two
conversations cannot share one agent session without mixing context.
Full fork preserves the agent's real session state up to the anchor;
quote fork is only an extract of visible messages.

## Background

- Agent-side fork support exists/planned for both `devin-acp` and
  `claude-acp`, surfaced through `blue-agent`'s sidecar HTTP API and
  `bluedirector/agent_chat.py` (bind/clone, `chat_blue_id`). See
  `plans/fork-de-conversaciones-93f2fc/`.
- The secretary-conversation-level fork UX was explicitly deferred in
  both agent-side plans ("plan B"). This plan is that UX.
- Quote fork does NOT need agent-session forking: it is a copy of
  conversation records plus provenance metadata, then a fresh agent
  session seeded with that context. Cheaper and backend-agnostic.
- Only user/agent messages count for the range — tool calls, commands
  and other non-message entries are excluded.

## Scope

1. **Conversation copy/quote API (bluedirector)**
   - Operation to create a new conversation seeded from a slice of an
     existing one: anchor message + backward/forward counts (or
     explicit message-id range), filtered to user/agent messages only,
     clamped to bounds, with N/message-count limits.
   - Attach provenance to the seed context: source conversation title
     and the plans associated with it, so the new conversation's agent
     knows where it came from.
   - Fresh agent session binding for the new conversation; persist the
     mapping the same way `chat_blue_id` does.
   - Full-fork path: delegate to the agent-session fork anchored at the
     chosen message (map message -> backend step/UUID per agent), then
     copy records; define behavior for conversations without an agent
     binding (fall back to quote-style copy or disable).
   - Cross-conversation read access: give the agent read-only tools to
     consult OTHER conversations' history (e.g. via secretary-tools
     conversation/history listing), so a forked or quoted conversation
     can look things up when in doubt. DECIDED: the agent may read ANY
     conversation, not just the provenance-linked source. Revisit and
     restrict later if it proves noisy.

2. **blueclient UI**
   - Per-bubble action on user and agent messages: "fork / quote here".
   - Range picker: two sliders (messages before / after the anchor),
     default 0/0, cap ~50; live preview of which messages are included.
   - The same per-bubble action offers both modes: quote (extract with
     sliders) and full fork anchored at that bubble (agent session
     forks, preserving everything up to it).
   - Result opens the new conversation; original stays as-is.
   - Show provenance in the new conversation (e.g. a header or system
     note: "forked from <title>, plans: ...").

3. **Docs** per AGENTS.md §8 (user-facing behavior + API surface).

## Out of scope

- Rewinding file changes / undo snapshots (agent fork does not restore
  file state — document the semantic difference).
- Merging forked conversations back.
- Editing the quoted slice before creating the conversation (possible
  follow-up).

## Open questions

- For quote forks, how is the seed context injected into the fresh
  agent session — replayed as synthetic messages, or a single context
  block prepended to the first real message?
- Should the quote range allow crossing non-message entries silently
  (count only messages) — assumed yes per user description.
- Cross-conversation read: decided — any conversation is readable;
  restriction is a possible later follow-up if it gets noisy. Still
  open: raw history tools vs a summarized "source context" fetch.
- For full fork anchored at an older message: confirm the backend
  granularity mapping (Devin step vs Claude message UUID) covers
  arbitrary message anchors, or whether some anchors need snapping to
  the nearest forkable point.

## Verification

- Unit tests for slice extraction: anchor resolution, back/forward
  clamping, message-only filtering, empty/small-history edge cases,
  provenance attachment, and fork-anchor mapping to backend steps.
- Manual smoke in blueclient: quote a mid-conversation bubble with
  sliders on a devin-backed chat and a claude-backed chat; full fork
  anchored at an older message; confirm the new conversation shows
  provenance, resumes with the expected context, and the agent can
  read the source conversation's history when needed.

## Status: done

- Backend: `bluedirector/secretary/fork.py` `ForkMixin` —
  `fork_messages` (journal-event-anchored message list),
  `fork_conversation` (`quote` range copy / `full` session fork with
  quote fallback, `meta.forked_from` provenance + stored `notice`),
  `_tool_conversation_history` (cross-conversation read-only paging).
- REST: `GET /conversations/{ref}/fork/messages` +
  `POST /conversations/{ref}/fork` in `routes/conversations.py`.
- UI: hover `GitFork` action on user/agent bubbles in
  `AgentFrameList.vue` opens `ForkPicker.vue` (0–50 before/after
  sliders, live range preview, both mode buttons); wired in `App.vue`,
  API calls in `services/api/conversations.ts`.
- Primer (`core.py` `_agent_chat_primer`) names the forked source.
- Tests: 18 cases in `tests/test_conversation_fork.py` — all passing;
  full suite otherwise unchanged (10 pre-existing env failures in
  `test_install_docker.py`: git dubious-ownership + amd64 emulation).
- Docs: `docs/project-features/{blueclient,bluedirector}.md`,
  `docs/reference/agent-usage-guide.md`.
