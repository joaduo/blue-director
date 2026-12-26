<!-- project: blue-director -->

# File mentions: searchable dropdown (type-to-filter)

## Problem
The mentions UI acts as choose-only: the user cannot type a search
inside the dropdown. Two concrete causes found in `blueclient`:

1. **Focus loss after click.** In the composer `@` popup
   (`blueclient/src/components/chat/MentionPopup.vue`), candidate rows
   are `<button>`s. Clicking a project/dir/file moves DOM focus to the
   button; `Composer.vue`'s `onMentionAdvance` collapses the query and
   restores the caret via `setSelectionRange` but never calls
   `el.focus()`, so subsequent keystrokes go nowhere — the popup looks
   frozen until the user clicks back into the textarea. (Pick of a
   file does refocus via `onMentionPick`; advance does not.)
2. **Readonly scope fields.** Both scope inputs in `MentionPopup.vue`
   and fields 1–2 in `MentionsDrawer.vue` are `readonly` — they render
   as text fields but reject typing, so clicking them and typing does
   nothing. The only working filter is the implicit `@query` typed in
   the composer after `@`, which is undiscoverable.

## Goal
Every scope/filter field in the mentions UI is a real editable
combobox: typing filters the candidate list live, Enter/click picks,
and focus always returns to a typing target so the dropdown never
"locks".

## Scope
- `blueclient/src/components/chat/MentionPopup.vue` — the `@` popup.
- `blueclient/src/components/chat/Composer.vue` — `@query` tracking,
  `onMentionAdvance`/`onMentionPick` focus handling.
- `blueclient/src/components/drawers/MentionsDrawer.vue` — fields 1–2
  get the same editable-filter treatment (field 3 already filters).
- `blueclient/src/stores/mentions.ts` — only if a small helper is
  needed; no API changes expected.
- No server changes: listing/search already exists.

## Proposed changes

### A. Editable scope fields (combobox pattern)
- Drop `readonly` from the project and path inputs in both surfaces.
- Typing in a field sets that stage active and drives the same filter
  the `@query`/drawer `filter` uses today (project names for field 1,
  dir/file candidates for field 2).
- Picking a candidate (click, Enter, or Tab) commits the scope and
  advances focus to the next field — mirroring today's stage flow.
- Keep the pins and the `path:N` / `path:N-M` range syntax working.

### B. Focus discipline
- After any pick/advance (mouse or keyboard), explicitly refocus the
  appropriate input: composer popup → back into the textarea (or the
  now-editable field, whichever owns the query); drawer → the next
  drawer field.
- `onMentionAdvance` in `Composer.vue` must call `el.focus()` after
  `setSelectionRange`, like `onMentionPick` already does.
- Clicking a candidate row must not strand focus on the `<button>` —
  use `@mousedown.prevent` on rows or refocus in `activate()`.

### C. Keep the `@`-in-composer flow working
- The composer's implicit `@query` stays as an alias for the active
  field's filter (typing right after `@` still works), but the popup's
  own inputs become the primary, visible search affordance.
- Preserve the existing escape rule: a space or caret move ends
  mention mode and leaves a literal `@`.

### D. Drawer parity
- Fields 1–2 in `MentionsDrawer.vue` become editable filters over
  `projectRows`/`pathRows`; field 3 keeps its file-filter / line-range
  role. File-content range picking unchanged.

## Additional requirements (user, second pass)

### E. Compact mention labels — `@<project> <last segments>`
- Chip/label format confirmed by user: `@<project> <path>` with
  **spaces**, showing only the LAST link of each selection — not the
  full path. Examples:
  - `@blue-director chat MentionPopup.vue` (parent dir basename +
    file basename)
  - `@blue-director MentionPopup.vue` (file at project root)
  - `@blue-director chat/` (directory mention — basename + `/`)
  - plans keep their sigil: `@#plans <plan basename>`
- Rule: file label = `@<project>` + parent-dir basename (when the
  path has a directory part) + file basename; dir label = `@<project>`
  + dir basename + `/`. The structured `project`+`path` stays exact —
  the label is cosmetic, so same-basename collisions are acceptable.
