<!-- project: blue-director -->

# Simplify release install: one directory, one readable script

## Status: done

- `docker/release/install.sh` rewritten — `mkdir -p` + one
  `docker run` with a single `DATA_DIR` (default
  `~/blue-director-data`) bound at `/data`; `VAR=${VAR:-default}`
  overrides (`IMAGE`/`NAME`/`PUBLISH`/`DATA_DIR`/`GIT_PUBLISH`/
  `BLUE_ENV`/`EXTRA_ENV`), no pre-checks, no functions.
- `docker/release/provision.sh` — `/data` itself is re-owned so the
  service account traverses foreign-uid binds; `config/`, `ssh/`,
  `tailscale/` kept 0700 (previously only the host script chmod'd
  them); verified in-container: perms land correctly on re-provision.
- `tests/test_lane_env.py` — `TestInstallSh` asserts the `docker run`
  argv (single `-v DATA_DIR:/data`, publish, name, `BLUE_ENV`) +
  `DATA_DIR`/`NAME` overrides; EXTRA_ENV tests kept.
- `docs/operations/release-image.md` — Quickstart rewritten around
  download-audit-run + curl|bash + the manual two commands; ports/
  volumes section now describes the single dir (stack.sh split layout
  kept as the dev variant); upgrade/backup + a split-layout migration
  recipe.
- Verified: `bash -n` clean, `tests.test_lane_env` 11/11,
  `release-e2e.sh fast` PASS, real boot via install.sh against the
  local image (health + web client up; single host dir holds the whole
  state tree).
- Deferred: `install-full.sh` bootstrap (out of scope per plan).

## Goal

Installing Blue Director on a new machine must be auditable by a non-expert: download one short script, read it, run it. No cryptic multi-command setup, no maze of bind mounts. Target experience:

```
curl -fsSL <url>/install.sh -o install.sh   # or just copy the file
bash install.sh
```

…and the script itself should read like commands a human would type — no dense bash, minimal functions, every step visible.

## Current state

`docker/release/install.sh` is already a wrapper but still: creates 8 bind-mount dirs across two bases (`~/.local/share/blue-director`, `~/.config/blue-director`), mounts each separately plus a named `/data` volume, and relies on a second interactive command (`docker exec -it … blue-setup`) for secrets/tailscale. It works but is not obviously simple to audit.

## Proposed design

- **One host directory holds everything.** Default e.g. `~/blue-director-data` (overridable). The container mounts it as `/data`; the entrypoint/provision already does `mkdir -p /data/{config,home,ssh,git,etc-blue,tailscale,homes,logs}` (`docker/release/provision.sh`), so subdirs are created inside the container — the host script only needs `mkdir -p` on the one dir. Verify nothing depends on the current split (config bind vs /data volume semantics, permissions 0700 dirs, BLUE_RELEASE_*_DIR overrides) and adjust provision/entrypoint if the single-dir layout requires it.
- **install.sh becomes the minimal manual path — essentially two commands.** The user's audit-first variant is literally:

  ```sh
  mkdir -p ~/blue-director-data
  docker run -d --name blue-director -p 8080:5177 \
    -v ~/blue-director-data:/data ghcr.io/<org>/blue-director:latest
  ```

  No docker pre-check (a missing daemon fails `docker run` with a clear error anyway), no `docker pull` line needed (`run` pulls implicitly), no functions or traps. The script adds only: `set -e`, the data-dir override, the container-name/publish overrides as plain `VAR=${VAR:-default}` lines, an optional `EXTRA_ENV` passthrough, and a final `echo`/`cat` printing the follow-up commands (`docker exec -it blue-director blue-setup`, `docker logs -f`). Target ≤15 lines total including comments. If the container already exists, `docker run` fails with Docker's own clear error — no custom guard needed.
- **Optional fuller bootstrap — separate file, not the default.** A second script (`install-full.sh` or similar) MAY exist later for users who want hand-holding: check docker presence, detect the distro and offer to install it, etc. Keep it clearly secondary in docs; do not let it leak complexity into install.sh. (Can be deferred — only if trivial.)
- **curl|bash delivery is the primary flow** — the repo is PUBLIC and the GHCR image is PUBLIC too, so neither `curl` nor `docker pull` needs auth. Document the one-liner `curl -fsSL https://raw.githubusercontent.com/<org>/<repo>/main/docker/release/install.sh | bash` (real org/repo filled in) in `docs/operations/release-image.md` and the README as the main install path; keep "download the file, audit it, run it" as the recommended careful variant — and in the docs show the raw two commands above as the fully-manual option.
- Keep `EXTRA_ENV` passthrough working (just added).

## Out of scope

- Changing what blue-setup does (secrets, tailscale auth stay interactive inside the container).
- Multi-arch image build/publish (already exists).
- Uninstall script (nice-to-have; only if trivial).

## Tests

- `bash -n` + shellcheck if available; extend `tests/test_lane_env.py`-style coverage or add a test asserting install.sh emits the expected `docker run` argv against a fake docker (same pattern as the EXTRA_ENV test).
- `scripts/e2e/release-e2e.sh fast` still passes; if feasible, a smoke that runs install.sh against a fake `docker` binary end-to-end.

## Docs

- Rewrite the install section of `docs/operations/release-image.md` around the two-command flow; update `install.sh` header comment to match the new reality; check README/docs that reference the old multi-dir layout.
