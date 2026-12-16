---
description: "Cite code with clickable file/snippet references whenever a reply mentions a function, symbol, file, or behavior"
trigger: always_on
---

# Code Citations in Replies

When a reply mentions code — a function, class, endpoint, config key,
file, or a specific behavior — always attach a clickable reference so
the user can jump to it. Never name a symbol "into the air" without
its location.

- Prefer `<ref_snippet file="/abs/path" lines="start-end" />` when
  pointing at a specific function or block.
- Use `<ref_file file="/abs/path" />` for whole files.
- At minimum, include `path:line` inline when a snippet tag would be
  overkill (e.g. `pipeline.py:139`).
- Applies to explanations, comparisons, plan discussions, and reviews
  — any answer that references project code.
- Applies the same to *planned* changes: in a change list, step list,
  or "what I'd modify" summary, every item cites its target file
  (`<ref_file>` or full path) — a bare basename like `stt.py` or
  `server.py` is ambiguous (there may be several in the repo) and
  unclickable. Symbols that don't exist yet can't get a line number;
  cite the file that will receive them. For files that would be
  *created*, write the intended full path inline.
- Verify the reference before citing: mention only symbols/lines you
  actually read (or grep) during the session; don't cite from memory.
