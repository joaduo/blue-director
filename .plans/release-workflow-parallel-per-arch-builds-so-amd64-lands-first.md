<!-- project: blue-director -->

Status: completed

# Release workflow: parallel per-arch builds so amd64 lands first

# Release workflow: parallel per-arch builds so amd64 lands first

## Goal

`docker/release` image builds in `.github/workflows/release-image.yml` currently build linux/amd64 + linux/arm64 in ONE buildx job — the arm64 leg runs under QEMU emulation on the amd64 runner and dominates the wall-clock time, so the amd64 image (what most deploy targets need) can't be pulled until the whole multi-arch build finishes.

Split into parallel per-arch jobs so the amd64 image reaches GHCR as early as possible.

## Design

- One workflow, parallel jobs:
  1. `build-amd64` — `docker buildx build --platform linux/amd64 --push` → tags `ghcr.io/<owner>/blue-director:<tag>-amd64` (and `latest-amd64` on the default path).
  2. `build-arm64` — same for `linux/arm64` → `:<tag>-arm64` / `latest-arm64`.
  3. `manifest` — `needs: [build-amd64, build-arm64]`, runs `docker buildx imagetools create -t ghcr.io/<owner>/blue-director:<tag> -t ...:latest <tag>-amd64 <tag>-arm64` to assemble the multi-arch manifest list exactly as today.
- Keep the existing triggers (push `v*`, `workflow_dispatch` with tag input) and tag computation unchanged.
- Result: an amd64 deploy can `docker pull --platform linux/amd64 …:<tag>` (or the `-amd64` tag) as soon as job 1 finishes; the combined `:<tag>`/`:latest` manifest appears when both legs are done — same end state as today.
- Per-arch jobs can run on `ubuntu-latest` with plain `docker/login-action` + `build-push-action` (single platform each — no QEMU needed for amd64; arm64 still emulates, that's inherent).
- Consider `docker/setup-qemu-action` only on the arm64 job if needed for the emulation; amd64 job doesn't need it.

## `latest` semantics

`latest` must always mean "the latest PUBLISHED release" — it moves only on `v*` tag pushes (the release path), never on `workflow_dispatch` test builds. With per-arch jobs: the `-amd64`/`-arm64` convenience tags can move on every build, but `:<tag>` + `:latest` manifest assembly applies `:latest` only when the event is a `v*` tag push; dispatch builds produce only their explicit tag (plus the per-arch tags). Today `latest` is already gated this way — preserve that invariant explicitly in the manifest job's tag logic.

## Release helper: `docker/release/push_to_ghcr.sh`

Add a minimal, human-readable script (same legibility bar as the new `install.sh`) that cuts a dated release:

- Generates tag `vYYYYMMDD-HHMM` (UTC or local — pick one, document it), `git tag`s the current HEAD and `git push`es the tag to the GitHub remote → triggers the `v*` workflow → publishes to GHCR.
- The GitHub remote name varies by checkout (`gh`, `origin`, `github`) — the script should auto-detect the remote whose URL contains `github.com`, or accept it as an optional arg; fail with a clear message if none found. It runs in the user's own checkout, NOT through secretary-tools.
- Optionally print the resulting image refs (`ghcr.io/<owner>/blue-director:<yyyymmdd-hhmm>` + `:latest`) when done.
- Keep it ~15 lines: `set -e`, date tag, remote detect, `git tag`, `git push`, echo. No functions, no traps.
- Docs: `docs/operations/release-image.md` — document the dated-tag flow as the quick release path alongside manual `v*` tags.

## Tests / verification

- YAML lint / actionlint if available; the workflow can't be fully e2e-tested without a dispatch — document manual verification: trigger `workflow_dispatch` and confirm the amd64 tag is pullable before the manifest job completes.
- `scripts/e2e/release-e2e.sh fast` unaffected (no runtime change).

## Docs

- `docs/operations/release-image.md` — note the per-arch tags and that `:<tag>` is the multi-arch manifest assembled after both legs; mention `-amd64`/`-arm64` tags for early/single-arch pulls.
