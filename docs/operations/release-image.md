# Release image — `ghcr.io/joaduo/blue-director`

> **Purpose/ownership** — canonical operator doc for the distributable
> Blue Director image (`docker/release/`): one fat container that IS
> the whole install — pull, run, `blue-setup`, open the web client.
> Unlike `docker-single` (a sandbox testbed with a bind-mounted
> checkout, echo-only secretary and `NO_AUTH` gates) this image bakes
> the checkout at `/opt/blue`, runs **real PortKeeper auth** and keeps
> all state on the `/data` volume. Deployment-shape vocabulary: the
> inner stack is host-single by default or host-multi with
> `BLUE_INNER_USERS=multi` (see `deployment-modes.md`).

## Quickstart

On any machine with Docker, the whole install is one piped command —
`docker/release/blue.sh` fetches the `blue` program
(`docker/release/blue` in the repo — installer **and** runtime manager
in one file), marker-verifies it and hands off. The repo and the GHCR
image are public, so no auth is needed anywhere:

```sh
curl -fsSL https://raw.githubusercontent.com/joaduo/blue-director/main/docker/release/blue.sh | bash
# open http://localhost:8080/ and log in with the admin user you created
```

`blue.sh` stays auditable in one screen: fetch `blue`, verify the
`blue.release.spec` marker, run it. `blue` then runs its `install`
command — docker preflight (with OS-specific missing-docker guidance)
→ self-install to `~/.local/bin/blue` → pin the run spec to
`~/.config/blue-director/blue.conf` → obtain the image (registry pull,
or `BLUE_IMAGE_URL` tarball) → `docker run` → wait for `/health` → the
interactive `blue-setup` UI. Re-running converges — it never
duplicates a container.

From then on the same file is the manager:

```sh
blue status     blue logs       blue setup
blue update     blue restart    blue down   blue up
blue doctor     blue version    blue update installer
blue space      blue freespace  blue uninstall
blue url        blue open       blue open tailscale
```

`up` converges to the requested spec — absent: create+boot; stopped
with the same spec: `docker start`; ANY drift (image/dir/publish/env)
recorded in the container's `blue.release.spec` label: rm + recreate
on the same image; running with the same spec: no-op. `update` is the
only verb that touches the image: registry refs pull, `BLUE_IMAGE_URL`
streams a tarball into `docker load`, and the container is recreated
only if the image id moved — state survives on the `/data` mount.
`update installer` instead refreshes the on-PATH `blue` script itself:
it re-downloads `BLUE_URL`, marker-verifies it and swaps it in (a
differing existing `blue` moves to `blue.bak`) — the image update
never rewrites the manager.

`blue url` prints every access URL — the localhost publish plus the
tailnet URL when the stack is published on Tailscale (resolved inside
the container from `tailscale serve status`, the same derivation the
launcher uses). `blue open` opens the localhost URL in the host
browser (`open` on macOS, `xdg-open` on Linux — a clear message when
neither exists); `blue open tailscale` opens the tailnet URL instead
and errors when nothing is published. `open` prints both URLs first
either way, so every endpoint is visible regardless of which opens.

The lifecycle verbs own teardown and disk: `space` is a read-only
report (managed image size, container writable layer, resolved state
dir, `docker system df` totals). `freespace` removes the managed
image — it refuses while a container exists (`blue down` first, or
`blue uninstall`), keeps the state dir otherwise, and
`--clear-user-data` tears down container + image + state dir instead.
`uninstall` removes the whole product — container, image, the manager
config (`~/.config/blue-director/blue.conf`, and its dir only when
left empty), then the installed `blue` on PATH last since it may be
the file running; the state dir is user data and is KEPT — the final
message names it and the `rm -rf` to run by hand — unless
`--clear-user-data` deletes it too. All three resolve the state dir
the way `down`/`status` do (the live container's `/data` mount wins
over the pinned `--dir`) and stay idempotent.

The setup UI at the end of install is interactive — under
`curl | bash` stdin is the pipe, so when a real terminal still exists
`blue` attaches `docker exec -it` to `/dev/tty` and the setup works
normally. With no terminal at all the install is fully
non-interactive-safe: it never auto-execs the setup (an exhausted
stdin inside `blue-setup` aborts with guidance rather than running
steps unprompted) and prints a pointer instead — first-run setup is
opt-in afterwards via `blue setup`.

Fully manual — exactly what `blue up` ends up doing:

```sh
mkdir -p ~/blue-director-data
docker run -d --init --name blue-director -p 8080:5177 \
  -e BLUE_ENV=prod -v ~/blue-director-data:/data \
  ghcr.io/joaduo/blue-director:latest
docker exec -it blue-director blue-setup   # first-run setup (see below)
```

Picking the state dir is one knob everywhere — `--dir DIR` (or
`BLUE_DIR=`/`DATA_DIR=`) on `blue`/`blue.sh`, `--dir DIR` on
`stack.sh` (below). Default: `~/blue-director-data`. A fresh dir is a
clean install; an existing dir is a full state reuse; remounting a
different dir recreates the container and leaves the image untouched.
`down` reports the preserved state from the container's actual `/data`
mount, so the message always names the dir that is really kept even
when the pinned default has since moved.

