<!-- project: blue-director -->

# Plan: Support empty project creation and late remote import

**Status: completed** — `--empty`/`empty` mints an unborn store repo (GitHub remote allowed but left empty), late `repo_url` import lands on commit-less store repos only, `setup_plan.sh` refuses unborn checkouts clearly; tests + docs updated.

## Goal
Allow registering a project whose canonical store repo starts with NO seed commit, so an existing external repo can be pushed into it later without unrelated-history merges.

## Context (verified in the repo)
- `bsec project add` / secretary `project_create` always mints the skeleton via `blue-agent/scripts/setup_new_project.sh`, which guarantees >=1 commit: it writes a minimal `README.md` (`# <name>`) plus `.gitignore` and commits "Initial commit". The skeleton root (`agent.projects.skeleton`, default `skeleton/`) only ships `.gitignore`.
- The guarantee exists because dispatch cannot branch off an unborn HEAD — but `setup_project.sh` already bootstraps a lone `.gitignore` commit for empty local sources, so the checkout side has a fallback.
- `project_create repo_url=<url>` imports an existing remote, but ONLY at creation time — on an existing project it fails with "already exists".
- The gitserver store is append-only (`receive.denyNonFastForwards`, `receive.denyDeletes`), so once a seed commit lands, real history can never replace it — every import becomes a forced unrelated-history merge (this already happened with `type-space-highlighting`).
- `adopt` registers a repo already on the store but refuses to create it and requires `main` to exist.
- Relevant code: `bsec/projects.py` (`create_project`, `_mint`, `_create_on_store`, `_import_on_store`, `_adopt_on_store`, `_ensure_seed_commit`), `bsec/gitserver.py` (`init_store_repo`, `seed_store_repo`, `cmd_remote`), `bsec/cli.py` (`project_add` — boolean flags use `--x/--no-x` pairs like `--github/--no-github`, `--adopt/--no-adopt`), `bluedirector/secretary/tools.py` (`_tool_project_create` — params are snake_case).

## UX surface (decided)
- Secretary tool `project_create`: new param `empty` (bool, default false).
- CLI `bsec project add`: `--empty`, implemented as `empty: bool = typer.Option(False, "--empty/--no-empty")` in `bsec/cli.py`, matching the existing `--x/--no-x` convention.
- `empty`/`--empty` is incompatible with `--template` (the template IS the seed). Interaction with `--github` to decide: either refuse, or allow creating the GitHub remote empty (no initial commit to push) — pick one and document it.
- No new flag for late import: `repo_url` is accepted on an existing project ONLY when the store repo still has no commits; once commits exist it keeps refusing.

## Tasks
1. Thread `empty` through `create_project` (`bsec/projects.py`) and `_tool_project_create` (`bluedirector/secretary/tools.py`); add validation for the `--template`/`--github` interactions above.
2. Implement the empty mint path for `canonical=gitserver`: create `<name>.git` via the `init` wire verb WITHOUT pushing any seed commit; register `repo:` as today; skip GitHub remote creation unless requested (per the `--github` decision).
3. Make provisioning/dispatch safe on an unborn store repo: verify `setup_project.sh`'s empty-source bootstrap covers the clone-of-empty-repo case; if not, extend it. An empty project must still be dispatchable or fail with a clear error — no silent breakage.
4. Support late import: allow `repo_url` on an existing project ONLY when the store repo has no commits — clone under the secretary's identity (reuse `_import_on_store`), push refs to the store, record GitHub upstream in `remotes.yaml` for `mirror`.
5. Keep `adopt` semantics unchanged; document that a seeded (non-empty) project still refuses import.
6. Tests: cover empty creation, `--empty` + `--template` refusal, late import success on unborn repo, refusal once commits exist, and dispatch/provision on an empty store repo.
7. Docs: update `docs/operations/gitserver.md` and `docs/project-features/*` for the new flag/flow; reflect the new tool param in any tool-surface docs.

## Constraints
- Never weaken the store's append-only receive matrix.
- Do not change behavior for existing projects or the default mint path.
- Artifacts in English.

## Acceptance Criteria
- `project_create empty=true` / `bsec project add --empty` registers a project with a truly empty store repo (no seed commit, no README).
- An existing remote can be imported into that empty project later via `repo_url`, landing history without merges.
- Import into a project that already has commits still refuses cleanly.
- Tests and docs cover the new paths.
