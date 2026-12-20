<!-- project: blue-director -->

# Release dev-mode — fast iteration on the Docker image

## Goal

Cut the release-image feedback loop from "edit → full `docker build` →
`up`" to "edit → sync step → restart service". Two asks from the user:

1. **Live code**: mount the checkout into the container so source
   changes take effect without an image rebuild.
2. **Idempotent, compartmentalized steps**: the provisioning/sync
   pipeline split into stages an agent can run and re-run to repair;
   a full clean build only happens at the end when everything is green.

## Already shipped — do NOT redo

The sibling plan (release-image-end-to-end-testing, branch
`release-image-end-to-end-testing`, head `a86014c8`, committed but
NOT yet merged) already delivered the test-lane half of this work:

- `__cmd:` tool-call replies in `echo-acp/echo_acp/agent.py` (+7 tests)
- `blue-setup --check` in `docker/release/setup.sh`
- `scripts/e2e/release-e2e.sh` — fast lane GREEN end-to-end (auth,
  tools, project_create, echo dispatch, ssh clone, docker restart +
  reload); live lane implemented, manual-only, unverified by design
- Three real bug fixes the harness surfaced (setup_project.sh clone
  gap, in-container gitserver auth alias, `echo` in seeded
  `agent.runner.agents`)
- Runner hardening: env `release-e2e`, temp dirs under
  `$HOME/.cache` (colima can't bind /tmp), `wait_services` polling

**Sequencing**: merge `release-image-end-to-end-testing` into `main`
first (repo_sync agent_to_source); this plan's changes build on top.

## Remaining work — dev-mode + staged sync

### 1. `stack.sh dev` — dev-mode container (live code)

New command on `docker/release/stack.sh` (alongside `up`/`reload`):

- Runs the **same image** with:
  - `-v "$ROOT:/opt/blue"` — the live checkout (`.git` comes along;
    bonus for `/version` and `repo_status`).
  - Named cache volumes shadowing every toolchain dir, mirroring
    docker-single's `VOLUME_MAP` (`docker/docker-single/stack.sh`
    lines ~143-155): `.venv`, `blue-agent/.venv`,
    `port-keeper/.venv`, `echo-acp/.venv` (if present),
    `blueclient/node_modules`, `blueclient/dist`.
  - The same `--state-dir`/`--config-dir` host binds as `up`
    (throwaway by default; flag to persist).
- Dev mode runs the **mounted** orchestration scripts, not the baked
  `/usr/local/bin` copies — via a `BLUE_DEV_SOURCE=1` env flag that
  makes `blue-director-entrypoint`/`blue-launch`/`blue-provision`
  exec from `/opt/blue/docker/release/`.
- First dev boot populates the toolchain volumes (full `uv sync` +
  `npm ci` inside the container, cached thereafter); subsequent boots
  are near-instant.

### 2. `blue-sync` — compartmentalized idempotent stages

New in-image command (`docker exec <c> blue-sync <stage>`), plus a
`stack.sh dev-sync [stage]` one-liner for agents:

| Stage | What it does | Idempotent because |
|---|---|---|
| `deps` | `uv sync` per project (`/opt/blue`, `blue-agent`, `port-keeper`, `echo-acp`) + `npm ci` in `blueclient` | lockfile-driven no-ops |
| `web` | `blueclient npm run build` (refresh `dist/` for `vite preview`) | deterministic output |
| `tools` | re-install `/usr/local/bin` orchestration scripts from the mounted checkout | plain file copy |
| `provision` | `blue-provision` (vault, pins, git lane, env home, configs) | already seed-once |
| `all` | deps → web → tools → provision, stop at first failure naming the stage | composition |

Each stage prints `>> stage ok` / `>> stage FAILED (<name>)`. The
agent repair loop is: read failure → fix → `dev-sync <stage>` →
`blue-launch -r <svc>` or `docker restart` → verify. Re-running after
a partial failure is safe; `blue-sync` never touches `/data` state it
didn't create.

`blue-sync --check` reports staleness: mounted-source vs
installed-tools mtime, `uv sync --dry-run` drift, `dist/` older than
sources, `blue-launch -S` service status — the "what is broken right
now" view before touching anything. (Check for overlap with the
`blue-setup --check` that already landed before duplicating.)

### 3. Wire dev-mode into the existing e2e runner

`scripts/e2e/release-e2e.sh` currently boots via `stack.sh up`
(`--no-volume`, mktemp state/config). Add a `--dev` flag that boots
`stack.sh dev` instead — the fast lane then exercises the same
mount/sync path agents use daily, and the whole edit→test cycle
stays inside one long-lived container. Keep `up` as the default so
the harness still validates the real image.

### 4. Docs

