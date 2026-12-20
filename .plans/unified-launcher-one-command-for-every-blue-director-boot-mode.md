<!-- project: blue-director -->

# Unified launcher — `blue` shim over every boot mode

**Status: done** — all five phases landed; see "Verification" below.

## Goal

One user-facing command to bring Blue Director up in ANY shape —
host-single, host-multi, docker-multi, docker-single, the release
image (prod or dev-mode), e2e lanes — selectable by flags, not by
remembering which script owns which mode.

**Decision (user, 2026-12-20): a thin shim, not a merge.** Each scope
keeps its own scripts and logic — production lifecycle stays in
`bdocker`/`blauncher`, testing stays in the e2e scripts, the release
image stays in `docker/release/stack.sh`. The unified command only
*routes*: parses the common flag surface and delegates. No logic
mixing between production and testing paths.

## Current state (post-merge, verified on main @ 330b05c)

The two prerequisite plans already landed:

- `run_blue_director.sh` is DELETED — `blauncher` is the only host
  engine; `bdirector` is a pure alias → `bdocker`.
- Release dev-mode exists: `docker/release/stack.sh dev` (live
  `/opt/blue` mount + toolchain cache volumes) and `dev-sync
  [stage]`→`blue-sync` (idempotent deps/web/tools/provision stages);
  `release-e2e.sh --dev` boots the fast lane on it.
- `scripts/e2e/release-e2e.sh` — manual e2e, fast (green) + live
  (manual-only) lanes.

### Every boot entry point that exists today

| Entry point | Scope | Role |
|---|---|---|
| `bdocker -e <env>` | production | THE env launcher — resolves mode from `agent.env_mode` + `runtime:` keys (`bdockerlib/modes.py`): host-single / host-multi / docker-multi / docker-single. Actions: up/down/status/doctor/logs/init/env + per-service ops passthrough. |
| `bdirector` | compat | Alias → `bdocker`. Stays forever. |
| `bdev` | ephemeral | Throwaway keeper-allocated envs per worktree — **overlaps `bdocker env up`**. |
| `blauncher`/`blue-launch` | engine | Host window engine (screen/daemon); also runs INSIDE the release container. Not user-facing on host. |
| `bsec` | provisioning | `user add`, `gitserver`, `docker`, `android`, `telegram`, `smsclient`, `config` — building blocks. |
| `docker/docker-single/stack.sh` | testbed | Driven THROUGH `bdocker` on `env_mode: docker-single` envs, or directly by the e2e leg lane. |
| `docker/release/stack.sh` | release | build/up/smoke/setup/reload/down/clean/shell/exec/status/logs/**dev**/**dev-sync**. Own flag style, `BLUE_ENV`, host bind flags — outside bdocker. |
| `scripts/e2e/*.sh` (5 runners) | testing | e2e.sh (Playwright host stack), e2e-live.sh, e2e-docker-single.sh (leg), e2e-env-reset.sh, release-e2e.sh. Each knows its own boot path. |

### Mode vocabulary (canonical — `docs/operations/deployment-modes.md`)

`host-single` | `host-multi` | `docker-multi` | `docker-single` +
release image as distribution (host-single/host-multi inside).

## Gaps the shim must cover

1. **Release image is outside the unified surface** — own command,
   own env var, own flags, plus the new `dev`/`dev-sync` pair.
2. **Two ephemeral paths** — `bdev` vs `bdocker env up`.
3. **E2E lanes are five separate scripts** — no single "run the tests
   for this mode" entry.
4. **Flag spelling drift** — `--single-user`/`--multi-user` (bdocker,
   blauncher), `BLUE_INNER_USERS` (release), `--multi` (docker-single
   stack.sh), `agent.env_mode`/`runtime:` (config).
5. **Inside-container ops** — release users must `docker exec` to
   reach `blue-launch`; the shim should hide that for status/restart.

## Design — `blue` (name decided by user, 2026-12-20)

New thin entry point (Python, like `bdocker` — resolves repo venv,
re-execs). It parses ONE flag surface and delegates; it contains no
service logic itself.

```sh
blue up     --mode host-single|host-multi|docker-multi|docker-single|release \
             --users single|multi --dev --e2e fast|live -e <env>
blue status|doctor|logs|restart|down|shell|exec ...same selection flags...
blue sync   [stage]                # release dev-mode only → dev-sync
blue test   fast|live|leg|live-env # e2e lanes, routed by --mode
blue env    up|down|list|status    # ephemeral → bdocker env (bdev alias)
```

### Flag mapping

| Unified flag | Routes to |
|---|---|
| `--mode` absent | `bdocker -e <env>` unchanged — config decides (existing envs untouched) |
| `--mode host-single` | `bdocker -e <env> --single-user` |
| `--mode host-multi` | `bdocker -e <env> --multi-user` |
| `--mode docker-multi` | `bdocker -e <env>` (runtime: keys or config) |
| `--mode docker-single` | `bdocker -e <env>` on `env_mode: docker-single` config |
| `--mode release` | `docker/release/stack.sh <action>` with `--name/--state-dir/--config-dir` mapped; `BLUE_ENV` ← `-e` |
| `--dev` (release only) | `stack.sh dev` instead of `up`; persists for status/restart via lane file |
| `--users single\|multi` | `BLUE_INNER_USERS` (release) / `--single-user`,`--multi-user`,`--multi` (host/docker-single) |
| `blue test fast` | `scripts/e2e/e2e.sh` / `e2e-docker-single.sh` / `release-e2e.sh fast` by `--mode` |
| `blue test live` | `e2e-live.sh <env>` / `release-e2e.sh live` (manual-only lane stays manual) |
| `blue env *` | `bdocker env *`; `bdev` becomes an alias |
| `blue sync` | `stack.sh dev-sync` (release dev containers only) |

