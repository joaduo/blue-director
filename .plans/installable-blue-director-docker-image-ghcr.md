<!-- project: blue-director -->

# Installable Blue Director Docker image (GHCR)

# Installable Blue Director Docker image

## Goal
Ship Blue Director as a pull-and-run container image published to GHCR (`ghcr.io/<owner>/blue-director`), so installing is: `docker run` + open the web client + enter credentials. Multi-user capable. Everything under the Blue Director name.

## Current state (what exists today)
- `docker/docker-single/` — fat-container testbed: one Ubuntu 24.04 container that IS a Linux host; the whole host-single/host-multi stack boots inside via `bdocker -e <env>` (`agent.env_mode: docker-single`). Has an `inner_users: multi` lane (`provision-multi.sh`) for host-multi coverage. **But it is a sandbox**: echo ACP secretary, no secrets, checkout bind-mounted, `NO_AUTH` gates, no DinD.
- `docker/director/`, `docker/agent/`, `docker/gitserver/`, `docker/worker-guard/` — the docker-multi per-service images; hybrid mode (voice/web/keeper/STT stay host processes), not a single pull-and-run artifact.
- Secrets path already exists: Port Keeper vault + the director's `/secrets` endpoints + Blue Client's Credentials settings section (`agent.secretary.secrets` allowlist in `docs/agent_config.example.yaml`). Writes are audited; targets like `blue-agent` carry `DEVIN_API_KEY`.

## Proposed shape
A new distributable image — call it `docker/release/` (or productize `docker-single`): one fat container that IS the whole install. In-image services:

- **director** (`bluedirector`) — the secretary brain + tool surface
- **secagent / blue-agent sidecar** — hosts the secretary's own sessions
- **workers** — dispatched agents as internal users/processes (`inner_users: multi` lane)
- **Port Keeper** — file-mode vault inside the container (the secrets store)
- **gitserver** — in-container sshd + git-serve; bare repos on a **mounted volume** (host dir → `/srv/git`)
- **Blue Client** — web UI build served from the container
- **Tailscale** — installed in-image; joined during setup (`/dev/net/tun` required)
- **Groq STT** — not a service; just `GROQ_API_KEY` for speech-to-text. TTS is client-side. The legacy voice server is deprecated and excluded.

With:
- Multi-user support via the existing `inner_users: multi` provisioning.
- Persistent state on a mounted volume (home dir: conversations, config, keeper file vault, gitserver repos).
- Agents bundled: `devin-acp`, `claude-acp`, `echo-acp` — CLIs installed at build time where possible.

## First-run setup — CLI script inside the container
Decision: **command-line setup script**, not a web wizard — every vendor setup is CLI-native and piping tokens into Port Keeper is trivial from a script. Flow:

1. `docker run` boots the stack with an empty vault.
2. User runs the in-image setup script (e.g. `docker exec` or the image's default command):
   - **Devin** — run the Devin CLI auth flow, capture the token.
   - **Claude** — `claude setup-token` (the supported headless path; no macOS keychain exists in Linux).
   - **Tailscale** — run `tailscale up`, print the auth URL for the user to open.
   - **Secrets** — write each token into the Port Keeper vault (file-mode) under the right role, same vault the `/secrets` endpoints and Credentials UI use — one secrets path for the whole system. `GROQ_API_KEY` for STT is collected the same way.
3. No secrets in image layers, env vars, or compose files.

## Status — in progress

Design decisions taken (design pass resolved):
- **Layout**: new `docker/release/` (docker-single stays the sandbox).
  Repo baked at `/opt/blue`; NOT a bind mount.
- **Ports**: publish 5177 (web client, `vite preview` bundle), optional
  8011 (gitserver sshd) + 8766 (director). Keeper :3000 never published.
- **Volume**: single `/data` — symlinks for `/root/.config`,
  `~/.local/share/blue-secretary`, `~/.ssh`, `/srv/git`, `/etc/blue`,
  `/var/lib/tailscale`, `/home`, `~/.cache/blue-secretary/logs`.
  `/root/.cache` pidfiles deliberately stay container-local.
- **Auth**: REAL keeper auth (no NO_AUTH) — `master_key:` seeded into
  `port_keeper.yaml`; human logins via `client set` vault entries.
- **Secretary default**: `agent: echo` (zero-credential boot); blue-setup
  switches to devin/claude.
- **Tailscale**: userspace-networking — no /dev/net/tun required.
- **Multi-user**: `BLUE_INNER_USERS=multi` reuses provision-multi.sh.
- **Open Q1**: single image only (per-service docker-multi images stay
  as they are; out of scope).
- **Open Q2**: both arches handled (node/tailscale/devin all arch-aware).

## Work items
1. ~~**Design pass**~~ — done (decisions above).
2. ~~**Dockerfile + entrypoint**~~ — `docker/release/Dockerfile` +
   `entrypoint.sh` + `provision.sh` + `launch.sh`.
3. ~~**Setup script**~~ — `docker/release/setup.sh` (`blue-setup`):
   admin client, devin/claude tokens, tailscale up + serve publish,
   groq/github secrets, secretary agent switch; `--dry-run`, `--only`.
4. ~~**GHCR publish**~~ — `.github/workflows/release-image.yml`
   (tag `v*` / dispatch → ghcr multi-arch amd64+arm64) + documented
   manual build/push in the ops doc.
5. ~~**Docs**~~ — `docs/operations/release-image.md`; index updated
   (`docs/README.md`, `deployment-modes.md`, `docker-runtime.md`).
6. ~~**Tests**~~ — VERIFIED on colima-blue-leg (arm64): full build
   (apt/node/uv/tailscale/devin manifest/claude/scripts.install/
   vite bundle), `up` → all six smoke gates PASS on both lanes —
   host-single AND host-multi (`--inner-users multi`: `bsec user add`
   created prod-secretary + worker, secretary workspace cloned from
   the in-container store). Restart idempotency verified; vault +
   secrets path round-trip incl. a real `blue-setup --only groq`
   write; `docker stop/start` re-provisions without clobbering.
   Fixes found by the smoke: legacy-builder Dockerfile (no RUN
   --mount/heredocs), /src→/opt/blue bridge for the reused
   docker-single scripts, scoped-minter master_key, `docker port`
   bare-output parsing, vite-preview rebuild race in the client
   gate, set -e on a blank GH_TOKEN.

## Open questions (resolve in design pass or ask)
- Single image only, or also publish the per-service docker-multi images? → single only.
- Whether agent CLIs install cleanly at image build time for both arches (fallback: first-run install step in the setup script). → arch-aware installs; fallback = blue-setup documents re-install.

## Out of scope
- Renaming internals (separate plan already dispatched).
- GitHub repo publishing/mirroring — manual, per repo rules.
- Sign-in/accounts for multi-user beyond local trust.
