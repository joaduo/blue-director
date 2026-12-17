# Release image — `ghcr.io/<owner>/blue-director`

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

```sh
mkdir -p ~/.local/share/blue-director/{home,git,homes} \
         ~/.config/blue-director/{ssh,etc-blue,tailscale}
chmod 700 ~/.local/share/blue-director ~/.config/blue-director \
          ~/.config/blue-director/{ssh,etc-blue,tailscale}

docker run -d --name blue-director --init \
  -p 8080:5177 \
  -v ~/.local/share/blue-director/home:/data/home \
  -v ~/.local/share/blue-director/git:/data/git \
  -v ~/.local/share/blue-director/homes:/data/homes \
  -v ~/.config/blue-director:/data/config \
  -v ~/.config/blue-director/ssh:/data/ssh \
  -v ~/.config/blue-director/etc-blue:/data/etc-blue \
  -v ~/.config/blue-director/tailscale:/data/tailscale \
  -v blue-director-data:/data \
  ghcr.io/<owner>/blue-director:latest

docker exec -it blue-director blue-setup   # first-run setup (see below)
# open http://localhost:8080/ and log in with the admin user you created
```

All durable user state lives on those **host bind mounts** — deleting
the image or the container loses nothing (see *Ports and volumes*).
`docker/release/stack.sh up` creates the same layout automatically.

`docker/release/stack.sh` is the repo-side driver (build/up/smoke/
down/shell/exec/status/logs/setup — same UX as
`docker/docker-single/stack.sh`):

```sh
docker/release/stack.sh build                 # docker build (context = repo root)
docker/release/stack.sh up                    # run + wait for /health
docker/release/stack.sh smoke                 # gate (below)
docker/release/stack.sh setup                 # interactive blue-setup
docker/release/stack.sh down | clean | shell
```

## What's inside

