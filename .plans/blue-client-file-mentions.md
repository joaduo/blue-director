<!-- project: blue-director -->

# blue client file mentions

# Blue Client: mentions drawer + composer @-flow (files first, extensible)

## Goal
Let the user mention project files — including specific line ranges and possibly symbols/strings — inside Blue Client chat, with minimal typing and a compact UI. The drawer is named generically ("mentions") because it will later support more than files.

## Requirements (from user)
- Dedicated mentions drawer with three stacked fields:
  1. Project picker.
  2. Folder/file picker within the project.
  3. Refinement/search box — filters files under the selected scope; results below; clicking inserts a mention chip into the composer.
- If the second selection is a *file* and the drawer is open, the drawer shows that file's content and the third field allows selecting line ranges to mention a specific part of the file.
- The composer must also support line-range selection (and possibly symbol/string selection, e.g. a function name) as the third level.
- Composer `@` behavior:
  - With no scope selected: typing `@` opens an inline flow *above the composer* with two input fields — first project, then directory/file — each with a **pin** control to lock the selection.
  - If a scope was previously selected (e.g. via the drawer, even after closing it), `@` re-shows those two selections.
  - Pins lock a selection so it isn't lost/reset while completing the mention.
- Drawer and composer stay **synchronized**: selecting in one reflects in the other.
- Mentions are inserted as chips/tokens in the composer and sent as structured references.
- Literal `@` escape: `@` enters mention mode only while the cursor is adjacent to it; typing a space (or otherwise moving on) leaves a plain `@` character and exits mention mode — so emails/handles can still be typed.
- UI must be compact and not bureaucratic.
- Mention scopes are **per conversation**: different conversations have different mention scopes (project + directory/file + optional line range).
- Plans must also be mentionable. For now treat plans like files under a pseudo-project (working name: "plans", possibly with a `#`-style sigil to distinguish from real projects). Do NOT integrate with the existing plan drawers yet — that reuse comes later.

## UX flow (current proposal)
1. User opens mentions drawer (or types `@` in composer).
2. Picks project -> picks directory or file (pin optional to lock).
3. If file: optionally pick line range / symbol via third field or drawer file view.
4. Search field filters candidates; click result -> mention chip inserted.
5. Scope persists while composing so multiple mentions from the same directory cost one `@` + filename each.

## Open questions for refinement
- Pin semantics resolved: scope is per-conversation (pins lock selections within the conversation's mention scope).
- Plans as pseudo-project: confirm the sigil/label (e.g. `#plans`) and whether plan line-range mentions work the same as file ranges (plans are markdown, served from the secretary store, not a git checkout).
- When scope is a file + line range, what does the inserted chip look like (e.g. `file.py:120-145`)?
- Does `@`-completion inside the composer also offer the third level (line ranges/symbols), or only the drawer?
- Completion/browse source: live filesystem listing via a server endpoint vs prebuilt index (respect .gitignore, size limits, excluded dirs). File *content* display for line-range picking implies the server must serve file contents too.
- Voice input: how are mentions handled when dictating?
- "Mention file content" as a distinct mention type vs line-range-of-file — same mechanism or separate?

## Likely implementation areas
- blueclient: mentions drawer UI (3 fields + file view + line-range picker), composer `@` popup with project/dir inputs + pins, mention chips, scope indicator, drawer↔composer state sync.
- blue-director server: endpoints to list/search project files AND serve file contents/snippets for the range picker (client cannot read the checkout filesystem directly). Plans live in the secretary store, so plan listing/content likely goes through secretary-tools or a dedicated endpoint rather than the project-file path.
- Message payload schema: structured file references (project, relative path, optional line range / symbol) alongside text.

## Status
Done — implemented and verified.

Delivered:
- Server: `bluedirector/project_files.py` (project file list/read, local fs +
  sidecar exec for agent_users projects), `bluedirector/mentions.py` (mention
  model, labels, prompt expansion block), `GET /agent/projects/{name}/files`
  + `/file` endpoints, `mentions` plumbed through bus `prompt`/`/chat`/
  `/conversations`, queued-merge union, `turn_queued` echo, and journal
  `user_message` frame stamping (reload parity).
- Client: `FileMention` types + `mentionLabel`, `stores/mentions.ts`
  (per-conversation scope/chips), `MentionPopup` `@`-flow in the composer,
  `MentionsDrawer` (project → scope → filter/file view with line-range pick),
  chips on user bubbles and queued rows, `send()` carries mentions and
  restores chips on bus failure.
- Tests: `tests/test_file_mentions.py` + `tests/test_bus_assign.py` additions
  (21 tests), `agentItems` vitest, `e2e/specs/mentions.spec.ts` (5 tests).
- Docs: `docs/reference/event-bus.md`, `docs/project-features/blueclient.md`.

Verified: python suite (feature tests green; unrelated env failures in
docker/audio lanes), vitest 63/63, `vue-tsc -b` clean, `bash -n` clean,
e2e mentions spec 5/5.
