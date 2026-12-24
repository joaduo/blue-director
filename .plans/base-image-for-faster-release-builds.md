<!-- project: blue-director -->

# Base image for faster release builds

**Status: done** — implemented and verified locally: `Dockerfile.base`
built (`blue-director-base:local`), the thin release image built FROM
it in ~35s with every dependency step skipped on unchanged lockfiles,
and `scripts/e2e/release-e2e.sh fast` passed end-to-end on the result.

## Problem

`docker/release/Dockerfile` COPYs the whole repo checkout at `/opt/blue`
before the heavy dependency steps (`./scripts/install` → `uv sync` ×2,
`npm ci` for blueclient, port-keeper venv; then `npm run build`). Any
source change busts the cache for every layer after the COPY, so every
release reinstalls all dependencies from scratch. Only the pre-source
layers (apt, Node, uv, tailscale, devin, claude, caddy) cache well.

## Design

Split the image into two:

1. **Base image** `ghcr.io/<owner>/blue-director-base` — OS packages,
   toolchain pins, users, and ALL dependencies baked (`.venv`,
   `port-keeper/.venv`, `blueclient/node_modules`, keeper venv), built
   from a checkout at base-release time. Published as its own release
   (`latest` + dated tag), refreshed only when toolchain/dependency
   pins change.
2. **Release image** `ghcr.io/<owner>/blue-director` — `FROM` the base,
   COPY the current source over `/opt/blue` (dockerignored
   `.venv`/`node_modules` survive the COPY), refresh deps only when
   lockfiles changed, rebuild the web bundle, install the release
   scripts. Source-only releases skip dependency installation entirely.

## Changes

### `docker/release/Dockerfile.base` (new)
Everything in the current Dockerfile through `./scripts/install`,
plus the `/data` symlink layer — minus the final `npm run build` and
the `docker/release/*.sh` installs (those track source and belong to
the release image). Saves sha256 digests of `uv.lock`,
`port-keeper/uv.lock`, `blueclient/package-lock.json` into
`/opt/base-locks/` for the release-side drift check.

### `docker/release/Dockerfile` (rewrite, thin)
- `ARG BASE_IMAGE=ghcr.io/joaduo/blue-director-base:latest` → `FROM`
  (default assumes the official owner; CI always passes the arg via
  `GITHUB_REPOSITORY_OWNER`, so the `blue-director-ci` test repo gets
  `ghcr.io/blue-director-ci/blue-director-base` automatically — local
  builds pass `BASE_IMAGE` explicitly).
- `COPY --chown=1000:1000 . /opt/blue`, `WORKDIR`, `chown`.
- Conditional dep refresh: compare the new lockfiles against
  `/opt/base-locks/`; run `uv sync` / `npm ci` only for ecosystems whose
  lockfile drifted (likely needs a `--deps-only`/skip flag or env guard
  in `scripts/install`, or inline the two `uv sync` + `npm ci` calls —
  implementer's choice, keep it idempotent).
- `cd blueclient && npm run build` (always — app code changed).
- Install `docker/release/{entrypoint,setup,provision,launch,sync,sudo-apply}.sh`
  onto PATH (cheap, tracks source).
- Keep `EXPOSE`/`VOLUME`/`ENTRYPOINT`/`CMD` and the `BLUE_REPO_*` stamp.

### `docker/release/push-release.sh` (renamed from `push_to_ghcr.sh`)
`git mv docker/release/push_to_ghcr.sh docker/release/push-release.sh`
— the old name described the mechanism, not the purpose. Keep the same
behavior by default (tag `vYYYYMMDD-HHMM`, push → release workflow) and
add a `--base` flag: tags `base-YYYYMMDD-HHMM` (UTC) instead — the
`base-` prefix deliberately does not match the release workflow's `v*`
trigger. Update all references (`docs/operations/release-image.md`,
any docs/AGENTS mentions of `push_to_ghcr.sh`).

### `.github/workflows/release-base-image.yml` (new)
Mirror `release-image.yml`: triggers on `push tags ["base-*"]` +
`workflow_dispatch`; same amd64/arm64 matrix (QEMU on arm64), per-arch
tags `<tag>-<arch>` + `latest-<arch>` on tag pushes, `manifest` job →
`ghcr.io/<owner>/blue-director-base:<tag>` + `:latest`. Build
`docker/release/Dockerfile.base`, `cache-from/to: type=gha,scope=base-<arch>`.

### `.github/workflows/release-image.yml`
Pass `BASE_IMAGE=ghcr.io/${{ github.repository_owner }}/blue-director-base:latest`
as a build-arg (workflow_dispatch could take an optional base-tag
input later — keep it simple first).

### `docker/release/stack.sh` + docs
- `stack.sh build` needs a way to point at a local/other base:
  `BASE_IMAGE` env or `--base-image` passthrough to `docker build`.
- `docs/operations/release-image.md`: document the two-image lifecycle —
  when to cut a base release (toolchain pin bumps, dependency refresh,
  base staleness), the `push-release.sh --base` flow, local base build
  (`docker build -f docker/release/Dockerfile.base`), and the
  `docker login ghcr.io` requirement for private-package pulls.

## Verification

- `bash -n` on modified shell scripts; `python3 -m py_compile scripts/blue`.
- Local: `docker build -f docker/release/Dockerfile.base -t blue-director-base:local .`,
  then `BASE_IMAGE=blue-director-base:local docker/release/stack.sh build`,
  then `scripts/e2e/release-e2e.sh fast`.
- Second release build with unchanged lockfiles should skip dep steps
  (verify via build log / layer cache).
- Workflow YAML sanity (actionlint if available).
- Once the `blue-director-ci` test repo + credentials exist (see the
  manual-setup plan), the whole lane can be exercised there: push a
  `base-*` tag → base workflow publishes
  `ghcr.io/blue-director-ci/blue-director-base`, then a `v*` tag →
  release workflow builds `FROM` it.

## Notes / risks

- Bootstrap: the first release build needs the base image published —
  run the base workflow (or build+push locally) once before the next
  `v*` tag.
- `.dockerignore` already excludes `.venv*` and `blueclient/node_modules`,
  so they survive the release COPY — confirm no other dep dirs are ignored.
- Base `latest` drifting is acceptable: release tags remain
  source-pinned; optionally stamp the resolved base digest as an image
  label/env for debugging.
- Multi-arch parity: base must ship amd64+arm64 like the release image.