| Piece | Detail |
|---|---|
| director | `bluedirector` on :8766 — secretary brain + REST/bus surface |
| secagent | private `blue-agent serve` on :8771 — hosts the secretary's own sessions |
| sidecar | private `blue-agent serve` on :8767 — dispatched workers (host uid) |
| Blue Client | production bundle (`npm run build` at image build) via `vite preview` on :5177 — proxies `/agent`, `/voice` |
| Port Keeper | file-mode daemon on :3000 (internal only — never publish); `registry.yaml` is the vault on `/data`. Its project venv is baked at image build and the launcher waits for `/healthz` before minting identities — a fresh-volume first boot comes up with working auth, no manual steps |
| gitserver | in-container sshd + `git-serve` on :8011 (the shared store's own `docker/gitserver` policy/verbs); bare repos at `/data/git` |
| agent CLIs | `devin` (pinned manifest-verified bundle), `claude` (npm), ACP agents `devin-acp`/`claude-acp`/`echo-acp` in the repo venv |
| tailscale | `tailscaled` in **userspace-networking** mode — no `/dev/net/tun`, no `NET_ADMIN`; `tailscale serve` publishes the stack on the tailnet |
| Groq STT | not a service — `GROQ_API_KEY` in the vault; `stt.model: groq` makes uploaded-take transcription cloud-only. TTS is client-side. The legacy voice server is excluded |

## First-run setup (`blue-setup`)

`docker exec -it blue-director blue-setup` — interactive, idempotent,
`--dry-run` prints actions without writing, `--only admin,devin,...`
runs a subset. Every token lands in the **same** Port Keeper vault the
`/secrets` endpoints and the Credentials UI use — one secrets path:

- **admin** — creates the human web-login (`port-keeper client hash|set`).
- **devin** — `DEVIN_API_KEY` → `blue-secretary/<env>/blue-agent` (the
  ACP backend reads it from the vault; `devin auth login` state is
  deliberately not used by spawned sessions).
- **claude** — runs `claude setup-token` (the supported headless path)
  or accepts a pasted token → `CLAUDE_CODE_OAUTH_TOKEN` /
  `ANTHROPIC_API_KEY` on the same role.
- **groq** — `GROQ_API_KEY` → `blue-secretary/<env>/blue-director`.
- **github** — `GITHUB_TOKEN` → `blue-director` (project_create);
  `GH_TOKEN` → `blue-agent-secretary` (secretary pushes only).
- **tailscale** — `tailscale up` (prints the auth URL to open), then
  publishes the stack with `tailscale serve` on the chosen https port
  (`/` client, `/agent` director) — persisted in the lane file so
  restarts re-publish.
- **agent** — switches `agent.secretary.agent` (`echo` → `devin`/`claude`);
  hot-reloaded for new conversations.

No secrets in image layers, env vars or compose files — the vault file
is `/data/config/port-keeper/registry.yaml`.

## Ports and volumes

- **Publish**: `5177` web client (required), `8011` gitserver sshd
  (optional — lets outside hosts clone/push the canonical store),
  `8766` director (optional — raw API). **Never publish :3000** (the
  vault daemon).
- **Host bind mounts — all durable user state.** `docker rmi` +
  re-run loses nothing; backup is copying two host dirs:
  - `~/.local/share/blue-director/` → `--state-dir`
    (`BLUE_RELEASE_STATE_DIR`): `home/` (env homes — plans, memory,
    conversations; `/data/home`), `git/` (the canonical store's bare
    repos; `/data/git`), `homes/` (multi-lane OS account homes;
    `/data/homes`).
  - `~/.config/blue-director/` → `--config-dir`
    (`BLUE_RELEASE_CONFIG_DIR`): env configs + the **Port Keeper
    vault** (`port-keeper/registry.yaml`; `/data/config`), plus the
    `ssh/` gitserver client key (`/data/ssh`), `etc-blue/`
    authorized_keys enrollment (`/data/etc-blue`) and `tailscale/`
    node key (`/data/tailscale`) as sub-binds — so re-login or
    re-enrollment is never needed after a rebuild. **This directory
    holds secrets — it must stay 0700** (`stack.sh up` enforces it).
  - `--no-mounts` restores the classic all-in-volume layout;
    `--no-volume` drops even that (ephemeral).
- **`/data` volume** — optional with mounts on; only disposables
  remain on it (service `logs/`, runtime dirs).
- Linux caveat: files the container writes keep container ownership
  on the host (root for homes/config, the in-image `git` uid for
  `git/`) — read them as root or adjust ownership; on Docker Desktop /
  colima this is transparent.

## Configuration

Env vars on `docker run -e`:

| Var | Default | Meaning |
|---|---|---|
| `BLUE_ENV` | `prod` | inner env name (keeper identities `blue-secretary/<env>/…`) |
| `BLUE_INNER_USERS` | `single` | `multi` = real `bsec user add` accounts inside (host-multi) |
| `BLUE_GIT` | `gitserver` | `local` disables the in-container store |
| `BLUE_GIT_PORT` | `8011` | store sshd port |
| `BLUE_USERS_SEED` | `docker/release/users.yaml` | multi-lane account seed (`{env}` placeholders ok) |
| `BLUE_WEB_CLIENT_ALLOW_HOST` | — | extra hostnames vite's Host check accepts (reverse proxies) |

Per-env config files are seeded once under `/data/config/blue-secretary/`
(`<env>.config.yaml`, `<env>.agent_config.yaml`) — edit them freely;
container restarts never overwrite them.

## Upgrade and backup

- **Upgrade**: `docker pull` the new tag, `docker rm -f blue-director`,
  re-run the same `docker run` — the host binds carry config, vault,
  conversations and the git store forward. The entrypoint re-provisions
  idempotently without touching seeded state (it also *repairs* an
  env home / `secretary-home.git` left empty by pre-fix images — a
  follow-up seed commit, never a force-push).
- **Backup**: copy the two host dirs —
  `~/.local/share/blue-director/` + `~/.config/blue-director/` —
  that's the whole state (vault + canonical repos + env homes).
  `tar czf blue-backup.tgz ~/.local/share/blue-director ~/.config/blue-director`
  as root when the files are container-owned. Migrating an existing
  `/data` volume into the mount layout: `docker run --rm
  -v blue-director-data:/v -v ~/.local/share/blue-director:/state
  -v ~/.config/blue-director:/conf ubuntu sh -c 'cp -a /v/home/.
  /state/home/ ; cp -a /v/git/. /state/git/ ; cp -a /v/config/.
  /conf/ ; cp -a /v/ssh /conf/ssh ; cp -a /v/etc-blue /conf/etc-blue
  ; cp -a /v/tailscale /conf/tailscale'` (then fix perms).

## Building and publishing

CI publishes on `v*` tags (`.github/workflows/release-image.yml`,
buildx multi-arch `linux/amd64,linux/arm64`, GHCR via `GITHUB_TOKEN`).
Manual:

```sh
docker/release/stack.sh --image ghcr.io/<owner>/blue-director:<tag> build
docker login ghcr.io
docker push ghcr.io/<owner>/blue-director:<tag>
```

## Smoke gate (`stack.sh smoke`)

1. `GET 127.0.0.1:8766/health` in-container answers `{"ok":true}`.
2. `GET http://<publish>/` answers the built client page.
3. Vault round-trip: `port-keeper secret set|get|del` on the env role.
4. **Real auth**: a throwaway human client is enrolled in the vault,
   Basic-auth `POST /conversations/new` + `POST /chat` completes one
   echo turn (the marker is echoed verbatim), then the client is
   deleted — proves the login path the web client uses.
5. `blue-setup --dry-run` exits clean.
6. `gitserver` lane: the in-container sshd answers on :8011 with an
   ssh banner.

## Honest limits

- No DinD — `runtime: docker` agent/secretary runtimes cannot be
  exercised; the image is host-single / host-multi only.
- Workers dispatch real agents only after `blue-setup` auth (the
  echo-backed secagent is the zero-credential default).
- Multi lane: account *homes* persist on the `homes/` host bind
  (`$STATE_DIR/homes` → `/data/homes`), but the OS accounts themselves
  (`/etc/passwd`) live in the container layer — `docker rm` +
  recreate re-provisions them; checkouts survive under `homes/`.
- `vite preview` rebuilds the bundle on each client (re)start — a few
  seconds, deliberate (keeps the served bundle in sync with the baked
  sources).
