<!-- project: blue-director -->

# Release image: all state under the blue user + optional passwordless sudo

# Release image: all state under the blue user + optional passwordless sudo

## Problem

The non-root work left service state under `/root` — Port Keeper config at `/root/.config/blue-director`, env homes at `/root/.local/share/blue-director/<env>`. Services running as the unprivileged `blue` user can't read or write there → keeper operations fail. The user wants ALL runtime state owned by `blue`, with root only for initial container setup.

## Goal

1. **Single unprivileged identity**: the `blue` user owns everything under `/data` — config, homes, ssh, git, tailscale, logs — and every service runs as `blue`. Root survives only in the entrypoint for first-boot chown/privilege drop (whatever the earlier non-root plan already built on — check whether that branch is merged into main first; if it isn't, this plan should be based on it via `branch_base`/chain).
2. **Optional passwordless sudo for `blue`**, toggled in `blue-setup`: some users need to `apt install`/build inside the container for their projects. Default OFF (secure); setup offers enable/disable, persisted in the lane state. When enabled, write a sudoers drop-in (`/etc/sudoers.d/blue` with `blue ALL=(ALL) NOPASSWD:ALL`, validated with `visudo -cf`); when disabled, remove it.

## Scope

- Audit every `/root`-anchored path in `docker/release/` (`provision.sh` CONF/HOME_DIR, `launch.sh`, `entrypoint.sh`, `setup.sh`, `stack.sh`, `users.yaml`/`BLUE_INNER_USERS` machinery, pkeeper registry/minter paths) and move runtime state under `/data` owned by `blue`. `/root` may keep only truly-root things (image-baked files under `/opt/blue` stay read-only anyway).
- Services/sidecars/agent sessions spawn as `blue`; `HOME`/`XDG_*`/config dirs must resolve inside `/data` for that user — check `blauncher` env propagation (`--home`, `HOME_DIR`) and `bsec`/keeper paths that assume `$HOME` or hardcode `/root`.
- `blue-setup`: new menu item (e.g. under an "advanced/container" section) — "allow blue passwordless sudo: on/off", persisted; apply/remove the sudoers drop-in immediately and survive restarts (provision re-applies from lane state on boot).
- Docs: `docs/operations/release-image.md` — document the single-user model, where state lives, and the sudo option + its risk note.

## Tests

- `scripts/e2e/release-e2e.sh fast` (and live lane if feasible) — services must come up fully as `blue` with keeper writes working.
- Unit/integration coverage for the sudo toggle if the repo has a pattern for setup.sh steps.

## Constraints

- Keep multi-user mode (`BLUE_INNER_USERS`) working — inner users still get their own accounts; `blue` is the service identity.
- No secrets or keys in the image; sudoers drop-in must be minimal and validated.

## Status: DONE

- `/root` audit — already satisfied by the merged non-root plan
  (`release-image-run-in-container-services-as-non-root`): all service
  state lives on `/data` owned by `blue`; `/root` keeps only symlinks
  into `/data` for `docker exec` ergonomics + root's own PATH entry.
  `blauncher` keys off `$HOME` (the service home after the setpriv
  drop); reused docker-single machinery honors `DS_SVC_USER/HOME`.
- Sudo toggle implemented: new `docker/release/sudo-apply.sh`
  (root-only reconcile of `/etc/sudoers.d/blue` from `RELEASE_SUDO` in
  the lane file, `visudo -cf` validated, `BLUE_SUDO` env override);
  `provision.sh` re-applies on boot; `setup.sh` gains a `sudo` menu
  step — the root caller stays as a wrapper and reconciles on exit, so
  the service account never gets a path to root (apply immediately via
  the wrapper; disabling also works inline through `sudo -n` when sudo
  is already on); `--check` reports it. Lane key is setup-managed so
  provision's lane-env rewrite carries it over — survives
  `docker restart`/`docker rm`.
- Verified: image `build` clean (needed a dangling-layer prune first —
  daemon disk was full), `release-e2e.sh fast` PASS on the fresh image
  (toggle on → drop-in 440 root:root → `sudo -n` as blue → persists
  across `docker restart` → off removes it), `stack.sh smoke` gained a
  drop-in-vs-lane-state consistency check, in-container unit runs of
  `sudo-apply.sh` covered on/off/idempotent/env-override/multi-lane/
  non-root rejection, `bash -n` on all touched scripts.
