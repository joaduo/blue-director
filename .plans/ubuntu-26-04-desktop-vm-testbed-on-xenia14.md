<!-- project: blue-director -->

# Ubuntu 26.04 Desktop VM testbed on xenia14

## Status: done

Built and verified 2026-12-24. VM `ubuntu-blue-test` on xenia14
(4 vCPU / 8 GiB / 80 GiB VDI / EFI / NAT, SSH forward
`127.0.0.1:22222→22` via `~/.ssh/ubuntu-blue-test_ed25519`), installed
unattended from `ubuntu-26.04.1-desktop-amd64.iso` (SHA256 verified)
with a custom cloud-init user-data (`/home/xpg/ubt-unattended/`),
serial console at `serial.log` in the VM dir.

Snapshot chain:
- `ubuntu-2604-desktop-base` — upgraded desktop, key-only SSH, guest
  utils, NOPASSWD sudo for `blue`
- `ubuntu-2604-desktop-docker` — + distro `docker.io` 29.1.3 +
  `docker-compose-v2` (matches `setup_linux_dev_env.sh`), hello-world
  verified
- `blue-host-single-smoke` — `vmsmoke` env up (director :8001 health
  ok, secagent :8002, client :8003, API auth-gated)
- `blue-host-multi-smoke` — `vsmulti` env up with `secretary` +
  `worker` agent users; echo-acp spawned per-uid through the
  sudoers-pinned `devin-acp` wrapper; shared source store at
  `/var/lib/blue-director/src` (group `blueagents`); launcher pinned
  `blue-agent/.python-version` to `/usr/bin/python3.14` itself;
  `/projects/provision` cloned the worker `sandbox` checkout as
  `worker` with agent-skel + safe.directory

Gaps found during the runs (worth follow-up on main):
- Fresh installs have nothing seeding `master_key:` into
  `~/.config/port-keeper/port_keeper.yaml` — the launcher's vendored
  `pkeeper` shim can't mint identities without it
  (`docs/operations/host-multi-testbed.md` already documents it).
- `blauncher --echo` appends `--echo` to `python -m bluedirector serve`
  via `win_backend_flag`, but `serve` has no such option — echo must be
  configured via `agent.secretary.agent: echo` (as e2e does). Latent
  on public main.
- Serial UART file mode needs `file,<path>` (comma) on VBox 7.2.6;
  colon/space forms fail VERR_FILE_NOT_FOUND.
- Cloud-init's `50-cloud-init.conf` sshd dropin re-enables password
  auth and wins by first-match — a lower-numbered dropin is required
  to disable it.

## Goal

Create a resettable VirtualBox Ubuntu Desktop 26.04 LTS guest on the XPG
host (`xenia14`) for testing Blue Director `host-single` and `host-multi`
deployments, including Docker inside the guest. The VM must be easy to
revert to a known-good snapshot before each test run.

This phase is manual/semi-manual setup only. Tailscale inside the guest
and full automation are explicitly out of scope for now.

## Access and safety

- Reach the host with `ssh -o BatchMode=yes xpg@xenia14.tigon-arcturus.ts.net`.
  Read `/Users/xpg/projects/xpg-admin/.devin/rules/xpg-xenia14-ubuntu.md`
  for host facts and `/Users/xpg/projects/xpg-admin/.devin/rules/virtualbox-win7-vm.md`
  for VirtualBox/Win7 cautions before touching anything.
- Use `sudo -n` on the host; run long installs under `tmux`/`nohup` because
  Wi-Fi SSH sessions can drop.
- Never reboot or power off `xenia14`; it is also the VirtualBox host for
  the Win7 VM. Do not touch the Win7 VM or the `xpg` account's existing
  docker-release install.
- Guest access for this phase is only `xenia14 -> guest` SSH through a
  VirtualBox NAT port forward bound to localhost on the host.

## VM definition

- Name: `ubuntu-blue-test` (adjust if `VBoxManage list vms` shows a conflict).
- Guest OS: Ubuntu Desktop 26.04 LTS amd64 (use the 26.04.1 point-release
  ISO if that is what Ubuntu currently publishes; verify the SHA256).
- Resources: 4 vCPU, 8192 MiB RAM, 128 MiB video RAM, EFI firmware.
- Disk: 80 GiB VDI under `/home/xpg/VirtualBox/ubuntu-blue-test/` — the same
  VirtualBox home area as the Win7 VM, but a fresh VM/disk. Do not clone or
  copy the Win7 VM or its disk image.
- Network: NAT with SSH forwarded to a free localhost port on `xenia14`
  (prefer `127.0.0.1:22222` unless occupied; verify before use). The guest
  gets outbound internet through NAT for apt/Docker.