- Implementation: the client knows the scope selections at chip
  creation, so it can set the existing `label` field directly
  (`FileMention.label` already exists and wins over the default in
  both `mentionLabel`/`mention_label`). For mentions arriving without
  a label, change the server default `mention_label` in
  `bluedirector/mentions.py` to the same compressed form so echoes
  stay consistent.
- Touch points: `mentionLabel`/`mentionAtLabel` in
  `blueclient/src/types.ts`, chip creation in `MentionPopup.vue` +
  `MentionsDrawer.vue`, `mention_label` in
  `bluedirector/mentions.py`. The `@`-head lines of the expansion
  block carry the compressed label; each `---` section still shows
  the full resolved path, so the agent loses nothing.

### F. Directory mentions — double-click to pick
- A directory is mentionable as a first-class target: `kind:"file"`
  with path ending in `/` (e.g. `chat/`); no new `kind` needed.
- Picker UX (user's choice): **double-click a directory row** in
  field 2 (both the `@` popup and the drawer) chips the directory
  itself. Single click keeps today's behavior (scope into it /
  browse its contents). Optionally keep a pinned "mention `dir/`"
  row at the top of the file list as a discoverable affordance —
  cheap since the row list already exists.
- Chips for dirs render with a folder icon and the `…/` label.
- Server: `bluedirector/mentions.py::_mention_content` must handle
  dir paths — resolve through `project_files` and expand to a bounded
  recursive file listing (paths only, capped like the content caps)
  so the agent sees the tree, not file bodies. Plans pseudo-project:
  same treatment via `plans_dir` (subdirs of the plans store).
- `normalize_mention` should keep/normalize the trailing slash so
  `chat` vs `chat/` cannot collide with a file named `chat`.

## Edge cases
- Range syntax while typing in field 2 (`file.py:120-145`) must still
  parse — reuse the existing `RANGE_RE` logic.
- Plans pseudo-project (`kind: 'plan'`) flows through the same
  project/path fields — verify filtering covers plan candidates.
- Empty states ("no matching files/projects") must reflect the live
  filter text.
- Do not regress drawer↔composer scope sync (shared mentions store).

## Verification
- Manual: open `@` popup, click a project, immediately type a filename
  fragment — list filters without clicking back into the composer.
- Same for the drawer fields.
- `cd blueclient && npm run test:e2e:fast` (or the project's fast lane)
  if a spec covers mentions; otherwise add/extend a Playwright spec
  under `blueclient/e2e/specs/` for type-to-filter in the popup.
- Docs: check `docs/project-features/` for the mentions/chat doc and
  update if the interaction model is described there.

## Status
Completed — implemented and verified:

- Editable combobox fields in `MentionPopup.vue` + `MentionsDrawer.vue`
  (local `projectText`/`pathText` filters; picks commit the shared
  scope; Enter/Tab/click all commit; entry click selects-all,
  programmatic refocus keeps caret-at-end).
- Focus discipline: `onMentionAdvance` refocuses the textarea, the
  popup then focuses field 2 (`nextTick` ordering), Escape hands
  focus back (`onMentionClose`), rows/pins use `@mousedown.prevent`.
- Compact labels (`@<project> <parent> <basename>`, dirs keep `/`,
  `#plans` sigil) in `types.ts::mentionLabel` +
  `bluedirector/mentions.py::mention_label` — no `label` written at
  chip creation since the form is fully derivable.
- Directory mentions: `kind:"file"`/`plan` paths ending in `/`;
  double-click (via `e.detail >= 2` → the just-entered `dirPrefix`)
  or the pinned `mention dir/` row chips them; server expands them to
  a bounded path listing (`_dir_listing`), incl. `plans_dir` subdirs;
  `normalize_mention` collapses to one trailing slash.
- Verified: `vue-tsc -b`, vitest (63), `tests.test_file_mentions`
  (24), Playwright `mentions.spec.ts` (8, incl. 3 new specs), full
  `@fast` lane (163). Docs updated: `blueclient.md`, `event-bus.md`.