Flags beat env, env beats the `blue.conf` config file:
`--image`/`BLUE_IMAGE|IMAGE` (default
`ghcr.io/joaduo/blue-director:latest` — retarget with
`BLUE_REPO_SLUG=<owner>/<repo>`, see *Testing against a scratch GitHub
account*), `--name`/`BLUE_NAME|NAME`
(default `blue-director`), `--publish`/`BLUE_PUBLISH|PUBLISH` (default
`8080:5177`), `--env`/`BLUE_ENV` (inner env, default `prod`),
`--git-publish`/`BLUE_GIT_PUBLISH|GIT_PUBLISH` (a full `docker -p`
spec for the store sshd, e.g. `2222:8011` — off by default), and
`BLUE_EXTRA_ENV|EXTRA_ENV` — a space-separated list of extra
`docker run -e` entries (`KEY=VAL`, or a bare `KEY` to forward the
caller's own value) for vars the run line doesn't expose, e.g.
`EXTRA_ENV="BLUE_WEB_CLIENT_ALLOW_HOST=<machine>.<tailnet>.ts.net"`.
`BLUE_NO_SETUP=1` skips the in-container first-run setup;
`BLUE_CONFIG` points the defaults file elsewhere; `BLUE_BASE_URL` /
`BLUE_URL` / `BLUE_IMAGE_URL` override where the program and the image
come from.

**Boundary vs `stack.sh`** — `blue` is the end-user product:
pull-and-run, it *never builds* (a source build needs the checkout; a
local ref it can't find dies with a pointer to
`docker/release/stack.sh --image <ref> build`, which is also how a
local ref gets refreshed for `update`). `stack.sh` is the repo-side
developer orchestrator (build/dev-mode/smoke). For a registry ref,
`blue update` and `stack.sh update` are the same lane: pull + recreate.

**Two `blue`s** — `docker/release/blue` (this manager) and
`scripts/blue` (the dev front-door shim that `scripts/install` also
links as `~/.local/bin/blue`) share the installed name. On an
end-user machine there is no checkout and no collision; on a dev
machine the manager's self-install backs a different `blue` up to
`blue.bak` rather than clobber it silently.

All durable user state lives under that one **host directory** —
deleting the image or the container loses nothing (see *Ports and
volumes*). `docker/release/stack.sh --dir DIR up` boots the same
single-dir stack from the repo side; a bare `stack.sh up` uses a
finer-grained split-mount layout aimed at development instead.

`docker/release/stack.sh` is the repo-side driver (build/up/smoke/
down/shell/exec/status/logs/setup — same UX as
`docker/docker-single/stack.sh`). The `blue --mode release` front door
routes here — `blue up --mode release [--dev]`, `blue status|restart|
logs|shell|exec|smoke|setup|clean --mode release`, `blue sync` →
`dev-sync`; `-e` maps to `--env`/`BLUE_ENV`, `--users` to
`--inner-users`, and the shim remembers the boot lane so status and
restarts need no flags (`docs/operations/deployment-modes.md`):

```sh
docker/release/stack.sh build                 # docker build (context = repo root)
docker/release/stack.sh --base-image REF build  # build FROM another base (env BASE_IMAGE)
docker/release/stack.sh up                    # converge to the spec + wait /health
docker/release/stack.sh update                # pull/build the image, recreate
docker/release/stack.sh dev                   # dev-mode container (see Dev mode)
docker/release/stack.sh dev-sync all          # staged sync inside the dev container
docker/release/stack.sh smoke                 # gate (below)
docker/release/stack.sh setup                 # interactive blue-setup
docker/release/stack.sh down | clean | shell
```

`up` converges to the requested spec: no container → create + boot; a
stopped container is reused via `docker start` when the spec recorded
in its `blue.release.spec` label (a sha256 of the normalized run
args) still matches; a running one with the same spec is a no-op; and
ANY container whose spec drifted — moved flags (`--dir`, `--publish`,
`--image`, mounts, env), or one predating the label — is rm +
recreated on the same image. `docker run` freezes mounts/publishes at
create time, so recreating is what actually honors the new flags, and
it loses nothing because all durable state lives on the mounts. `up`
never rebuilds or pulls: the image is reused as-is (only a missing
one is fetched — pulled for a registry ref, built for a local ref).

`update` is the only command that touches the image: a registry ref
(`ghcr.io/…`) → `docker pull`; a local ref (`blue-director:local`) →
`build`. It then recreates the container on the fresh image (down +
the up path) and waits for `/health` — `smoke` stays a manual gate.

## What's inside

| Piece | Detail |
|---|---|
| director | `bluedirector` on :8766 — secretary brain + REST/bus surface |
| secagent | private `blue-agent serve` on :8771 — hosts the secretary's own sessions |
| sidecar | private `blue-agent serve` on :8767 — dispatched workers (host uid) |
| Blue Client | production bundle (`npm run build` at image build) via **Caddy** on :5177 — one static binary (`docker/release/Caddyfile` + `blauncher --web-server caddy`) serving `dist/` and reverse-proxying `/agent`, `/voice` (WebSocket included); no Node process or RAM footprint at runtime. Rollback stays a flag away (`--preview` / `--web-server preview` → `vite preview`) |
| Port Keeper | file-mode daemon on :3000 (internal only — never publish); `registry.yaml` is the vault on `/data`. Its project venv is baked at image build and the launcher waits for `/healthz` before minting identities — a fresh-volume first boot comes up with working auth, no manual steps |
| gitserver | in-container sshd (running **as `git`**, unprivileged) + `git-serve` on :8011 (the shared store's own `docker/gitserver` policy/verbs); bare repos at `/data/git`, persistent host keys at `/data/etc-blue/sshd` |
| agent CLIs | `devin` (pinned manifest-verified bundle), `claude` (npm), `opencode` (pinned `opencode.ai/install` script), ACP agents `devin-acp`/`claude-acp`/`echo-acp`/`opencode-acp` in the repo venv |
| tailscale | `tailscaled` in **userspace-networking** mode — no `/dev/net/tun`, no `NET_ADMIN`; **opt-in** — only joins the tailnet when picked in `blue-setup`, then `tailscale serve` publishes the stack |
| Groq STT | not a service — `GROQ_API_KEY` in the vault; `stt.model: groq` makes uploaded-take transcription cloud-only. TTS is client-side. The legacy voice server is excluded |
| watchdog | entrypoint background loop (as `blue`) — every 30s while the `bluebutton-<env>` session lives it probes pk/dr/wk/sec/web and `blue-launch -s`-restarts any that dropped (a dead worker sidecar otherwise fails quietly as 401s); exits with the session so `blue-launch -k env` stays authoritative |

## Account model

Three uids inside the container — **the service tree is not root**:

- **`blue`** (uid 1000, home `/var/lib/blue`) — the infra service
  account: launcher, director, sidecars, secagent, Port Keeper daemon,
  Caddy, tailscaled, the watchdog, spawned agent sessions. Pinned to
  uid 1000 so on Linux a host bind mount owned by the invoking user
  maps straight onto it. `blue-setup` and `blue-launch` self-drop to
  it when invoked via a root `docker exec`, so vault/config writes
  always land service-owned.
- **`git`** (uid 1001, home `/srv/git`) — the canonical store: bare
  repos *and* the sshd serving them (an unprivileged sshd can only
  answer `git@` logins, which `AllowUsers git` pins anyway).
- **`root`** — PID1 fixups + `blue-provision` (provisioning is
  root-only: it re-owns `/data`, installs libexec, spawns the git
  sshd) and `docker exec` ops shells. The entrypoint drops to `blue`
  via `setpriv --init-groups` for everything it launches.

**Optional passwordless sudo for `blue`** — off by default. Some
projects need `apt install`/build-level root inside the container;
`blue-setup`'s `sudo` step toggles it (or `-e BLUE_SUDO=on` on
`docker run`). ON writes `/etc/sudoers.d/blue`
(`blue ALL=(ALL) NOPASSWD:ALL`, root:root 0440, `visudo -cf`
validated); OFF removes it. The choice persists as `RELEASE_SUDO` in
the lane file and provisioning re-applies it on every boot — the
drop-in itself lives in the container layer. **Risk note**: agent
sessions run as `blue`, so enabling this hands full container root to
every session — enable it only when your projects actually need it.
The toggle has no service-account path to root: `blue-setup` writes
only the lane key; the reconcile runs from the root side (the
`docker exec` wrapper that spawned it, or `blue-provision` at boot).

The single lane seeds **one agent user: `blue` (the self-user)** —
dispatch spawns under the same euid, no sudo. Checkouts land at
`/home/agent/projects`, and `/home` is a symlink to `/data/homes`, so
project working copies survive `docker rm` + rebuild in the data dir —
they were lost to the container layer before. The
`sidecar` on :8767 is the *only* sanctioned runner: never hand-start
`blue-agent serve` (an ad-hoc instance on a different port answers
401s — it lacks the provisioned service token). `blue-launch` inside
the container refuses `-p`/`--ports` remaps for the same reason: ports
are provisioned keeper pins, not suggestions.

The multi lane (`BLUE_INNER_USERS=multi`) adds real per-account OS
users (`bsec user add`) — the `blue → <agent>` hops go through the
sudoers-pinned libexec wrappers exactly like host-multi on a real
host.

## First-run setup (`blue-setup`)

`docker exec -it blue-director blue-setup` — interactive, idempotent.
On a TTY with `whiptail` installed (the image ships it) it opens a
**text-UI menu**: each row is a step with its live state (`[key set]`,
`[published]`, `[off]`…), picking a row drops to a plain console
moment that runs the step (the same `step_*` functions either way —
steps that drive real CLIs like `devin auth login` or `tailscale up`
keep their tty interaction), and the menu repaints with the refreshed
state. Quitting prints a **run summary** — what changed this session —
then offers the queued service restarts in one warned batch
(`blue-launch -r` on the affected windows: the client/director/voice
for the tailnet allow-lists, the agent sidecars for freshly enrolled
credentials) and closes with the **access URLs** (the localhost
publish plus the tailnet URL when published).
`--legacy` pins the old **line checklist** instead — pick steps by
number or name (`1,2,3`, `all`, `none`; blank keeps just the admin
login). The checklist is also the automatic fallback when whiptail is
missing or stdin is no TTY. Agent auth is opt-in one CLI at a time,
Tailscale is opt-in — nothing runs that you didn't select.
`--dry-run` prints actions without writing, `--only admin,devin,...`
runs a subset non-interactively (an explicit list drives the line
pipeline in either mode). A non-tty stdin carrying no selection (an
exhausted pipe, `</dev/null`) aborts with a run-it-from-a-terminal
message instead of auto-running every step — interactive steps never
execute unprompted; `--dry-run` still walks them all, printing only.
Every token lands in the **same** Port Keeper vault the `/secrets`
endpoints and the Credentials UI use — one secrets path:

- **admin** — creates the human web-login (`port-keeper client hash|set`).
- **devin** *(agent)* — guided `devin auth login
  --force-manual-token-flow` (prints an auth URL; authorize in any
  browser, paste the code back), then harvests
  `~/.local/share/devin/credentials.toml` → `DEVIN_API_KEY` on
  `blue-director/shared/blue-agent` — the shared mirror both agent
  sidecars export at boot. Paste-token stays as fallback. The ACP
  backend reads the key from the vault; the CLI's own credentials file
  is container-local and deliberately unused by spawned sessions.
- **claude** *(agent)* — guided `claude setup-token` (the supported
  headless path) or a pasted token → `CLAUDE_CODE_OAUTH_TOKEN` /
  `ANTHROPIC_API_KEY` on the same shared mirror.
- **opencode** *(agent)* — guided `opencode auth login` (interactive
  per provider — OpenRouter etc.; the credential lands in opencode's
  own store under `~/.local/share/opencode/`, `opencode.db`
  `credential` rows on 2.6.x, for the `blue` account the sessions run
  as — nothing travels the vault) or a pasted `OPENCODE_API_KEY` → the
  shared mirror (OpenCode's hosted zen key, passed to spawned sessions
  via the `OPENCODE_*` env allowlist). Provider-free models work with
  neither — auth stays optional.
- **groq** — `GROQ_API_KEY` → `blue-director/<env>/blue-director`.
- **github** — `GITHUB_TOKEN_DIRECTOR` → the `GITHUB_TOKEN` slot on
  `blue-director/<env>/blue-director` (project_create);
  `GH_TOKEN_SECRETARY` → the `GH_TOKEN` slot on
  `blue-director/<env>/blue-agent-secretary` (secretary pushes only).
  These destination-scoped names are what the prompts ask for; the
  keeper slot names are unchanged.
- **tailscale** *(optional)* — `tailscale up` (prints the auth URL to
  open; in the TUI a join-time input names the node —
  `tailscale up --hostname=<name>`, default `blue-director`, and once
  joined the name is read-only — renaming a joined node is
  `tailscale set --hostname`), then publishes the stack with
  `tailscale serve` on the chosen
  https port (`/` client, `/agent` director) — the port persists as
  `RELEASE_TS_PORT` in the lane file (`release.env`/`docker-single.env`,
  see below), so `docker restart` re-publishes automatically:
  `launch.sh` passes it as `--ts-port` and the launcher re-applies the
  mounts on every boot. The step finishes by bouncing the client,
  director and voice windows (`blue-launch -r web,dr,vo`; the TUI
  queues it into the exit summary's restart batch) so the
  Host/Origin allow-lists — baked at window build — pick up the
  just-published tailnet name (the launcher derives it live from
  tailscaled; Caddy does no Host check). Userspace networking means
  **no** `/dev/net/tun` device or `NET_ADMIN` cap is needed on
  `docker run` (only a kernel-tun deployment would need
  `--device /dev/net/tun`).
- **agent** — switches `agent.secretary.agent` (`echo` → a configured
  agent); hot-reloaded for new conversations.
- **sudo** *(advanced, default off)* — toggles passwordless sudo for
  the `blue` service account (see *Account model*): persists
  `RELEASE_SUDO=on|off` in the lane file and the root side installs or
  removes the validated `/etc/sudoers.d/blue` drop-in when the command
  exits — `docker restart`-proof, `docker rm`-proof via the lane file.

After a credential enrolls (devin, claude or opencode), the script offers to
switch `agent.secretary.agent` off the seeded `echo` in one step and
then restart the agent sidecars (`blue-launch -r sec,wk`; the TUI
queues it for the exit batch) so the fresh
vault secret is exported into their env — say no and it stays manual:
`blue-setup --only agent` later, `blue-launch -r sec,wk` to load creds.
An explicit non-echo choice is never clobbered by a later enrollment.

`blue-setup --check` is the read-only twin — a verify report over every
setup surface: enrolled admin clients, each vault slot's set/unset
state, the secretary agent value, a real gitserver ssh handshake
(`git ls-remote` on `secretary-home.git`, not just the banner),
tailscale login state, and the `blue-launch -S` env-services probe.
Unset secrets report only (a zero-credential baseline is valid); a
failed handshake or a down service exits 1.

The agent list is a small registry in `docker/release/setup.sh` — one
`key|bin|label` entry plus a `step_<key>()` that runs the vendor's own
auth flow and `vault_write`s the result; adding an ACP-compatible CLI
(OpenAI Codex etc.) is a single entry and shows up in the menu.

No secrets in image layers, env vars or compose files — the vault file
is `/data/config/port-keeper/registry.yaml`.

## Ports and volumes

- **Publish**: `5177` web client (required), `8011` gitserver sshd
  (optional — lets outside hosts clone/push the canonical store),
  `8766` director (optional — raw API). **Never publish :3000** (the
  vault daemon).
- **The data dir — all durable user state.** `blue --dir` mounts one
  host dir (`DATA_DIR`, default `~/blue-director-data`) at `/data`;
  provisioning creates the layout inside it on first boot, so the host
  only ever does `mkdir -p`. `docker rmi` + re-run loses nothing;
  backup is copying the dir:
  - `config/` → `/data/config` — env configs + the **Port Keeper
    vault** (`port-keeper/registry.yaml`). Kept **0700** by
    provisioning — it holds secrets.
  - `home/` → `/data/home` — env homes (plans, memory, conversations).
  - `homes/` → `/data/homes` — account homes: multi-lane OS accounts
    *and* the single-lane agent user's checkout root
    `/home/agent/projects` (`/home` is a symlink here).
  - `git/` → `/data/git` — the canonical store's bare repos.
  - `ssh/` → `/data/ssh` — the gitserver client key (0700).
  - `etc-blue/` → `/data/etc-blue` — authorized_keys enrollment + the
    store's sshd host keys (0755 — the `git`-uid sshd must traverse it;
    its `sshd/` host-key subdir stays 0700).
  - `tailscale/` → `/data/tailscale` — the node key (0700).
  - `git-local/`, `logs/` — local-lane canonical repos (the
    `--canonical host` store; gitserver adds live on `git/`) and
    service window logs.
- **`stack.sh` mounts.** `--dir DIR` is the documented persistence
  flag: one host dir at `/data`, no other binds — the same single-dir
  layout the installers produce (it is sugar over
  `--volume DIR --no-mounts`, and refuses to combine with the
  split-mount flags). A fresh dir is a clean install; an existing dir
  is a full state reuse. Without `--dir`, `stack.sh up`/`dev` keep a
  split-mount layout aimed at development: `--state-dir`
  (`BLUE_RELEASE_STATE_DIR`, default `~/.local/share/blue-director`)
  binds `home/`, `git/`, `homes/` separately; `--config-dir`
  (`BLUE_RELEASE_CONFIG_DIR`, default `~/.config/blue-director`) binds
  `config/` plus the `ssh/`, `etc-blue/`, `tailscale/` sub-binds — the
  same content, spread over two host bases for finer-grained access.
  `--no-mounts` restores the classic all-in-volume layout (one named
  volume on `/data`); `--no-volume` drops even that (ephemeral).
- Linux caveat: files the container writes keep container ownership
  on the host — service state lands uid **1000** (`blue` — on a
  typical Linux dev box that's the invoking user, so the data dir
  stays readable), `git/` is uid **1001** (`git`); on Docker Desktop /
  colima this is transparent. A data dir owned by a *different* uid is
  reclaimed by the entrypoint's chown on a real bind; virtiofs mounts
  are writable by any uid.

## Configuration

Env vars on `docker run -e`:

| Var | Default | Meaning |
|---|---|---|
| `BLUE_ENV` | `prod` | inner env name (keeper identities `blue-director/<env>/…`) |
| `BLUE_INNER_USERS` | `single` | `multi` = real `bsec user add` accounts inside (host-multi) |
| `BLUE_GIT` | `gitserver` | `local` disables the in-container store |
| `BLUE_GIT_PORT` | `8011` | store sshd port |
| `BLUE_USERS_SEED` | `docker/release/users.yaml` | multi-lane account seed (`{env}` placeholders ok) |
| `BLUE_SUDO` | — | `on` grants the `blue` service account passwordless sudo from first boot (overrides the lane-file toggle — see *Account model*) |
| `BLUE_WEB_CLIENT_BIND` | — | client listener bind — `launch.sh` exports `0.0.0.0` so the publish mapping reaches the Caddy listener |
| `BLUE_WEB_CLIENT_ALLOW_HOST` | — | extra hostnames vite's Host check accepts (comma-separated) — only on the `--preview` fallback path; the Caddy listener has no Host check. When the stack is published on the tailnet (`--ts-port`), the launcher derives the published hostname from tailscaled itself (`serve status`, falling back to `status --json`'s Self.DNSName) and merges it in — no manual `-e` needed. On images predating that, pass `-e BLUE_WEB_CLIENT_ALLOW_HOST=<machine>.<tailnet>.ts.net` at `docker run` so `vite preview` accepts the published Host |
| `BLUE_DIRECTOR_ALLOW_ORIGIN`, `VOICE_SERVER_ALLOW_ORIGIN` | — | Origin allow-lists for the director and voice servers (`OriginGate`, comma-separated, `.suffix`/`*` wildcards; loopback + no-`Origin` requests always pass). The launcher merges the same tailscaled-derived tailnet hostname — a `--ts-port` env accepts tailnet origins with no manual `-e`. `blue-setup`'s tailscale step restarts these windows after publishing so the baked allow-list picks the name up |

