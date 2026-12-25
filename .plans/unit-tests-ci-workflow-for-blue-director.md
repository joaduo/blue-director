<!-- project: blue-director -->

# unit_tests CI workflow for blue-director

# unit_tests CI workflow — lightweight unit tests on GitHub Actions

Goal: a single lightweight workflow, `.github/workflows/unit_tests.yml`, that runs **unit tests only** for every subproject, gated by changed paths so a PR only pays for what it touched. No e2e, no instrumented Android, no docker installer suite, no live lanes.

Context: `.github/workflows/` currently has only `release-image.yml` (and `release-base-image.yml`). A broader design exists in `github-tests-plan-for-blue-director`; this plan is the deliberately small first slice of it.

## Scope — jobs

One `changes` job using `dorny/paths-filter` (or `on.pull_request.paths` + per-job `if`), then one job per lane:

1. `python-root` — ubuntu-latest, `astral-sh/setup-uv`, `uv sync --locked`, then `.venv/bin/python -m unittest discover -s tests`. Excludes `tests/docker/run-installer-tests.sh` (needs Docker — out of scope for the lightweight lane). Paths: `bluedirector/**`, `bsec/**`, `tests/**` (minus `tests/docker/**`), `scripts/**`, `pyproject.toml`, `uv.lock`, `.python-version`.
   - Note: root `requires-python = ">=3.15"` — let `uv` resolve the interpreter (it downloads one if the runner image lacks it); verify `uv python install`/`uv sync` works on `ubuntu-latest` in the first run.
2. `python-subprojects` — matrix over the uv/pytest packages: `blue-agent`, `port-keeper`, `devin-acp`, `claude-acp`, `echo-acp`, `opencode-acp`. Each: `uv sync --locked` + `uv run pytest` (or `.venv/bin/python -m pytest`) from the package dir. blue-agent pulls the four `*-acp` path deps — fine, it just gets slightly slower; alternatively split into two matrix groups. Paths: the package dir plus shared lock/config changes.
3. `python-clients` — `blue-sms/client` and `blue-telegram/client`: plain `unittest`, no uv project — `python -m unittest discover -s tests` from each client dir (system python3 on the runner is enough). Paths: `blue-sms/**`, `blue-telegram/**`.
4. `web-unit` — ubuntu-latest, `actions/setup-node` (version from `blueclient/package.json` engines or `.nvmrc` if present), `npm ci`, `npm run test:unit` (vitest, 6 `*.test.ts` under `src/`), then `npm run build` (`vue-tsc -b && vite build`) as the typecheck/build gate. Paths: `blueclient/**`.
5. `android-unit` — ubuntu-latest + `actions/setup-java` temurin 21 + gradle cache (`gradle/actions/setup-gradle`), `cd blue-smart && ./gradlew testDevDebugUnitTest`. ~35 Kotlin test classes under `app/src/test`. Paths: `blue-smart/**`. This is the heaviest job; keep it path-gated so it only runs on Android changes.
6. `lint` — cheap gate: `ruff check` on `bluedirector/`, `bsec/`, `tests/` per AGENTS.md §11. Confirm it's clean on `main` first; fix any pre-existing findings in the same PR or defer the job if the cleanup is large.

## Trigger

`on: pull_request` + `push` to `main`, plus `workflow_dispatch` for manual full runs. Use the `changes` job outputs with `needs:` + `if:` so unrelated jobs are skipped entirely (cheap and readable).

## Non-goals (explicitly out of scope)

- Playwright e2e (`test:e2e`, `e2e-live`) — needs the full stack.
- Android instrumented tests (`androidTest`) — needs an emulator.
- `tests/docker/run-installer-tests.sh` — needs a Docker daemon.
- `blue-utils` — no tests.

## Implementation notes

- New file only: `.github/workflows/unit_tests.yml`. No repo code changes expected.
- Caching: `setup-uv` caches the uv store; `setup-gradle` caches `~/.gradle`; `actions/setup-node` + `package-lock.json` gives npm cache for free.
- Keep the workflow itself simple: no matrix explosion, no services, no secrets.
- Verify locally where possible before pushing: run each command in the dev checkout (`~/src/blue-director` equivalent) to confirm it passes on `main`.

## Validation on GitHub Actions

The dispatched agent **can and should push to `https://github.com/blue-director-ci/blue-director`** — that remote exists precisely as a CI test bed and the agent has credentials for it. Use it to actually run the workflow and iterate:

1. Implement the workflow on a branch.
2. Push the branch (or a test branch) to the `blue-director-ci/blue-director` remote and open/observe the Actions run — or push to a branch there that triggers the workflow.
3. If jobs fail (e.g. `uv` can't resolve Python 3.15, missing system deps, gradle issues), fix the workflow and re-push until green.
4. Report which lanes passed/failed and any fixes made.

Caveats:
- This push target is ONLY for validating CI — do not treat it as the canonical repo and do not push `main` there as a release action; the source repo remains the `blue-director` canonical remote.
- If the push fails for auth/permission reasons, report it and stop — do not retry with invented options.

## Documentation impact

- Add a short section to `docs/project-features/testing-and-development.md` describing the `unit_tests` workflow lanes and how to run them locally (commands already in AGENTS.md §11/§13).
- `AGENTS.md` needs no changes — canonical local commands are unchanged.

## Open questions

1. Workflow name/file: `unit_tests.yml` — confirm the user wants exactly that name (they asked for the workflow to be called "unit_tests").

## Status — done

All lanes green on `blue-director-ci/blue-director`:

- PR run 51738855762 (pull_request, path-gated): every scheduled lane passed — `changes`, `lint`, `web-unit`, `python-clients`, `python-root`, all six `python-subprojects` matrix entries (`blue-agent`, `port-keeper`, `devin-acp`, `claude-acp`, `echo-acp`, `opencode-acp`). `android-unit` correctly skipped (diff doesn't touch `blue-smart/**`).
- Dispatch run 51739464522 (workflow_dispatch): all lanes passed including `android-unit` (3m11s).

Iteration took three pushes: initial workflow, then `fc80cfe` (git identity env, PulseAudio, native deps, runner-image tool shadowing, platform-bound test fixes), then `0e654b2` (read-only `git status` via `GIT_OPTIONAL_LOCKS=0`, platform-aware tailscale hints, ANSI-stripped help assertion).
