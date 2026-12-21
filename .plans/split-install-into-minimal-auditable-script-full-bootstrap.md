<!-- project: blue-director -->

# Split install into minimal auditable script + full bootstrap

## Status: done

- `docker/release/install.sh` — now 12 lines: shebang, one comment,
  `set -e`, three `VAR=${VAR:-default}` overrides, `mkdir -p`,
  `docker run` with the single `-v $DATA_DIR:/data` bind on the pinned
  `ghcr.io/joaduo/blue-director:latest`, `docker exec -it blue-setup`.
- `docker/release/install-full.sh` — the guided bootstrap (docker +
  daemon checks, `GIT_PUBLISH`/`BLUE_ENV`/`EXTRA_ENV`, health wait,
  then `blue-setup`); the `curl | bash` one-liner points at it.
- Verified the image name — the workflow publishes
  `ghcr.io/${GITHUB_REPOSITORY_OWNER}/blue-director`; owner is
  `joaduo` and `docker manifest inspect` confirms the public
  multi-arch `:latest` exists.
- `tests/test_lane_env.py` — `FakeDocker` helper + `TestInstallSh`
  (three-command argv, image pin, size pin) and `TestInstallFullSh`
  (run argv, `DATA_DIR`/`NAME` overrides, EXTRA_ENV).
- Docs — `docs/operations/release-image.md` quickstart rewritten for
  the three paths; README gained a "Docker install" section; real
  `joaduo` image name filled in where user-facing.
- Verified: `bash -n` clean, `tests.test_lane_env` 14/14, real boot
  via install.sh (local image tagged as the GHCR ref — health + web
  client + single-dir layout all green), `release-e2e.sh fast` PASS.

## Context

Follow-up to the simplified install work (same area, `docker/release/install.sh`). The current script is ~27 lines — better than before but still more than the user wants to audit. The user wants TWO artifacts with different audiences:

1. **The auditable path** — a script so small its entire logic is three commands a human can verify at a glance:
   - `mkdir -p <data dir>`
   - `docker run -d … -v <data dir>:/data <image>`
   - `docker exec -it <name> blue-setup`
  
   Reading it should take seconds; every line should be a command a human would type.
2. **The convenience path** — a fuller bootstrap (the curl|bash installer) that does hand-holding: check docker exists, maybe detect the distro / offer to install docker, nicer output. The user accepts this one won't be read line-by-line — it's for people who want features, not audit.

## Requirements

- **Hardcode the real image reference**: GHCR owner is `joabuo` (all lowercase), repo `blue-director` → `ghcr.io/joabuo/blue-director:latest`. The repo and the GHCR package are both PUBLIC — no auth anywhere. Verify the exact image name the workflow publishes (check `.github/workflows/release-image.yml` metadata/image-name) and use that.
- `install.sh` (minimal): shebang + `set -e` + the three commands above + at most a couple of `VAR=${VAR:-default}` overrides (data dir, container name, publish port) and a one-line comment header. Target ≤12 lines total. No functions, no checks, no traps — if docker is missing, `docker run` fails with Docker's own error.
- `install-full.sh` (bootstrap): the current install.sh logic can move here — docker check, single-dir setup, EXTRA_ENV passthrough, helpful final output. This is the script the curl|bash one-liner points at.
- Docs (`docs/operations/release-image.md`, README): present the minimal script as THE install path ("read it in 10 seconds"), the raw three commands as the fully-manual option, and install-full.sh/curl|bash as the convenience option.
- Keep whatever the previous install plan already landed working: single `/data` dir, EXTRA_ENV, lane-env preservation.

## Tests

- `bash -n` both scripts; extend the fake-docker argv test to cover the minimal script's `docker run` line.
- `scripts/e2e/release-e2e.sh fast` still passes.

## Constraints

- Commit on the existing branch for this work (the install-simplify branch) — same branch, don't open a new one.