Per-env config files are seeded once under `/data/config/blue-director/`
(`<env>.config.yaml`, `<env>.agent_config.yaml`) — edit them freely;
container restarts never overwrite them.

The lane state file (`release.env`, or `docker-single.env` on the multi
lane) is different: provision rewrites its own keys on every boot but
**preserves anything it doesn't own** (`docker/lane-env.sh` merges the
old file back in). `blue-setup`'s setup-managed `RELEASE_TS_PORT` /
`RELEASE_SUDO`, plus any keys appended by hand, survive `docker restart`
and rebuilds; the
provision-owned keys (`RELEASE_ENV`/`MODE`/`HOME`/`GIT`/`GIT_PORT`/
`SVC_USER`) always reflect the current `docker run -e` inputs.

## Upgrade and backup

- **Upgrade**: `blue update` — pulls the new tag (or `docker load`s
  `BLUE_IMAGE_URL`), then recreates the container only if the image id
  moved; the data dir carries config, vault, conversations and the git
  store forward. The installed `blue` script itself is not part of the
  image — refresh it with `blue update installer` (re-downloads
  `BLUE_URL`, marker-verifies, swaps it in with a `blue.bak` backup).
  Fully manual: `docker pull` the new tag,
  `docker rm -f blue-director`, then the same `docker run`. The
  repo side does the same in one step: `stack.sh update` (or
  `blue update --mode release` — that `blue` is the dev shim, see
  *Two `blue`s*) pulls a registry ref / rebuilds a local one and
  recreates the container. The
  entrypoint re-provisions idempotently without touching seeded state
  (it also *repairs* an env home / `secretary-home.git` left empty by
  pre-fix images — a follow-up seed commit, never a force-push).
