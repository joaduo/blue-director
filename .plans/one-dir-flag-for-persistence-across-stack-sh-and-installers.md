<!-- project: blue-director -->

# One --dir flag for persistence across stack.sh and installers

## Status: done

- `docker/release/stack.sh --dir DIR` — sets `VOLUME=DIR`,
  `NO_MOUNTS=1`, `DIR_MODE`; canonicalizes to an absolute host path +
  `mkdir -p` in `build_mount_args` (a relative `-v` source would
  silently become a named volume). Refuses to combine with
  `--volume`/`--no-volume`/`--state-dir`/`--config-dir`/`--no-mounts`
  (clear `die` — `--dir` IS the mount decision). `--help` range fixed
  to print the whole header (it previously truncated at `reload`);
  `clean`/`status` report the host dir instead of trying to
  `docker volume rm` a path.
- `docker/release/install-full.sh` — `--dir DIR`/`--dir=DIR`, plus a
  second positional (`bash install-full.sh IMAGE DIR`); `DATA_DIR` env
  stays. Same abs-path pinning. Keeps its name — a `blue.sh` rename
  was considered and rejected: docs/tests/AGENTS all reference
  `install-full.sh` and the `curl | bash` one-liner already resolves.
- `docker/release/install.sh` — unchanged surface (14 lines, still
  ≤15): one comment maps `DATA_DIR` to `--dir`; same abs-path pin.
- Docs — `docs/operations/release-image.md`: `--dir` is the documented
  persistence knob in the quickstart and *Ports and volumes*;
  `docs/operations/deployment-modes.md` notes stack.sh flags forward
  verbatim after the `blue` verb.
- `scripts/blue` untouched — `--dir` isn't a shim flag; `blue up
  --mode release --dir /path` forwards verbatim.
- Tests — `tests/test_lane_env.py`: `TestStackShDir` (single `-v`
  bind, relative-path pinning, conflict matrix, missing value) +
  install-full `--dir`/positional coverage. Verified: `bash -n` clean,
  `test_lane_env` 20/20, `test_blue` 43/43. `release-e2e.sh fast` NOT
  run — no docker daemon on this machine (client only).

## Goal

The single-directory persistence layout (everything under one host dir mounted at `/data`) should be drivable by ONE obvious flag everywhere — no need to know the `--volume` + `--no-mounts` combo or the split `--state-dir`/`--config-dir` knobs.

- `stack.sh --dir <path>` → runs the container with `-v <path>:/data` and NO split binds (equivalent to today's `--volume <path> --no-mounts`, but as the documented, obvious interface). Fresh dir = clean install; existing dir = full state reuse (secrets, tailnet, repos, homes).
- Keep `--state-dir`/`--config-dir`/`--no-mounts` working for dev/internal use, but `--dir` becomes the documented path in `stack.sh --help` and docs. `--dir` and the split-mount flags should be mutually exclusive with a clear error.
- `install-full.sh` (the bootstrap users download — consider renaming it `blue.sh` so the curl|bash story is `curl …/blue.sh | bash` or `bash blue.sh`) accepts the same `--dir <path>` / positional dir option with the same default (`~/blue-director-data`).
- `install.sh` (minimal auditable) keeps its `DATA_DIR` override — document that the env var and the `--dir` flag are the same knob.

## Scope

- `docker/release/stack.sh`: add `--dir DIR` — sets `VOLUME=DIR`, `NO_MOUNTS=1`, marks dir-mode; conflict-check against `--state-dir`/`--config-dir`/`--volume`/`--no-mounts` combos that would be ambiguous.
- `docker/release/install-full.sh`: accept `--dir DIR` (and/or first positional arg = image stays as today — decide cleanly: image is currently `$1`; keep image as `$1` and dir as `--dir`/`$2` or env, document it).
- Rename decision: if renaming install-full.sh → `blue.sh`, keep a symlink or note in docs; the curl|bash one-liner in docs/README must point at the final name.
- Docs: `docs/operations/release-image.md` — document `--dir` as THE way to choose persistence location for both stack.sh and the installers; upgrade/backup section already covers the single dir — align wording.
- Tests: extend `tests/test_lane_env.py`-style fake-docker coverage: `--dir` produces exactly `-v <dir>:/data` and no state/config binds; conflict flags error out.

## Constraints

- No behavior change for existing flags; `--dir` is sugar over the current single-dir path.
- `scripts/e2e/release-e2e.sh fast` must still pass.
