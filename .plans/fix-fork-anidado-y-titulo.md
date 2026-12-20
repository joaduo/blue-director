<!-- project: blue-director -->

# Fix: nested fork/quote anchors + fork title suffix

## Symptoms (reported)

1. Forking or quoting a conversation that was itself created by a
   fork/quote fails — the picker shows "This bubble can't anchor a
   fork — its journal event isn't on record" (`anchorIdx < 0` in
   `ForkPicker.vue`).
2. A conversation created via **full fork** ends up titled
   `... (quote)` instead of `... (fork)`.

## Root causes (verified in `bluedirector/secretary/fork.py`)

### A. Journal-pairing breaks on quote-seeded conversations

`_journal_event_ids` pairs `msg` records to stored `journal` events by
interleaved file order: a `msg user` record is expected BEFORE its
`user_message` frame, and `msg agent` records AFTER their `message`
frames (see the docstring at fork.py:62-88).

`_quote_fork` violates that invariant: `_seed_fork` appends ALL seed
`msg` records first (fork.py:603-609), and only afterwards emits the
synthetic journal frames (fork.py:629-630). Result on a quote-seeded
conversation:

- user msgs still pair (pending_user FIFO meets the user_message
  frames in order),
- agent msgs NEVER pair — every `msg agent` is seen while
  `pending_agent` is still empty, because all `message` frames come
  later. Their `event_id` is null in `fork/messages`, the clicked
  bubble's id isn't found, `anchorIdx = -1`, picker error.

So: quote-of-quote and fork-of-quote fail on agent bubbles today.
Full-fork copies records verbatim so its pairing survives — but see B.

### B. Full-fork anchor mapping miscounts on quote-seeded conversations

`_fork_anchor_target` (fork.py:489-571) counts `msg` user/system and
agent records over the WHOLE record list, then expects the bound
session's journal (`user_message`/`message` frames) to cover them
(fork.py:542-547). A quote-seeded conversation binds a FRESH agent
session on first turn whose journal only contains post-seed turns —
the seeded messages were never prompts to it (they arrive via the
resume primer inside the first user message). Counts diverge →
`ForkError("no_anchor", "journal no longer covers this message")` →
`fork_conversation` silently degrades to a `[0, anchor]` quote
(fork.py:286-304).

This also explains symptom 2 in the nested case: the user asked for a
full fork, got a degraded quote, and the title says `(quote)`.

### C. Title suffix reflects effective mode, not requested mode

`_quote_fork` always titles `... (quote)` (fork.py:389) and
`_full_fork` `... (fork)` (fork.py:474) — including the silent
fallback path, where a requested `full` fork is titled `(quote)`.
The response does carry `fallback: "quote"` + `fallback_reason`, and
the picker toast mentions it, but the title alone misleads.

## Fix plan

1. **Restore the pairing invariant for seeded conversations**
   (fork.py). Two candidate approaches — pick one:
   - Interleave at seed time: in `_seed_fork`/`_quote_fork`, append
     each `msg` record and emit its journal frame alternately (open
     the ctx first, then per message: `session.append(msg)` +
     `_emit(journal)`). Mirrors real turn storage exactly.
   - Or add an order-based fallback in `_journal_event_ids`: after the
     sequential pass, pair leftover agent `msg` indices with leftover
     `message`-frame event ids by ordinal (and symmetrically for user
     if needed). Less invasive but relies on 1:1 ordering assumptions.
   Prefer the interleaved seed — it fixes the invariant for every
   consumer, not just this function. Existing already-seeded
   conversations stay broken under either fix unless a migration or
   the fallback pairing is added — decide whether to also ship the
   `_journal_event_ids` fallback for backward compatibility (probably
   yes; cheap).

2. **Fix `_fork_anchor_target` counting for seeded conversations**
   (fork.py). When the conversation has a `meta.forked_from` record
   from a quote (or the bound session post-dates the seed), exclude
   the seeded message prefix from `user_turns`/`agent_msgs` counts —
   the meta already records `messages`/`range`; alternatively mark
   seeded `msg` records (they already get `source: "fork"` when the
   original had none) and skip them. Also handle full-fork-of-quote
   where `forked_from.mode == "full"`: records were copied verbatim
   and the bound session IS a fork — verify step/journal coverage
   still lines up; add a test.

3. **Title suffix** (fork.py `_quote_fork`/`fork_conversation`).
   Title by REQUESTED mode: pass the requested mode into
   `_quote_fork` so a degraded full fork titles `... (fork)` (the
   response already reports `fallback`); or keep effective mode but
   make the fallback explicit in the title (e.g. `(fork→quote)`).
   Decide with user; simplest consistent rule: suffix = requested
   mode, since the user chose it.

4. **Surface the degradation** (optional but recommended): the picker
   toast already says "quoted copy" on fallback — keep, and make sure
   `fork_failed`/`no_anchor` reasons reach the toast text so silent
   degradation is diagnosable.

5. **Tests** (`tests/test_conversation_fork.py`):
   - quote a quote-seeded conversation; assert every bubble (user AND
     agent) gets a non-null `event_id` in `fork/messages`;
   - quote a full-forked conversation and vice versa;
   - full fork anchored inside the seeded prefix vs post-seed turns;
   - title assertions for quote / full / degraded-full paths.
   - Regression: existing `test_journal_event_ids`-style pairing tests
     still pass.

## Docs

Update `docs/project-features/bluedirector.md` fork section if the
degradation/title semantics change; no config changes.

## Status: done (2026-12-20)

- `_journal_event_ids` gained the ordinal leftover pairing for
  pre-fix seeded files; `_quote_fork` now stores each `msg` record
  interleaved with its synthetic `journal` frame in real-turn order
  (inline `kind: "event"` records, freshened by `_seed_fork`) — every
  seeded bubble anchors on nested forks.
- `_fork_anchor_target` counts only post-seed msgs (records after
  `meta.forked_from`); for `mode: "full"` seeds the step list is
  clipped at the recorded `target` node. Anchors inside the seed
  degrade to a quote.
- Degraded full forks keep the requested `(fork)` title suffix; the
  picker's fallback toast carries `fallback_reason`.
- `tests/test_conversation_fork.py` gained `NestedForkTest` (8
  tests); all 26 tests pass. Docs updated in
  `docs/project-features/bluedirector.md`.

## Verification

- `uv run python -m unittest tests.test_conversation_fork -v`
- Manual: quote a conversation → quote/fork the result on both user
  and agent bubbles → repeat on the fork-of-fork; check titles.