### Shim internals

- `scripts/blue` — thin python entry (same re-exec pattern as
  `bdocker`/`blauncher`). Delegation targets: `bdockerlib.cli` for
  host/docker modes, `docker/release/stack.sh` subprocess for release,
  the e2e scripts for `test`.
- Release adapter: either call `stack.sh` with translated args, or
  (cleaner) extract its arg parsing so both surfaces share it —
  decide in implementation; shim-first keeps phase 1 small.
- Inside-container ops: for release `status|logs|restart|down`, the
  shim wraps `docker exec <name> blue-launch ...` so users never type
  exec manually.
- `--help` prints the mode matrix + which engine owns each mode.

### Phases

1. **Shim skeleton** — `scripts/blue` parses flags, `up/status/down`
   route to `bdocker` for host/docker modes only. Release/e2e
   actions print "not yet routed". Install/link alongside bdocker.
   ✅ done (full routing landed in one pass — no "not yet routed" stub)
2. **Release routing** — `--mode release` up/status/restart/down/
   shell/exec/logs + `--dev` + `--users` + `blue sync`. Aligns
   stack.sh flags if gaps appear.
   ✅ done — subprocess adapter, no stack.sh changes needed; the lane
   file (`~/.local/state/blue-director/blue/release-<name>.json`)
   remembers `dev|prod` + `--name`/`--env`/dirs so follow-up commands
   don't restate them; `sync` gates on it.
3. **Test routing** — `blue test <lane>` dispatches to the right e2e
   script by mode; docs teach one command.
   ✅ done — all five scripts: `fast` (e2e.sh --fast / leg up+smoke+down
   / release-e2e.sh fast), `live` (e2e-live.sh / release-e2e.sh live),
   `leg` (e2e-docker-single.sh passthrough), `live-env` (e2e-live.sh),
   `reset` (e2e-env-reset.sh). `blue up --e2e fast|live` chains the
   in-place post-boot gate (e2e-live.sh / smoke / stack.sh smoke).
4. **Env unification** — `blue env` = `bdocker env`; `bdev` becomes
   a deprecation alias. ✅ done — `scripts/bdev` forwards to `blue env`
   (the docker-first lifecycle; `.dev-env/`→`.bdocker-env/`,
   `.dev-home/`→`.bdocker-home/`).
5. **Docs** — `deployment-modes.md` gains the command matrix;
   `bdocker.md`/`release-image.md`/`AGENTS.md` name `blue` the front
   door; per-scope docs keep owning their details. ✅ done — plus
   `ephemeral-dev-envs.md` retitled to `blue env`/`bdocker env`,
   `dev-as-secretary.md`, `docker-single-testbed.md`, `docs/README.md`,
   `project-features{,-desc}.md`, `port-keeper.md`, blauncher README.

## Decisions

1. **Name** — `blue` (decided; matches the in-image `blue-*` family).
2. **Release adapter depth** — subprocess to `stack.sh` (taken: no
   shared arg-parsing needed — the spellings already align).
3. **`blue test` scope** — all five e2e scripts routed (decision:
   full coverage was cheap — `reset` maps to `e2e-env-reset.sh`).

## Files

- `scripts/blue` (new) — the shim. ✅
- `scripts/bdev` — alias shim (phase 4). ✅
- `docker/release/stack.sh` — flag alignment only if needed. (not needed)
- `scripts/install` — link `blue` into `~/.local/bin`. ✅
- `tests/test_blue.py` (new) — shim unit tests. ✅
- `tests/test_linux_install.py` — fake-repo target list. ✅
- `docs/operations/deployment-modes.md`, `bdocker.md`,
  `release-image.md`, `docker-single-testbed.md`,
  `ephemeral-dev-envs.md`, `dev-as-secretary.md`, `docs/README.md`,
  `docs/project-features{,-desc}.md`, `docs/project-features/
  port-keeper.md`, `scripts/blauncher/README.md`, `AGENTS.md` — docs. ✅

## Verification

- `blue -n up --mode <each>` prints the right delegation (all modes +
  release + test lanes verified via `-n` and `tests/test_blue.py` —
  37 tests). Real boots: `blue test fast --mode docker-single` /
  `--mode release` need a docker daemon + minutes — the unit suite
  asserts the routed argv; run the lanes by hand when desired.
- `blue --mode release status|restart|down` works without manual
  `docker exec` (routes to `stack.sh` which wraps `docker exec …
  blue-launch` internally).
- Existing surfaces unchanged: `bdocker`, `bdirector`, `stack.sh`
  direct calls untouched; `bdev` prints a deprecation note and forwards
  to `blue env` (behavior change is deliberate — the plan's env
  unification).
- `bash -n scripts/bdev scripts/install` + `python3 -m py_compile
  scripts/blue` clean; root unittest suite green.
