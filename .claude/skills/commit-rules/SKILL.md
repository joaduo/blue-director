---
name: "commit-rules"
description: "Always-on dispatch rule — apply on every turn: run git branch-commit at milestones and at end of a successful turn, then git branch-close to finalize the plan"
---

# Commit rules

- **Milestones**: run `git branch-commit "<message>"` at natural breakpoints. It commits all pending changes except `.plans/` and `.plans-history/` — plans are never committed mid-turn.
- **End of turn**: a successful turn ALWAYS ends with `git branch-commit` for the remaining work, then `git branch-close` to archive and remove the plan (see the plan-lifecycle rule). Never end a successful turn with uncommitted work or a live plan file in `.plans/`. A failed turn commits nothing further and closes nothing: report the error and leave the dirty tree for the next dispatch's wipe/preserve gate.
- The `git-branch-*` tools live in `blue-utils/scripts/` and are installed into `~/.local/bin` by the repo-root `scripts/install` (it covers the whole `git-*` glob). If a tool is missing from the PATH, run that script first.
- **Chained plan queues**: your branch may be one link of a serial plan queue — the orchestrator can also `git branch-commit` the checkout when the chain advances, and the next queued plan branches off the committed tip. Your end-of-turn close leaves `.plans/` empty so the next link starts clean.
- Branch creation is handled outside the agent — never create a branch.
- Never merge or push unless asked — publishing finished work is the orchestrator's job: your `__FINISH_PLAN__` marker (see the plan-lifecycle rule) declares branch/status/head, and it pushes + session-tags the head for you.
