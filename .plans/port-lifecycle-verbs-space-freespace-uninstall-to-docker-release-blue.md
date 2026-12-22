<!-- project: blue-director -->

# Port lifecycle verbs (space, freespace, uninstall) to docker/release/blue

Status: done — verbs ported to `docker/release/blue` (ported from docker-release head `cbc1700`), e2e lane extended (48/48 pass), docs updated.

# Port lifecycle verbs (`space`, `freespace`, `uninstall`) to the release manager

Project: blue-director. Port the three disk/lifecycle verbs that were designed, implemented and e2e-tested in the docker-release testbed into the real end-user manager `docker/release/blue`.

## Source

- Reference implementation: `scripts/blue` in the **docker-release** repo, commit `b2e99ab` ("Add space/freespace/uninstall lifecycle verbs to the blue manager"), currently on its `main` ahead of `gh/main` and published to the canonical store as branch `lifecycle-verbs-freespace-uninstall-spac` (tag `session/devin-lifecycle-verbs-freespace-uninstall-spac-9b1533`). Read the docker-release checkout at `/Users/personal/projects/docker-release` — if its `main` has moved, port from its current head and note the sha in the commit message.
- The docker-release `test/e2e.sh` lanes already prove the semantics; this plan ports behavior, not tests verbatim.

## Target

`docker/release/blue` in blue-director — the single-file installer+manager reached via `docker/release/blue.sh`. Same bash-3.2 conventions, spec label (`blue.release.spec`), `--dir` handling, config file precedence (flags > env > `~/.config/blue-director/blue.conf` > defaults).

## Verbs to port

### `blue space`
Read-only disk report: managed image size, resolved state dir size (`du -sh`), container writable layer if present, `docker system df` summary. Compact aligned output.

### `blue freespace [--clear-user-data]`
Remove the managed image to reclaim disk.
- Refuse with guidance when a container exists ("run `blue down` first, or `blue uninstall`") — explicit over magic, matching the testbed decision.
- `--clear-user-data` additionally deletes the resolved state dir; print the exact dir being deleted. No prompt (consistent with `down`/`clean` elsewhere) but output must be explicit.
- Missing image = clean message, not an error. Idempotent.

### `blue uninstall [--clear-user-data]`
Full product removal, keeping user data by default:
- `docker rm -f` the container if present, `docker rmi` the image, remove the manager config (`~/.config/blue-director/blue.conf` — remove the file; remove `~/.config/blue-director/` only if nothing else lives there), and remove the `blue` binary from PATH **last** (the script deletes its own file — print final instructions before exiting).
- Handle the "run from a file not on PATH" case (`bash blue uninstall`, or the blue.sh temp download): still remove the PATH-installed copy if present; don't delete the file you're running from unless it IS the PATH copy.
- Final output must state: user data kept at `<resolved dir>`, and exactly which directory to delete by hand if they want it gone (since `blue` no longer exists to do it).
- `--clear-user-data` also deletes the state dir; final message confirms every removed path.
- Idempotent: re-running with nothing left = clean "already uninstalled" style message.

## Adaptation deltas vs the testbed

- Real defaults differ: image `ghcr.io/joaduo/blue-director:latest`, container `blue-director`, state dir `~/blue-director-data`, config `~/.config/blue-director/blue.conf`, publish `8080:5177`, env `prod`. The ported code must use the script's existing resolved variables (`NAME`, `IMAGE`, `DATA_DIR`, `CONFIG`, `BLUE_BINDIR`), never hardcode testbed values.
- `docker/release/blue` has verbs the testbed lacks (`update`, `doctor`, `version`, `setup`, `logs`, `stop`, `restart`) — keep them; add the new verbs to the dispatch `case` and the `--help` header.
- `--dir` must keep working with all three verbs via the existing `adopt_container_dir`/`container_data_dir` resolution.
- Check whether `blue.sh` or docs mention the verb list and update them.

## Tests

Extend `scripts/e2e/release-manager-e2e.sh` (the lane that `curl | bash`s `blue.sh`→`blue` into a temp HOME against the toy image) with the same coverage the testbed has: `space` output contains dir+image, `freespace` removes image but keeps dir, `freespace --clear-user-data` removes both, `uninstall` removes binary+container+image+config but keeps dir, `uninstall --clear-user-data` removes everything. Reuse its temp-HOME/temp-state-dir isolation — do not touch the developer's real `~/blue-director-data`.

## Docs

- `docs/operations/release-image.md` — document the new verbs wherever the manager command surface is described.
- `docker/release/blue` header comment (the `--help` text) — add the verbs.
- AGENTS.md only if it enumerates `blue` verbs (check §6 deployment modes).
- `docs/README.md` index only if a doc section is added/removed.

## Verify

- `bash -n docker/release/blue docker/release/blue.sh scripts/e2e/release-manager-e2e.sh`
- `scripts/e2e/release-manager-e2e.sh` full pass (needs host docker daemon + python3).
- Manual smoke on a scratch `--dir` if cheap: `blue space`, `blue freespace`, `blue uninstall --clear-user-data` against a throwaway HOME.

## Out of scope

- The testbed repo itself (already done).
- Any change to `blue.sh` bootstrap behavior.
- Merging the docker-release feature branch — this plan reads the code; the source repo merge is a separate repo-sync decision.

