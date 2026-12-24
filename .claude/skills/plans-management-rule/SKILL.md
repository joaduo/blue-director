---
name: "plans-management-rule"
description: "Always-on dispatch rule — apply on every turn: the dispatched plan dropped into .plans/ is the spec; execute it, keep its status current, and finalize it at end of turn"
---

# Dispatched plans: execute, then finalize

You were dispatched to execute a plan that is already written — the dispatch setup dropped it into `.plans/` and your prompt points at it. You do not plan; you execute. The plan branch is already checked out — never create a branch.

## During the turn

- Read the plan file first; it is the spec for this unit of work. Keep its checkboxes/Status current as you go.
- If the work forks, drop subplans into `.plans/` as `<slug>-<name>.md` and link them from the main plan — same branch, never a new one.
- `git branch-commit` never stages `.plans/` or `.plans-history/`; only `git branch-close` archives plans.

## Ending the turn

### Success — the plan is done and verified

Finalize this unit of work before reporting back:

1. Mark the plan (and any subplans) completed.
2. `git branch-commit "<message>"` — commit the turn's remaining work.
3. `git branch-close` — archive commit of `.plans/*.md`, copy into the gitignored `.plans-history/` stash, deletion commit. Plans stay recoverable from branch history and the local stash; they never linger in the tree to go stale for the next dispatch.
4. End your final message with the finish marker — a `__FINISH_PLAN__` line followed by a fenced yaml block:

    __FINISH_PLAN__
    ```yaml
    branch: <plan branch name>
    status: done
    head: <tip commit sha>
    ```

   The orchestrator reads it to publish your declared branch to the canonical store and tag its head `session/<your session id>` — that tag is how finished work maps back to this dispatch. Never push yourself; the marker is the whole publish contract.

Closing ends *this unit of work* only — the conversation stays open and the branch keeps existing; a queued follow-up plan may branch off the committed tip. Never merge or push unless asked.

### Failure — something failed that you could not resolve

- Report the error and the state you left behind; never announce success — and do NOT emit the finish marker (it is a success signal; the orchestrator publishes whatever it declares).
- Do NOT run `git branch-close`, and do NOT commit the leftover work — a commit claims "a state worth building on", which a failed turn can't. Leave the tree dirty: the post-turn teardown reports it in the session journal and the next dispatch's clean-checkout gate offers an explicit wipe-or-preserve choice. Commits already made at real milestones stay — just don't add a fake "done" one.

## Rules

- Never delete plan files by hand — the archive-then-delete pair inside `git branch-close` is what keeps them documented.
- `git branch-close` refuses on the default branch (a `current`-mode dispatch can land there): commit the work, leave the plan in `.plans/`, and report that the plan could not be archived.
- If `git branch-commit` or `git branch-close` fails for any other reason, report the error — don't force it.