- Optional but useful: enable VRDE bound to `127.0.0.1` for the desktop
  installer if the host has no usable graphical session; reach it through
  an SSH tunnel from the Mac.

## Steps

1. **Preflight on xenia14**
   - `VBoxManage --version`, `VBoxManage list vms`, `df -h /home/xpg`,
     `free -h`, `nproc`.
   - Confirm enough disk/RAM headroom while the Win7 VM may be running,
     no VM name conflict, and a free localhost port for the SSH forward.

2. **Create the VM**
   - Download the Ubuntu Desktop 26.04 LTS amd64 ISO to the VM directory
     and verify its checksum.
   - Create/register `ubuntu-blue-test` with `VBoxManage`, attach the
     80 GiB VDI and the ISO, configure the NAT SSH forward, EFI, VRDE
     on `127.0.0.1`, and start the installer.
   - Install Ubuntu Desktop with a dedicated local user (proposed: `blue`)
     and a temporary password supplied interactively; do not write
     credentials into this plan, the repo, or command history. Enable
     OpenSSH Server during or right after install.

3. **Base guest hardening**
   - `sudo apt update && sudo apt upgrade -y`.
   - Install `openssh-server`, `virtualbox-guest-utils`, and
     `virtualbox-guest-x11` (the X11 package only if the desktop session
     needs it).
   - Generate a dedicated key on `xenia14` for host-to-guest SSH (for
     example `/home/xpg/.ssh/ubuntu-blue-test_ed25519`) and authorize only
     that public key for the guest user. After key login works, disable
     password authentication for SSH.
   - Verify `ssh -p <forwarded-port> blue@127.0.0.1` from `xenia14` and
     outbound HTTPS from the guest.

4. **Snapshots**
   - Power off the guest, then take `ubuntu-2604-desktop-base` as the clean
     Ubuntu Desktop snapshot.
   - Install Docker Engine plus the Compose plugin using the distro or
     Docker's official apt repository, add the guest user to the `docker`
     group, and verify `docker run --rm hello-world`.
   - Power off and take `ubuntu-2604-desktop-docker` as the golden test
     snapshot. This is the snapshot to restore before Blue Director test
     runs.

5. **Blue Director smoke inside the guest**
   - Restore `ubuntu-2604-desktop-docker`, boot, and SSH in from `xenia14`.
   - Clone the public `blue-director` repo into the guest (no gitserver or
     secrets required for the smoke lane), run
     `scripts/setup/setup_linux_dev_env.sh --yes`, then `scripts/install`.
   - For `host-single`: seed an env with `bsec init --env <env>
     --single-user`, then bring it up with the echo backend
     (`bdocker -e <env> --single-user up --echo`) and verify status/health.
   - Revert to `ubuntu-2604-desktop-docker`, then for `host-multi`: create
     the needed agent OS users with `bsec user add` (secagent + worker
     account per `docs/reference/devin-acp-second-user.md` and
     `docs/agent_config.example.yaml`), configure
     `agent.secretary.user` / `agent_users`, and bring the env up with
     `bdocker -e <env> --multi-user up --echo`. Verify `bsec user list`,
     `bsec user doctor`, director health, and that spawned session
     processes run as the agent uids.
   - After each mode test, power off and either keep a labeled result
     snapshot (`blue-host-single-smoke`, `blue-host-multi-smoke`) or
     discard the run by restoring the golden snapshot.

## Verification

- `VBoxManage list vms` shows `ubuntu-blue-test`; snapshots exist for the
  clean base and the Docker golden image.
- From `xenia14`, SSH to the guest through the forwarded localhost port
  works with key auth only.
- The guest completes `apt upgrade`, runs `docker run --rm hello-world`,
  and has outbound internet.
- Inside the guest, `host-single` and `host-multi` echo smokes boot far
  enough to prove the deployment mode works; no real agent credentials
  or secrets are required for this phase.
- The Win7 VM and the host's existing services remain untouched.

## Documentation impact

No blue-director repo documentation changes are expected for this ops
task. If a reusable runbook is wanted later, keep machine-specific access
details in `xpg-admin` rather than the public blue-director docs.

## Notes / risks

- Desktop install may need a graphical console; use VRDE over an SSH
  tunnel if `xenia14` has no desktop session.
- VirtualBox snapshots are the reset mechanism: always power off before
  `snapshot restore`, and never restore while the Win7 VM depends on host
  stability.
- Docker inside the VM is for guest-local tests only; it does not give
  the VM access to the host's Docker daemon.

