<!-- project: blue-director -->

# Floating (unpinned) bookmarks drawer in blueclient

## Goal

Let the bookmarks drawer float above the other drawers instead of only
docking as a column, with a pin toggle controlling the mode, and
auto-hide on jump when floating.

## Current state (verified)

- `BookmarksDrawer.vue` renders inside `DrawerShell.vue`, which on
  desktop (`sm+`) is an inline flex column that pushes the chat stage,
  stacking left-to-right with other drawers; below `sm` it overlays
  with a scrim. Width is already resizable via `resize-key` +
  `useResizableWidth` (persisted per key in settings).
- Scope toggle (all vs current conversation), search, sort and
  per-row actions already exist in the drawer header/actions slot.

## UX

- A pin IconButton in the drawer header (next to scope/sort/search):
  - **Unpinned = floating (DEFAULT)** — the drawer renders as a
    floating panel above the other drawers (higher z, own
    shadow/border, does not push the stage), remaining visible while
    other drawers open.
  - **Pinned** — docks inline exactly as today, pushing the stage
    like the other drawers.
- Floating mode is resizable too (reuse `resize-key="bookmarks"`;
  consider width+height or keep width-only — decide; width-only is
  consistent with other drawers).
- In floating mode, clicking a bookmark jumps to the message AND
  auto-hides the drawer. In pinned mode, clicking keeps the drawer
  open (current behavior).
- Manual close (X / Esc) always works in both modes.
- Persist the pin state (settings store) so it survives reloads;
  default UNPINNED (floating) — decided by user.

## Scope

1. **blueclient UI only** — no backend changes.
   - Add a `floating` mode to `DrawerShell` (or a variant shell) so the
     bookmarks drawer can render as an overlay column at a higher z
     while other drawers stay mounted beneath. Check how App.vue
     composes drawers to place the floating layer correctly (likely a
     portal/fixed container above the drawer row).
   - Pin toggle in `BookmarksDrawer` header actions; store the flag in
     the settings store (e.g. `bookmarksFloating` or per-drawer pin
     map if we want it reusable later — keep it bookmarks-specific for
     now unless trivially generic).
   - On `bookmarks.jump(b)` in floating mode, emit close after the
     jump resolves.
   - Mobile (`<sm`): drawers already overlay — decide whether pin
     applies there too or floating is desktop-only (probably floating
     == the existing overlay behavior on mobile; simplest is pin
     state only affects `sm+`).

2. **E2E/unit coverage** per repo conventions — a Playwright spec or
   component test for pin toggle + auto-hide on jump if the harness
   supports it; otherwise manual smoke.

## Out of scope

- Making other drawers floatable (the pin mechanism can be designed
  generically but only bookmarks gets the UI now).
- Drag-to-reposition the floating panel (fixed left column is fine for
  v1; possible follow-up).
- Height resizing.

## Open questions

- Pin default: DECIDED — floating (unpinned) is the default; pinning
  restores the docked column.
- Should the floating panel keep its left-edge dock position or float
  centered/inset? Assumed: same left edge, overlaying content.
- Does "auto-hide on jump" also apply when the bookmark is dead or the
  jump fails? Assumed: only hide on successful jump.

## Verification

- Manual smoke: pin/unpin, open another drawer while floating, click a
  bookmark (jumps + hides), X/Esc close, resize still works, state
  persists across reload.
- `cd blueclient && npm run test:e2e -- bookmarks` if a spec exists or
  is added.

## Status: done (2026-12-20)

- `settings.bookmarksPinned` (default false = floating) persisted in
  the settings store; `ui.bookmarksFloatOpen` is the floating panel's
  session-only open flag, independent of `ui.drawer`.
- `DrawerShell` gained a `floating` prop: desktop renders the aside as
  a z-40 overlay with no scrim; below `sm` the existing scrim overlay
  covers it (pin affects `sm+` only). Same `resize-key="bookmarks"`
  width applies in both modes.
- App.vue: the rail pick toggles `ui.drawer` (pinned) or
  `bookmarksFloatOpen` (unpinned); a `bookmarksPinned` watcher migrates
  an open drawer between the two homes; the floating drawer mounts
  outside the `v-else-if` chain so other drawers open beneath it; Esc
  closes the docked column first, then the float.
- `bookmarks.jump` auto-hides the float after a successful jump on
  desktop (dead/failed jumps keep it open); below `sm` it closes both
  slots as before.
- Coverage: `e2e/specs/bookmarks.spec.ts` — float-by-default, pin
  persistence across reload, coexistence + Esc unwind, jump auto-hide
  vs pinned-stays-open, mobile scrim/pin-hidden. `vue-tsc -b`,
  `vite build` and the `drawers` spec (23 tests) all green.
