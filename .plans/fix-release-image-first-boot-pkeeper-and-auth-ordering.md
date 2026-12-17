<!-- project: blue-director -->

# Fix release image first boot (pkeeper + auth ordering)

Found while running the release image locally on a fresh `/data` volume. Two coupled bugs make a clean `docker run` come up with broken auth — must be fixed before the image is published.

## Bug 1 — pkeeper dies on first boot
`uv run port-keeper serve` inside `/opt/blue/port-keeper` creates the project venv on first launch: it syncs 35 packages, then fails with `can't open file '/opt/blue/port-keeper/.venv/bin/port-keeper'` — the console script isn't linked yet when `uv run` tries to exec it (first-run sync race). Log inside container: `/root/.cache/screen-stack/logs/port-keeper-serve.log`. A manual `blue-launch -r pk` works because the venv is complete by then.

Likely fix direction (agent decides): pre-build the port-keeper venv at **image build time** in `docker/release/Dockerfile` (e.g. `uv sync` for the port-keeper project — check how `blue-agent/.venv` already gets built and mirror it), so first boot never hits the sync race. Alternatively make the launcher retry/wait — but baking the venv is the robust fix.

## Bug 2 — services started before keeper stay auth-broken
The director (:8766), secagent (:8771) and sidecar (:8767) launched while pkeeper was down; their auth gates then refuse everything (401 `authentication required` on `/chat`, `POST /conversations/new` fails) even after pkeeper recovers — they needed a full `blue-launch -r env` to pick up tokens.

Likely fix direction: gate env-service startup on the keeper answering — e.g. blauncher waits for `http://127.0.0.1:<pkeeper_port>/healthz` before starting dependent services, or the services retry identity/token resolution instead of latching the failure. Pick whichever fits the existing launcher design; the requirement is: **a fresh-volume first boot must come up with working auth and zero manual steps**.

## Verification
- Reproduce cleanly: `docker/release/stack.sh clean` (drops image+volume) → `build` → `up` → `smoke` must pass FIRST TIME, including the real-auth echo turn — no manual `blue-launch -r pk` or `reload`.
- Also verify a `down`/`up` cycle on the existing volume still works (idempotent provision).
- Update `docs/operations/release-image.md` if behavior/ordering docs change; note the fix in the doc's honest-limits section if relevant.

## Context
- Branch to work on: the release work lives on `personal/installable-blue-director-docker-image-g` — base the fix there (chain onto it) or on `main` if it has merged by then; check `repo_status`/`plan_queue` first.
- Repro details are in the plan `run-the-release-image-locally.md` (same plans dir) under "Issues found".

## Status — done

- Bug 1: `scripts/install` `step_venv` now also runs `uv sync` in
  `port-keeper/` (the Dockerfile's `RUN ./scripts/install` bakes it);
  `--check` verifies `port-keeper/.venv/bin/port-keeper`.
- Bug 2: `ensure_port_keeper` (blauncherlib/keeper.py) waits for
  `/healthz` after starting the keeper — fatal after `restart_wait`,
  so identities never mint against a dead keeper.
- Verified on colima/docker 29: `stack.sh clean → build → up → smoke`
  PASS on the first boot of a fresh `/data` volume (incl. the
  real-auth echo turn); `down`/`up` on the kept volume PASS again.
- Docs: `docs/operations/release-image.md` Port Keeper row notes the
  baked venv + healthz gate.
