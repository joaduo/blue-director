<!-- project: blue-director -->

# project_create: default to gitserver-only, no GitHub

Context: creating a project via project_create failed twice for the user — first because several agent_users are configured and the call did not pass one, then because github defaulted to requested and no GitHub identity is configured on the server, even though the canonical remote is the local gitserver.

Goal: make project_create succeed with sensible local-first defaults.

Desired behavior:
- github defaults to false: a bare project_create call creates the canonical gitserver remote only, no GitHub repo, and succeeds without any GitHub identity configured.
- github is strictly opt-in: passing github=true must still require a configured GitHub identity and fail loudly when none is configured — no silent fallback.
- github=false stays explicit and equivalent to the default.

Scope:
- [x] Change the default of the github param in `_tool_project_create` from requested (`not adopt_flag`) to false (gitserver-only) — `bluedirector/secretary/tools.py`.
- [x] Update the tool docstring + inline comment to state github is opt-in.
- [x] Update tests (`tests/test_bsec_projects.py`): `test_tool_defaults_github_true` → `test_tool_defaults_github_false`; rename `test_tool_passes_adopt_and_skips_github_default` → `test_tool_passes_adopt_and_explicit_github` and fix the stale comment.
- [x] Fix stale comment in `scripts/e2e/release-e2e.sh` (claimed github defaults ON); keep the explicit `github:false` — defensive against a future default flip.
- [x] Clarify github is opt-in in `home-skel/AGENTS.md` (the secretary's own instructions).

Out of scope: agent_user stays explicit — with several agent_users configured the caller must pass one; that error is intended behavior. `empty` stays opt-in (a seeded repo is the dispatchable-by-default shape; empty is only for push/import-later workflows).

Constraints: minimal change in the secretary-tools server surface; preserve existing behavior for callers that already pass github explicitly (`create_project` itself is untouched — `github: bool = False` was already its default there and on `bsec project add --github`).

Documentation impact: none beyond `home-skel/AGENTS.md` — the docs already describe `--github`/`github=true` as opt-in (the old tool default was the outlier).

Verification: `tests.test_bsec_projects` (ProjectCreateToolTest) + full unittest run.