- **Backup**: copy the data dir — `tar czf blue-backup.tgz
  ~/blue-director-data` (as root when the files are container-owned).
  That's the whole state: vault + canonical repos + env homes.
- **Migrating a split-layout install** — installs from before the
  single-dir layout used `~/.local/share/blue-director` +
  `~/.config/blue-director` + a `blue-director-data` volume. To move
  onto one dir, merge both bases and lift the config sub-binds out:

  ```sh
  d=~/blue-director-data
  mkdir -p "$d/config"
  cp -a ~/.local/share/blue-director/. "$d"/    # home/ git/ homes/
  cp -a ~/.config/blue-director/. "$d"/config/  # configs + vault
  for s in ssh etc-blue tailscale; do
    [ ! -d "$d/config/$s" ] || mv "$d/config/$s" "$d/$s"
  done
  docker run --rm -v blue-director-data:/v \
    -v "$d":/m ubuntu sh -c 'cp -a /v/logs /m/ 2>/dev/null; \
      cp -a /v/git-local /m/ 2>/dev/null; true'
  blue --dir "$d" up   # next boot's provisioning re-owns the tree
  ```

## Building and publishing

### Two images: base + release

The image builds in two stages so dependency installation stops being
part of every release:

- **Base** `ghcr.io/<owner>/blue-director-base`
  (`docker/release/Dockerfile.base`, published by
  `.github/workflows/release-base-image.yml` on `base-*` tags) — OS
  packages, toolchain pins (Node/uv/pnpm/tailscale/devin/claude/
  opencode/caddy),
  the service accounts, the `/data` symlink layout and **all baked
  dependencies** (`/opt/blue/.venv`, `port-keeper/.venv`, the
  port-keeper uv tool, `blueclient/node_modules`), produced by the
  real `./scripts/install` on the checkout the base was cut from. It
  also fingerprints the lockfiles under `/opt/base-locks/`.
