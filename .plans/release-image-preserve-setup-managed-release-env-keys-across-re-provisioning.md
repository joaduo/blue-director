<!-- project: blue-director -->

# Release image: preserve setup-managed release.env keys across re-provisioning

# Release image: preserve setup-managed release.env keys across re-provisioning

## Context

Follow-up to the allowedHosts fix (same branch `release-image-vite-preview-blocks-the-ta`). While verifying that fix live on a deployed machine, two persistence bugs surfaced in `docker/release/`:

1. **`provision.sh` rewrites `release.env` unconditionally on every boot.** `setup.sh step_tailscale` appends `RELEASE_TS_PORT=443` expecting it to persist, but the next `docker restart` regenerates the file and the value is lost → `tailscale serve` ends up unpublished and the whole site goes down after any container restart.
2. **`install.sh` offers no way to pass extra env vars to `docker run`.** Operator fixes like `-e BLUE_WEB_CLIENT_ALLOW_HOST=…` are lost whenever the container is recreated via install.sh.

## Goal

Setup-time state written into `release.env` (or equivalent lane state) must survive re-provisioning/restarts, and there must be a supported way to inject extra container env at install time.

## Scope

- `docker/release/provision.sh`: stop clobbering keys it doesn't own. Either merge/preserve unknown or setup-managed keys when regenerating `release.env`, or split state — provision-owned keys vs setup-owned keys (e.g. provision writes only what it manages; setup.sh appends its keys to a section/file provision won't touch). Pick the smallest change that keeps `launch.sh` sourcing working (`RELEASE_ENV`, `RELEASE_MODE`, `RELEASE_HOME`, `RELEASE_TS_PORT` are all read there; `docker-single.env` lane file has the same hazard — check it too).
- `docker/release/setup.sh step_tailscale`: keep writing `RELEASE_TS_PORT` (now actually persistent); verify the tailscale step re-publishes serve on boot if needed.
- `docker/release/install.sh`: add a way to pass extra `docker run -e` vars — e.g. an `EXTRA_ENV`/`BLUE_EXTRA_ENV` passthrough or repeated `-e KEY=VAL` args forwarded into the run; document it.
- Docs: `docs/operations/release-image.md` — document the persistence contract and the env passthrough; note the `docker restart` → serve republish behavior.

## Tests

- Shell-level test or e2e coverage: simulate provision re-run and assert `RELEASE_TS_PORT` (and any setup-appended key) survives; assert install.sh forwards extra env into the container env.
- `scripts/e2e/release-e2e.sh fast` must still pass.

## Constraints

- Commit on the existing branch `release-image-vite-preview-blocks-the-ta` — do not open a new branch.

## Status: done

- `docker/lane-env.sh` (new shared writer) preserves non-managed keys; wired into `docker/release/provision.sh`, `docker/docker-single/provision.sh`, `docker/docker-single/provision-multi.sh`.
- `docker/release/install.sh`: `EXTRA_ENV` passthrough into `docker run -e`.
- `tests/test_lane_env.py`: 9 tests — merge/idempotency/managed-key drop + install.sh EXTRA_ENV via fake docker.
- Docs: `docs/operations/release-image.md`, `docs/operations/docker-single-testbed.md`; AGENTS.md §11 bash -n list updated.
- Gates: `tests.test_lane_env` green, `release-e2e.sh fast` PASS, `release-e2e.sh --dev fast` PASS (dev lane exercises the live provision merge).