- `docs/operations/release-image.md` — "Dev mode" section: `stack.sh
  dev`, `dev-sync` stages, when to still do a real build. The e2e
  section already landed on the sibling branch — extend, don't
  duplicate.
- `AGENTS.md` §10 — one line pointing at the dev loop + manual runner.

## The agent workflow this enables

1. `stack.sh dev` (first time: `dev-sync all`, ~minutes; after:
   near-instant).
2. Edit code / fix a failing setup stage → `dev-sync <stage>` →
   `blue-launch -r <svc>` → `release-e2e.sh --dev fast` → repeat.
   No image rebuilds.
3. Green → `stack.sh build && up && smoke` once as final validation.

## Out of scope / follow-ups

- **Non-root user inside the container** — the user's stated next
  step; needs image USER changes, vault/home ownership, pkeeper
  perms. Separate plan once this workbench exists.
- `BLUE_INNER_USERS=multi` lane — harness boots single; multi can be
  a third profile later.
- No DinD / `runtime: docker` agent runtimes (documented honest
  limit).
- `vite dev` HMR instead of `vite preview` + `blue-sync web` —
  possible later; preview keeps the served path identical to prod.

## Files

- `docker/release/stack.sh` — `dev`/`dev-sync` commands, volume map.
- `docker/release/Dockerfile` — mount points / install `blue-sync`.
- `docker/release/sync.sh` (new) — staged sync command.
- `docker/release/entrypoint.sh`, `launch.sh` — `BLUE_DEV_SOURCE`
  handling.
- `scripts/e2e/release-e2e.sh` — `--dev` flag (post-merge).
- `docs/operations/release-image.md`, `AGENTS.md` — docs.

## Verification

- `bash -n` on all touched shell.
- `stack.sh dev` boots; `dev-sync all` green; edit a Python file →
  `blue-launch -r agent` picks it up without rebuild.
- `scripts/e2e/release-e2e.sh --dev fast` green; plain `fast` still
  green on a real build.
- `stack.sh build && up && smoke` still green on a real build.

## Status — COMPLETED

- `stack.sh dev` / `dev-sync` (docker/release/stack.sh): checkout
  mounted at `/opt/blue`, `BLUE_DEV_SOURCE=1`, named toolchain cache
  volumes (`<prefix>-venv`, `-venv-pkeeper`, `-node-modules`, `-dist`,
  `-uvcache`, `-npm`, + `blue-agent`/`echo-acp` venvs when the host has
  them), own `<prefix>-data` volume, throwaway mktemp state/config
  under `${BLUE_DEV_TMP:-~/.cache}` unless `--state-dir`/`--config-dir`
  are passed. Named volumes get populated from the image's baked
  toolchain (`scripts/install` + `npm run build` created it), so the
  first dev boot is already fast; the entrypoint still populates an
  empty tree via `sync.sh all`.
- `blue-sync` (docker/release/sync.sh, baked as `/usr/local/bin/blue-sync`):
  stages `deps|web|tools|provision|all` + `--check`/`check` staleness
  report (installed-vs-mounted tools, `uv sync --dry-run` drift keyed on
  "Would make no changes", dist/ vs sources, `-S env` services). Re-execs
  the mounted twin under `BLUE_DEV_SOURCE`.
- `BLUE_DEV_SOURCE` self-forward added to entrypoint/launch/provision/
  setup; `stack.sh dev` also overrides `--entrypoint` to the mounted
  script — dev mode works even on images predating this change
  (verified live).
- Parser: unknown dash args now pass through for `exec`/`dev-sync`
  (`exec blue-launch -r env`, `dev-sync --check`); a `--` separator
  dumps the rest into CMDARGS. Known options keep parsing anywhere.
- `scripts/e2e/release-e2e.sh --dev` boots the lane through `stack.sh
  dev`; `up` remains the default.
- Docs: `docs/operations/release-image.md` "Dev mode" section +
  `--dev` bullet in the E2E section; `AGENTS.md` §10 dev-loop line.

### Verification results (2026-12-20)

- `bash -n` clean on all touched shell.
- `stack.sh --name blue-rel-dev dev` on the PRE-change image: booted,
  healthy, all services up (backward-compat path proven).
- `dev-sync check` correctly flagged tool/dep drift; `dev-sync all`
  and `dev-sync tools` converged it to a fully green check (exit 0).
- Live-code proof: edited `bluedirector/routes/misc.py` `/health` →
  `exec blue-launch -r dr` → response carried the edit; reverted, no
  rebuild involved.
- `scripts/e2e/release-e2e.sh --dev fast` — PASS (pre-change image).
- `stack.sh build` + `up` + `smoke` — PASS (fresh image with baked
  `blue-sync`).
- `scripts/e2e/release-e2e.sh fast` — PASS (fresh image).