- **Release** `ghcr.io/<owner>/blue-director`
  (`docker/release/Dockerfile`) — `FROM` the base (`ARG BASE_IMAGE`,
  recorded on the image as the
  `org.opencontainers.image.base.name` label), COPYs the current
  source over `/opt/blue` (the `.dockerignore`'d dep dirs — `.venv*`,
  `node_modules`, `dist` — are absent from the context, so the baked
  ones survive), re-syncs **only the ecosystems whose lockfile
  drifted** from the `/opt/base-locks` digests (`uv sync` /
  `npm ci`; a missing digest counts as drift), always re-runs
  `uv tool install --force ./port-keeper` (a non-editable wheel —
  the only dep copy that wouldn't track source), rebuilds the web
  bundle and re-installs the `docker/release/*.sh` orchestration
  scripts. A source-only release therefore never touches a package
  manager beyond that one cheap tool reinstall.

Cut a base release when toolchain/dependency pins move — the
`Dockerfile.base` ARG pins (`NODE_VERSION`, `UV_VERSION`,
`PNPM_VERSION`, `DEVIN_VERSION`, `CADDY_*`, `TAILSCALE_VERSION`,
`CLAUDE_CODE_PKG`), the apt package set, or a deliberate refresh of
stale lockfile state — not for ordinary source changes. The release
workflow always builds `FROM …:latest`, so a base stays usable until
its lockfiles drift enough that the release-side resync costs more
than a new base.

`docker/release/push-release.sh --base` tags `base-YYYYMMDD-HHMM`
(UTC) off HEAD and pushes it — `base-*` deliberately misses the
`v*` trigger, so only the base workflow runs (image only, no GitHub
Release). It previews commits since the previous `base-*` tag exactly
like the release flow:

```sh
docker/release/push-release.sh --base            # tag + push → base workflow publishes
docker/release/push-release.sh --base --dry-run  # preview only
```

Local iteration doesn't need GHCR at all:

```sh
docker build -f docker/release/Dockerfile.base -t blue-director-base:local .
BASE_IMAGE=blue-director-base:local docker/release/stack.sh build
# equivalently: stack.sh --base-image blue-director-base:local build
```

A build `FROM ghcr.io/…` needs `docker login ghcr.io` when the
package isn't public (a private repo's `blue-director-base`); a local
or public base pulls anonymously. **Bootstrap**: the first `v*`
release of a repo needs the base published once — run
`push-release.sh --base` (or build+push by hand) before the first
`v*` tag, or the release build fails at `FROM`.

