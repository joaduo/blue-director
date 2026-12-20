<!-- project: blue-director -->

# Message bookmarks with a global drawer in blueclient

**Status**: done.

## Goal

Let the user bookmark individual message bubbles (user's or the
agent's) inside conversations, and review them in a global bookmarks
drawer — useful for saving answers that contain data worth revisiting.

## UX

- Per-bubble bookmark action in blueclient (same affordance area as
  the fork/quote action from the sibling plan).
- A bookmarks drawer/sidebar listing bookmarks. Each entry shows:
  - the conversation title it came from,
  - a snippet of the bookmarked message,
  - enough context to recognize it at a glance.
- Clicking an entry jumps to that conversation scrolled to that exact
  message.
- Entries can be deleted individually.
- Search across bookmarks, similar to the existing conversation
  search; sortable (e.g. by date, conversation, or text).
- Scope toggle: a toggle button in the header (next to search/filters)
  switches the drawer between ALL bookmarks (global, the default) and
  only the bookmarks of the currently open conversation.

## Scope

1. **Data model (bluedirector / storage)**
   - Persist bookmarks: conversation ref + message id + optional user
     note, created timestamp.
   - Bookmarks survive conversation archival; define behavior if the
     source conversation or message is deleted (drop bookmark vs keep
     with dead link — recommend keeping metadata, marking the link
     dead).

2. **API**
   - CRUD endpoints for bookmarks (list with search/sort, create,
     delete) plus jump-target resolution (conversation + message
     anchor).

3. **blueclient UI**
   - Bookmark toggle on message bubbles (visual state: bookmarked or
     not).
   - Global bookmarks drawer with search + sort, matching the
     conversations drawer's search feel.
   - Header toggle (next to search/filters) switching the drawer
     between global and current-conversation scope.
   - Deep-link/jump: open conversation at the bookmarked message
     (needs message-anchor scrolling — check whether blueclient already
     supports jumping to a message, e.g. from search results).

4. **Docs** per AGENTS.md §8.

## Out of scope

- Bookmark folders/tags/collections (possible follow-up).
- Sharing or exporting bookmarks.
- Bookmarks inside plan files or other artifact types.

## Open questions

- Global vs per-conversation: DECIDED — global by default, with a
  header toggle to filter to the current conversation.
- Should bookmarking a message also capture surrounding context (the
  previous user question that prompted the answer) in the snippet?
- Any limit on bookmark count, or search indexing over full message
  text vs snippet only?

## Verification

- Unit tests for bookmark CRUD, search/sort, and dead-link handling
  when a conversation/message is removed.
- Manual smoke in blueclient: bookmark bubbles in two conversations,
  find them via search, jump to each message, delete one.
