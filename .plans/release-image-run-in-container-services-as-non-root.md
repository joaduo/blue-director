<!-- project: blue-director -->

# Release image: run in-container services as non-root

# Release image: non-root service user

**Status: DONE** — implemented + verified (`stack.sh build`, clean-boot
`stack.sh smoke`, `scripts/e2e/release-e2e.sh fast` all green on the
final image).

Deviations from the sketch: `blue` is uid **1000** (the usual first
Linux uid — host bind ownership maps cleanly) with home
`/var/lib/blue` (`/home` is a symlink into `/data/homes` — a service
home must not live on the state volume). `git` stays a separate uid
1001 — the store sshd itself runs unprivileged as `git` (persistent
host keys under `/data/etc-blue/sshd`, `UsePAM no`/`StrictModes no`
drop-ins). Root keeps PID1 fixups + `blue-provision` only; services
drop via `setpriv --init-groups` with explicit HOME/USER/LOGNAME.
`BLUE_SVC_USER` (default `blue`) is the rollback/config knob; a
provision-time migration renames seeded `agent_users.root` →
`agent_users.blue` on pre-nonroot volumes, and `/data` subtrees are
re-owned every boot.

## Goal

Stop running the whole stack as root inside the release container. Infra services (director, sidecars, secagent, Port Keeper, gitserver/sshd, Caddy, tailscaled) run under a dedicated unprivileged account; agent sessions keep their existing per-user model.

## Current state

- `docker/release/entrypoint.sh` is PID1 as root; `provision.sh` + `launch.sh` (`blauncher`) run everything as root.
- All state paths anchor on root: `/root/.config/blue-director` → `/data/config`, `/root/.local/share/blue-director` → `/data/home`, `/root/.ssh` → `/data/ssh`, `/srv/git` → `/data/git`, `/etc/blue` → `/data/etc-blue`, `/var/lib/tailscale` → `/data/tailscale`, logs → `/data/logs`.
- Single-user mode registers `agent_users.root` as the dispatch self-user — sessions spawn as root.
- Multi-user mode (`BLUE_INNER_USERS=multi`, `users.yaml` seed) already provisions real OS accounts via `bsec user add` + sudoers + libexec wrappers — that machinery is the precedent to reuse.
- No DinD, no privileged sysctl needs identified; sshd binds 8011 (>1024); tailscaled runs userspace networking.

## Strategy

**One `blue` service account** for all infra services in single-user mode (not per-service users — YAGNI; multi mode already isolates agent users). entrypoint stays root only for boot fixups, then drops privileges for the service tree.

## Changes

1. **Image (`Dockerfile`)** — `useradd` a `blue` system user with `/bin/bash` (screen windows need a shell), home `/home/blue`. Pre-create the /data subdirs owned by `blue` so fresh named volumes inherit correct ownership.
2. **Path migration** — the root-anchored symlinks move to the service user's home: `/home/blue/.config` → `/data/config`, `/home/blue/.local/share/blue-director` → `/data/home`, etc. Parameterize `CONF`, `HOME_DIR`, `PKCONF`, ssh paths in `provision.sh`, `launch.sh`, `entrypoint.sh`, `stack.sh dev-sync` and `blauncher` defaults behind a `SVC_HOME`/`SVC_USER` (default keeps today's root layout for dev host use — release opts in). `/root/.local/bin` tool links (pkeeper, bsec, blue) need `blue`-reachable equivalents on PATH.
3. **entrypoint.sh** — keep root PID1 for fixups only: one-time `chown -R blue:blue /data` on existing volumes (fresh volumes already correct from image ownership), sshd host-key perms if needed; then `exec setpriv --reuid blue --regid blue --clear-groups blue-launch …` (or `su -s /bin/bash blue -c`). SIGTERM trap must still reach the service tree — verify setpriv'd children get the signal or re-exec a supervisor that forwards it.
4. **gitserver/sshd** — sshd on 8011 runs fine unprivileged with host keys under `/data/ssh`; check `provision.sh`'s `chown -R git:git /srv/git` and any `git` user assumptions — either keep a `git` user for repo writes or fold ownership to `blue`. `/data/etc-blue` authorized_keys enrollment stays `blue`-writable.
5. **Port Keeper** — vault/master_key under `/data/config`; verify file modes still satisfy the keeper's checks as non-root.
6. **Agent sessions (single mode)** — `agent_users.root` self-user becomes the `blue` account (or a renamed entry); CLIs' credentials/config live under the service home — verify `install_libexec`/`install_claude_binary` paths. Multi mode unchanged (already per-user + sudo).
7. **Caddy (plan 1)** — runs as `blue`; port 5177 needs no privilege.
8. **tailscaled** — userspace mode, state `/data/tailscale`; fine unprivileged, verify it doesn't try to write /var/lib or need NET_ADMIN (it doesn't in userspace mode).
9. **Misc** — `~/.cache` pidfiles/run dirs must be per-user writable; screen socket dirs; `docker exec` ops scripts (`blue-setup`, `blue-provision`) must work when invoked as root AND as blue (they'll still run as root via exec — fine, they write /data which is blue-owned; check for root-only assumptions).

## Open questions to settle during implementation

- Existing named volumes: root-entrypoint chown-on-boot (simple, one-time cost) vs documented manual `docker run --rm -v … chown` migration. Recommend the former.
- Whether sshd should keep a dedicated `git` user or fold into `blue`.
- Whether `agent_users.root` gets renamed (`agent_users.blue`) — affects dispatch code that special-cases "root".

## Docs

- `docs/operations/release-image.md` — security model section (non-root services, what still runs as root: PID1 fixups only).
- `docs/operations/deployment-modes.md` + `docker-single-testbed.md` — if the user strategy becomes configurable per env.
- `docs/config.example.yaml`/`agent_config.example.yaml` — only if new config keys land.

## Verification

- `scripts/e2e/release-e2e.sh fast` + the `live` lane — auth, project_create, dispatch, git clone over the in-container sshd.
- `docker exec <c> ps aux` — no service processes as root.
- Fresh-volume boot AND existing-volume boot (chown migration path).
- Multi-user lane (`BLUE_INNER_USERS=multi`) still provisions accounts correctly.
- Rollback: env var/flag keeps the root layout; no data migration needed since /data contents are user-agnostic.