### Release CI

CI publishes on `v*` tags (`.github/workflows/release-image.yml`,
GHCR via `GITHUB_TOKEN`, `FROM
ghcr.io/<owner>/blue-director-base:latest`). The two arches build in **parallel jobs** —
`build (amd64)` natively, `build (arm64)` under QEMU — each pushing a
per-arch tag (`ghcr.io/joaduo/blue-director:<tag>-amd64` /
`:<tag>-arm64`). The amd64 image is therefore pullable as soon as its
leg finishes, without waiting for the emulated arm64 build; a
`manifest` job then runs `docker buildx imagetools create` to merge
both legs into the multi-arch `:<tag>` list. Use a `-amd64`/`-arm64`
tag for early or single-arch pulls (`docker pull --platform
linux/amd64 …:<tag>` works on the manifest too once it exists).
`:latest` (and `:latest-<arch>`) moves only on `v*` tag pushes —
`workflow_dispatch` test builds produce just their tag + per-arch
tags.

A `v*` tag push also ends in a **GitHub Release**: the `release` job
(runs after `manifest`, needs `contents: write`) publishes
`…/releases/tag/<vtag>` with GitHub-generated notes — commits and
merged PRs since the previous release tag, auto-linked — headed by
the image refs and the commit sha the tag was cut from. The same
notes go to the workflow's job summary, and every built image carries
OCI labels (`org.opencontainers.image.source` / `.revision` /
`.version`) so `docker inspect` ties a pulled image back to its
commit. Neither `workflow_dispatch` builds nor the fully manual path
below produce a GitHub Release.

Quick release — `docker/release/push-release.sh` cuts a dated tag
`vYYYYMMDD-HHMM` (UTC) off the current HEAD and pushes it to the
github.com remote (auto-detected, or pass it as an arg). Before
tagging it previews the release — commits since the previous `v*`
tag (the nearest one reachable from HEAD, via `git describe`), their
count and the GitHub compare URL; after pushing it prints the GHCR
refs plus the upcoming release/workflow links. `--dry-run` prints
just the preview; `--base` cuts a `base-*` tag for the base-image
workflow instead (see *Two images* above):

```sh
docker/release/push-release.sh            # preview → git tag + push → CI publishes
docker/release/push-release.sh --dry-run  # preview only
```

A repo with no prior `v*` tag is a first release — the preview notes
it and shows recent history, and the generated release notes cover
the full log.

Equivalent manual path — any `v*` tag works the same:

```sh
git tag v0.2.0 && git push <github-remote> v0.2.0
```

Fully manual (no CI — image only, **no GitHub Release**):

```sh
docker/release/stack.sh --image ghcr.io/<owner>/blue-director:<tag> build
docker login ghcr.io
docker push ghcr.io/<owner>/blue-director:<tag>
```

Verifying a run: after `workflow_dispatch` or a tag push, the
`:<tag>-amd64` ref is pullable as soon as the `build (amd64)` job goes
green — the `manifest` job (and the combined `:<tag>`/`:latest` refs)
completes only when both legs are done.

## Testing against a scratch GitHub account

The whole release lane (tag push → GHCR publish → image pull) can be
exercised against a dedicated test account — e.g. a machine user like
`blue-director-ci` — without touching the official repo or its GHCR
packages. Both workflows derive the image owner from
`GITHUB_REPOSITORY_OWNER`, so a repo living under the test account
publishes to `ghcr.io/<test-account>/blue-director[-base]` with no
workflow changes and no collision.

**One-time setup.** Create a private repo under the test account and
push `main` into it — the workflows travel with the code. Provision
credentials on the host (and on each agent OS user that drives the
lane): a registered SSH key, `gh auth login`, and
`docker login ghcr.io`. Use a **classic PAT** with `repo` +
`workflow` (pushes carry workflow files) + `write:packages` +
`read:packages` — GHCR rejects fine-grained PATs. The same scopes
cover `project_create`'s repo-creation REST calls; without them that
path stays official-only. Revocation is GitHub-side: delete the PAT
and the SSH key on the test account — no secret ever enters the repo.

**The checkout.** Add the test repo as a second remote
(`git remote add ci git@github.com:<test-account>/blue-director.git`).
`push-release.sh` auto-detects the FIRST github.com remote — with
both `origin` (official) and the test remote present, pass it
explicitly: `docker/release/push-release.sh [--base] ci`. Bootstrap
order still applies: a `base-*` tag first so the base image exists,
then `v*` — `docker pull ghcr.io/<test-account>/blue-director:<tag>`
verifies the lane end to end.

**The installer/manager.** `BLUE_REPO_SLUG=<owner>/<repo>` retargets
`docker/release/blue.sh`'s fetch root and `blue`'s image default in
one move — `BLUE_BASE_URL` falls out as
`raw.githubusercontent.com/<slug>/main/docker/release` and `IMAGE` as
`ghcr.io/<slug>:latest`. The image repo name follows the git repo
name; set `BLUE_IMAGE`/`BLUE_BASE_URL` explicitly when they diverge
(explicit values always win). The install pins the slug into
`blue.conf`, so a scratch-account install keeps updating from the
same account.

**The secretary.** `agent.projects.github` (see
`docs/agent_config.example.yaml`) is the identity behind
`project_create` remotes and `gitserver mirror` upstream pushes.
Every key is overridable per env via `BLUE_GITHUB_USER` /
`BLUE_GITHUB_OWNER` / `BLUE_GITHUB_SSH_KEY` /
`BLUE_GITHUB_TOKEN_FILE` / `BLUE_GITHUB_HOST` — export them into the
director/secagent environment (`BLUE_EXTRA_ENV` on the container, a
keeper secret, or the service env) and the whole GitHub lane repoints
without editing `agent_config.yaml`. PAT resolution is unchanged:
`token_file` > the `GITHUB_TOKEN` keeper slot (director) / `GH_TOKEN`
(blue-agent-secretary, secagent only) > authed `gh`. Workers never
need GitHub creds — they push to the gitserver and `mirror` publishes
under the secretary identity, so repointing the block redirects
worker-driven releases automatically. Inside the test repo's own
workflows `GITHUB_TOKEN` is automatic — no secret copying needed.

## Smoke gate (`stack.sh smoke`)

1. `GET 127.0.0.1:8766/health` in-container answers `{"ok":true}`.
2. `GET http://<publish>/` answers the built client page.
3. Vault round-trip: `port-keeper secret set|get|del` on the
   `blue-director/shared/blue-agent` mirror.
4. Agent user: `agent_users.blue` is seeded, `/home/agent/projects`
   exists, and `bsec project add`/`rm` round-trips a throwaway project
   under it — all as the `blue` service account (the smoke also
   asserts the :8766 listener's owner).
5. **Real auth**: a throwaway human client is enrolled in the vault,
   Basic-auth `POST /conversations/new` + `POST /chat` completes one
   echo turn (the marker is echoed verbatim), then the client is
   deleted — proves the login path the web client uses.
6. `blue-setup --dry-run` exits clean.
7. `gitserver` lane: the in-container sshd answers on :8011 with an
   ssh banner.

## E2E testing (`scripts/e2e/release-e2e.sh`)

A manual, deeper harness — never run by CI or `smoke`. It boots a
throwaway container (`stack.sh` with mktemp `--state-dir`/`--config-dir`
and no `/data` volume), enrolls a throwaway web-login client for Basic
auth, and drives the secretary through real `POST /chat` turns.
`--keep` preserves the container and dirs for debugging; otherwise
`down` + `rm -rf` runs on exit.

```sh
scripts/e2e/release-e2e.sh fast   # zero credentials — run after touching release/deploy code
scripts/e2e/release-e2e.sh live   # real credentials — slow, manual only
# or via the front door: blue test fast|live --mode release
```

- **fast** — the echo secretary's `__cmd:<tool> [json]` directive runs
  `scripts/secretary-tools` from inside the turn and replies with the
  JSON (echo-acp is a test-only agent; `ECHO_ACP_TOOLCALLS=0` disables
  it). The lane asserts the tool surface, `project_create`, a
  `create_plan_draft` + `dispatch_plan` round-trip on an `agent: echo`
  worker, a real `git ls-remote`+clone over `ssh://git@127.0.0.1:8011`,
  and restart resilience (`docker restart` → `blue-launch -r env` —
  the stale-pidfile regression), then a `blue-setup --check` baseline.
- **live** — seeds `DEVIN_API_KEY` (+ optional `GROQ_API_KEY`,
  `GITHUB_TOKEN_DIRECTOR`, `GH_TOKEN_SECRETARY`) through
  `blue-setup --only` itself (smoke-testing setup), switches
  `agent.secretary.agent` to `devin`, recreates the conversation, then
  natural-language prompts create a project and dispatch a real worker.
  Keys come from the environment or a gitignored `.env.release-e2e` at
  the repo root — never committed.
- **`--dev`** — boots the lane through `stack.sh dev` (the mount/sync
  path below) instead of `up`, so the fast lane exercises the same
  live-source loop agents use daily. `up` stays the default so the
  harness still validates the real image.

A second, cheaper lane covers the end-user manager itself:
`scripts/e2e/release-manager-e2e.sh` `curl | bash`es `blue.sh`→`blue`
from a localhost HTTP server into a throwaway HOME and drives the full
lifecycle — install (run under `setsid`, so the terminal-less
auto-setup skip and the `blue setup` pointer are asserted), self-install
on PATH, spec convergence, `--dir`/`--env` recreates, the
`BLUE_IMAGE_URL` tarball `update`, `down` reporting the live `/data`
mount, and the `space`/`freespace`/`uninstall` lifecycle verbs — on
the toy image under `scripts/e2e/release-manager/`
(`blue-setup` there is a mock that mirrors the real non-tty abort).
It proves the manager mechanics in seconds; the real image is this
section's `release-e2e.sh` lane's job.

## Dev mode (`stack.sh dev`)

Fast iteration on the release stack **without image rebuilds** —
`stack.sh dev` boots the same image with the checkout mounted at
`/opt/blue` (`-e BLUE_DEV_SOURCE=1`), so source edits apply on the next
service restart. The loop is *edit → `dev-sync <stage>` →
`blue-launch -r <svc>` → verify*; a real `build && up && smoke` only
happens once, at the end, as final validation.

```sh
docker/release/stack.sh dev            # first boot: populates toolchain
                                       # caches (uv sync + npm ci + vite
                                       # build), then launches — minutes
                                       # once, near-instant after
docker/release/stack.sh dev-sync web   # rebuild the client bundle
docker/release/stack.sh exec blue-launch -r web
scripts/e2e/release-e2e.sh --dev fast  # gate the live source
```

How it works:

- **Live source** — the whole checkout binds over `/opt/blue` (`.git`
  comes along, so `/version` reports real identity). `BLUE_DEV_SOURCE=1`
  makes the orchestration entry points (`blue-director-entrypoint`,
  `blue-provision`, `blue-launch`, `blue-setup`, `blue-sync`) re-exec
  their mounted twin under `docker/release/`; the `/usr/local/bin`
  shims (`bsec`, `blauncher`, `pkeeper`, …) already resolve through it.
  The `deps`/`web` stages run as the service account (the checkout is
  service-owned); `tools`/`provision` stay root.
- **Toolchain cache volumes** — named volumes shadow `.venv`,
  `port-keeper/.venv`, `blueclient/node_modules`, `blueclient/dist`
  (plus `blue-agent/`/`echo-acp` `.venv` when the host has them, and
  the uv/npm caches) so a Linux toolchain never clobbers the host
  checkout's own env. They survive `down`/`dev` cycles; `clean` drops
  them. Empty on the very first dev boot — the entrypoint populates
  them (`blue-sync all`) before launching.
- **Throwaway state** — `dev` mktemps `--state-dir`/`--config-dir`
  under `${BLUE_DEV_TMP:-~/.cache}` and uses its own `NAME-dev-data`
  volume, so it never touches a real deployment's dirs; pass the flags
  to persist state across `down`/`dev` cycles.
- **`blue-sync <stage>`** (in-container; `dev-sync` is the host-side
  one-liner) — compartmentalized, idempotent stages for the repair
  loop: `deps` (uv sync per project + `npm ci`), `web` (`npm run build`
  → `dist/` for Caddy), `tools` (re-install the
  `/usr/local/bin` orchestration scripts + the port-keeper uv tool from
  the mount), `provision` (re-run `blue-provision`), `all` (in order,
  stops naming the failed stage). `blue-sync --check` is the read-only
  "what is stale right now" report — installed-vs-mounted tool drift,
  `uv sync --dry-run` drift, `dist/` older than sources, and the
  `blue-launch -S env` service probe (credential/vault state stays with
  `blue-setup --check`).

When a **real build** is still needed: changes to the Dockerfile itself
(base packages, baked tool versions, the `COPY` layout) and the final
pre-publish validation — `stack.sh build && up && smoke`, or
`release-e2e.sh fast` on the fresh image.

## Honest limits

- No DinD — `runtime: docker` agent/secretary runtimes cannot be
  exercised; the image is host-single / host-multi only.
- Workers dispatch real agents only after `blue-setup` auth (the
  echo-backed secagent is the zero-credential default).
- Multi lane: account *homes* persist on `/data/homes` (`homes/` in
  the data dir), but the OS accounts themselves
  (`/etc/passwd`) live in the container layer — `docker rm` +
  recreate re-provisions them; checkouts survive under `homes/`.
- The client window serves `blueclient/dist/` from disk — nothing
  rebuilds the bundle at runtime, so a dev-mode source edit only goes
  live after `dev-sync web` (no `web` restart needed).
