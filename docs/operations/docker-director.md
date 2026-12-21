# Director-in-Docker runtime — ops

> **Purpose/ownership** — canonical operations doc for the dockerized
> stack: compose orchestration, isolated worker networking,
> director-managed git, credential seeding, lifecycle mapping, ops
> recipes. Audience: anyone operating or changing the container runtime.
> Does not own: the gitserver (`docs/operations/gitserver.md`), secagent
> container specifics (`docs/operations/docker-secagent.md`), the
> Docker-first launcher (`docs/operations/bdocker.md`).

The whole container side of a stack is one rendered **docker compose**
project per env plus a shared project for the gitserver — which is
shared infrastructure owned by `bsec gitserver` (a peer of
Port Keeper, started once; see `docs/operations/gitserver.md`). Env `up`
probe-and-reuses it and fails fast when it isn't running.
`bsec docker up --env dev` renders `compose.yaml` + `.env` under
`~/.config/blue-director/docker/` and runs `docker compose -p <env>
up -d`. Which services exist is config-driven:

- `agent.runner.agent_users.<u>.runtime: docker` →
  `blue-agent-<env>-<u>` sidecar containers (unchanged contract).
- `agent.secretary.user.runtime: docker` → `blue-secagent-<env>` — the
  secretary's own sidecar, replacing the host secagent window.
- `agent.secretary.runtime: docker` → `blue-director-<env>` — the
  `bluedirector serve` server itself, replacing the host agent window.

Voice server, STT, web client, Port Keeper and the launch tooling stay
on the host. Absent/`host` runtime keys = the host modes
(`docs/operations/deployment-modes.md`) — nothing changes.

```
host ─┬─ voice server ─ STT ─ vite client ─ Port Keeper ─ screens
      │      (all unchanged, all loopback as today)
      └─ docker
   blue-agent net (shared)          blue-director-<env> net (private)
   ┌──────────────────────────┐     ┌───────────────────────────────┐
   │ blue-gitserver :22       │     │                               │
   │ blue-agent-<env>-<user>  │◄────┤  blue-director-<env>  :8766   │
   │   sidecars :8767         │     │    (on BOTH networks)         │
   └──────────────────────────┘     │  blue-secagent-<env>   :8767  │
                                    └───────────────────────────────┘
```

- `blue-agent` (shared network): gitserver + per-user sidecars + the
  director — it dials their sidecars by container name
  (`BLUEDIRECTOR_DOCKER=1` mode in the dispatcher).
- `blue-director-<env>` (per-env network): director + secagent only.
- The director attaches to **both** networks. In the default `legacy`
  topology above, workers can reach its shared-network HTTP interface;
  authentication, not the second network, is the access barrier.

## Isolated worker networking (opt-in)

Select `agent.runner.docker_network: isolated` only after planning the
shared-service migration. `legacy` remains the default; there is no
automatic downgrade from isolated mode if enforcement fails.

The isolated topology uses a `blue-control-<env>` core for director,
secagent and Gitserver, and a `blue-worker-<env>-<user>` bridge for each
worker. Director and Gitserver also join each worker bridge. A trusted
`blue-guard-<env>-<user>` container installs a stateful firewall; the worker
shares its network namespace but cannot administer it. Director-initiated
sidecar API calls and streams are allowed, including return traffic;
worker-initiated connections to the director are denied. Blueclient still
uses the director and needs no direct worker port.

Worker egress permits public Internet and Gitserver TCP port 22 — under
`docker_git: secagent` the Gitserver rule disappears entirely (see below).
Private,
link-local, tailnet, metadata and other reserved IPv4 destinations are
blocked, except the specific Gitserver SSH endpoint. IPv6 egress is blocked.
DNS uses the container resolver. `agent.runner.docker_protected_cidrs` adds
explicitly protected destinations, including public addresses of trusted
reverse proxies; operators must list approved ingress endpoints that are
not discoverable as host interface addresses. Unrestricted public Internet
is not an exfiltration-prevention policy.

`agent.runner.docker_subnet_pool` defaults to `172.16.0.0/12`; networks use
stable /24 allocations, checked against Docker networks and host/VM routes.
The shared `network-inventory.json` preserves all registered environments'
Gitserver attachments under a launch lock. Once this inventory exists,
`legacy`-networked launches refuse to overwrite it. Stop the affected environment
before removing a configured worker. Registered networks are retained;
there is no automatic destructive network garbage collection.

Before the first isolated launch for an environment, the host saves the
previous shared/environment Compose files, dotenv files and any previous
network inventory under `docker/before-isolation/<env>/`. The snapshot
directory is private (0700), files are 0600, and later launches do not
overwrite it. Treat this backup as sensitive. Rollback is an explicitly
approved, coordinated operation, not an automatic fallback.

Isolated mode requires a Docker director, authentication, live host-side
Port Keeper credential refresh and complete seeded service/peer tokens.
Worker seeds use `seed-<env>-<user>` paths so dev and beta cannot overwrite
each other's frozen tokens. Its guard image builds automatically when missing or
with `--build`. Each isolated `up` recreates guards and workers together to
avoid stale network namespaces, interrupting any active worker sessions but
preserving their named volumes. Guard health checks verify installed rules;
startup refuses to succeed if guard policy or namespace identity is wrong.
Only Colima is integration-validated so far; native Linux requires its own
validation and Docker Desktop is not currently accepted by macOS preflight.

The dedicated `secagent_<env>_id_ed25519` Gitserver identity seeds the
DIRECTOR (its `/run/blue-seed/gitserver_key`), never the secagent.
This phase does not change workers' Git read/write permissions or
introduce a privileged push service.

### Director-managed git (`agent.runner.docker_git: secagent`)

Phase 2 removes gitserver access from workers entirely — opt-in, and
valid only with `docker_network: isolated` plus a dockerized secagent
(`bsec docker up` fails fast otherwise):

- **No key, no egress rule** — worker seeds drop
  `gitserver_key`, and the guard policy omits the `gitserver`
  host:port entry so the iptables allow rule is absent (verified by
  `--check`). There is no shared network to keep the store off of —
  workers reach it (or can't) purely by egress policy.
- **The director is the sole repo actor.** Each worker's
  `*-projects` volume mounts into the director container rw at the
  *same absolute path* it has inside the worker — linked-worktree
  `gitdir:`/`commondir` metadata stores absolute paths, so checkouts
  the director creates are exactly what the worker sees. The secagent
  mounts the same volumes **read-only**: journals and checkout state
  stay readable for inspection, with no write power and no gitserver
  credential of its own.
- **Every op is a bash script** — `scripts/repo/blue-repo` (baked into
  the director image as `/usr/local/bin/blue-repo`) implements
  `prepare`/`publish`/`pull`/`commit`/`status`/`unmerged`/`archive`/
  `cleanup`/`delete-merged` with args mirroring the old `/repo/*`
  endpoint params, one JSON result on stdout, a
  `{"code","message","status"}` JSON error on stderr.
  `bluedirector.repo_manager.RepoManager` is a thin caller over it — the
  same operation a human can run by hand inside the container
  (`docker exec blue-director-<env> blue-repo ...`).
- **Dispatch flow** — before `create_session`, the runner's
  `_repo_prepare` calls `RepoManager.prepare` in-process: clone (if
  missing), fetch (every dispatch), then resolve the checkout — a
  pinned `<project>-N`, an `auto` parallel worktree, or the main
  checkout. The worker's `setup_project` step swaps to
  `scripts/setup_project_managed.sh`: assert the checkout exists and
  re-inject agent rules — no clone attempt on a container that cannot
  reach the remote.
- **Publish flow** — `repo_sync agent_to_source` call sites (drawer
  sync/merge/merge-and-sync, the LLM `repo_sync` tool) route to
  `RepoManager.publish`, which pushes only the named refspec to
  `<project>.git` on the core-net gitserver after checking the remote
  tip is an ancestor (ff-only; the gitserver's `denyNonFastForwards`
  backs it). A live session in the checkout refuses the push. A
  publish whose `target_ref` is the repo's default branch also runs
  post-merge cleanup on the checkout (the `post_merge` result field):
  land on the default branch fast-forwarded to the store tip and drop
  the pushed LOCAL branch — `refs/heads/<user>/<branch>` + the
  `session/*` tag stay on the gitserver as the record. `blue-repo
  cleanup` is the standalone form (`--branch` candidates), and the
  merge-and-sync drawer's publish/merge order exists because the
  merge's cleanup deletes the local branch the namespaced publish
  resolves — publish runs first.
- **Finish flow** — a worker's successful turn ends with a
  `__FINISH_PLAN__` marker (`branch`/`status`/`head` yaml; the
  contract lives in `blue-utils/prompts/rules/`). `_finalize` parses
  it into `AgentDispatch.finish`; `Secretary.notify_dispatch` then
  publishes the declared branch through the same `RepoManager.publish`
  and plants an annotated `session/<blue_id>` tag on the pushed head
  via the `blue-gitserver-tag` wire verb — the session -> branch ->
  commits link the secretary's `repo_refs` tool serves; the
  annotation records the producing agent, model, dispatch id and
  plan. A missing marker or a failed publish/tag degrades to a note
  on the finish turn, never a raised failure.
- **Isolations** — git ops serialize per worker volume; the managed
  user/project allowlist is built by the director from the pushed
  `agent_users` config (docker entries only), so a worker sidecar
  never sees it. Checkout names are confined strictly inside the
  mounted root (`..`/separators refused).
- Git inside the mounted volume runs as the checkout's file owner via
  `gosu` when the script runs as root — clones keep the worker uid's
  ownership and never trip `safe.directory`. The gitserver ssh key is
  staged per-uid under container-private `/tmp`.

Workers keep committing locally exactly as before; only remote
operations moved. Host (non-docker) projects are unaffected — their
sidecars answer the same `/repo/*` verbs as always (host runtimes route
director-side calls through the same `blue-repo` script).

Migration needs no data motion: existing worker `*-projects` volumes
keep working — the director writes into the same volume at the same
paths, and the keyless reseed removes the stale `gitserver_key` from
both worker and secagent seeds. A worker's `origin` stays
`ssh://git@host.docker.internal:<port>/<p>.git` and simply fails
closed (no ssh key, no egress allow); the host pull path
(`ssh://git@127.0.0.1:<port>/<p>.git`) and
`bsec docker seed` are unchanged.

The guard requires `NET_ADMIN`; workers explicitly drop `NET_ADMIN` and
`NET_RAW` and use `no-new-privileges`. Neither gets a Docker socket or host
networking. This is container networking isolation, not a separate-kernel
sandbox. Keep production migration separate from the disposable tests:

```bash
docker build -t blue-worker-guard docker/worker-guard
BLUE_GUARD_DOCKER_TEST=1 .venv/bin/python -m unittest tests.test_worker_guard_docker -v
```

The test creates only uniquely named synthetic containers/networks, uses no
production seeds or homes, and does not modify host-global firewall rules.
It exercises directional streaming, public egress, blocked private paths,
missing worker network privileges, and guard process failure/restart.

## Credentials — seeded at `up`, live for the rest

`bsec docker up` freezes credentials into each service's read-only
seed mount (`/run/blue-seed`) before containers start; the seed answers
first and the keeper (`PKEEPER_SERVER_URL` → `host.docker.internal`) is
reached live only for what the file doesn't cover, authenticated with
the seeded `identity_key` (docker injects no `PKEEPER_IDENTITY`/`_KEY`
envs — envs are inherited by child processes and readable via
`docker inspect`, the file stays 0600 on a read-only mount).

Seeding works for **non-owner launchers** too: each read tries the
file-owner `pkeeper credential` first, then falls back to minting the
*reading* role's identity (`pkeeper identity` — a scoped minter such
as `blue-director/<env>/launcher` is enough, no registry ownership)
and presenting it to the running daemon's `POST /credentials`.
Self-reads need no grant: the own token is read as the role, each
peer token as that peer, secrets as the role (the `shared/<role>`
copy under its `g/shared/<role>:*` grant). Human-client verify needs
no seed at all — it always goes live to `/clients/verify`.

Gates fail **closed**: a server with no resolvable credential refuses
every non-public request (HTTP 401 / WS close 4401) — the director
refuses to boot without any credential path, the blue-agent sidecars
answer 401 until a token resolves. Open mode is explicit only:
`--no-auth` / `BLUEDIRECTOR_NO_AUTH=1` (the director, which
`bsec docker up --no-auth` extends to the sidecars as
`BLUE_AGENT_NO_AUTH=1`), `blue-agent serve --no-auth` /
`BLUE_AGENT_NO_AUTH=1`.

Each service's `credentials.json` carries:

- `identity` + `own_token` — the service's keeper role token.
- `peer_tokens` — tokens for the roles it calls (the director gets
  `blue-agent`, `blue-agent-secretary` and every `blue-agent-<user>`;
  Bearer parity for inter-sidecar calls).
- `secrets` — API keys (`GROQ_API_KEY`, `DEVIN_API_KEY`, …)
  snapshotted from `up`'s environment/keeper (own role per-env →
  `shared` mirror → host env).
  GitHub identities are **keeper-only**: they skip the host env and
  any foreign mirror, because the host's `GITHUB_TOKEN`/`GH_TOKEN` is
  usually the operator's own token. There are two:
  - `GITHUB_TOKEN` (director only) is the repo-creation PAT. It goes
    in `blue-director/<env>/blue-director`. `bsec/projects.py` uses
    it when `agent.projects.github.token_file` is unset (token_file >
    `$GITHUB_TOKEN` > authed `gh`).
  - `GH_TOKEN` (secagent only, never in the worker `AGENT_SECRETS`)
    is the secretary's push identity. It goes in
    `blue-director/<env>/blue-agent-secretary`, and `gh` reads it
    natively.
  Both are self-reads, so they need no grant:
  `port-keeper secret set <group>/<env>/<role> <NAME>`. At the
  operator-facing entry points (`blue-setup` prompts,
  `.env.release-e2e`) they appear under destination-scoped names —
  `GITHUB_TOKEN_DIRECTOR` and `GH_TOKEN_SECRETARY` — which map onto
  these unchanged keeper slots.
- `identity_key` — the role's keeper identity key (`pkeeper identity
  g/e/r`, minted on first use; **director + secagent only, never
  workers** — their egress guard drops the keeper route anyway). It
  authenticates the live keeper calls: `POST /clients/verify` for
  every human login (the vault never discloses client hashes, so
  password rotations apply instantly) and `POST /credentials` for
  unseeded tokens/secrets. Precedence is seeded
  file → `PKEEPER_IDENTITY_KEY` env. As sensitive as `own_access_token`
  — the file stays 0600 + read-only mount. `up` warns when pkeeper
  can't mint it.

Boot check: with auth enabled, a director that has no usable identity
key (seeded or env) logs `CLIENT
AUTH UNAVAILABLE` — every human login would 401; a docker sidecar with
no token and no key logs `AUTH UNAVAILABLE …` — its gate refuses every
non-public request until a token resolves. Skipped under
`BLUEDIRECTOR_NO_AUTH=1`.

Resolution order inside containers is **file → env → keeper**
(`bluedirector/keeper.py`, `blue-agent/blue_agent/netaccess.py` — both
share the seeded layer). The seed dir also carries the gitserver ssh
key (director + agents; the secagent gets it under `docker_git:
secagent` — it is the sole repo actor) and
cherry-picked CLI auth files under `home/`.

The director resolves each Docker user's `blue-agent-<user>` peer token
when creating its sidecar client, including during the initial config push.
The authenticated client is then reused for capability checks, repo status,
and dispatch. An HTTP 401 does not by itself mean the sidecar image is old.

The seed is host-readable state under
`~/.config/blue-director/docker/seed-*` — treat it like
`registry.yaml` (0600 files).

## What each container sees

**Director** (`blue-director-<env>`):

| Mount | Purpose |
|---|---|
| `<home>:<home>` (same path) | secretary home — plans/, memory/, `.storage/` stay host-visible |
| Resolved active config files → `/home/secretary/.config/blue-director/<name>` | `<env>.config.yaml` read-only, `<env>.agent_config.yaml` read-write, optional `local.env` read-only |
| `blue-director-<env>-git` → `/srv/blue/git` | scratch clones (`BLUE_GIT_WORKSPACE`) for merge detection |
| `seed-director-<env>:ro` → `/run/blue-seed` | credentials.json + gitserver key |

Configuration mounts resolve host symlinks without changing them. Only the
selected files are exposed, not the configuration directory or target
repository. `--config` / `BSEC_AGENT_CONFIG` selects the host agent config
mounted at the director's environment-specific agent config path. Required
files for the selected environment must exist and resolve to regular files;
validation happens before image builds or Compose startup. Host permissions
must allow the director's UID/GID to write the agent config; no permissions
are changed automatically. Project administration writes this file through
the director; the secagent uses `secretary-tools` over HTTP and receives no
agent configuration mount.

Rerun `bsec docker up` after changing a symlink target. If an editor replaces
a mounted file atomically, recreate the director container to refresh its
file bind (for example, `docker-compose -p dev -f
~/.config/blue-director/docker/dev/compose.yaml up -d --force-recreate director`).
In-place edits remain visible through the existing bind.

The director normally runs as `secretary` using the workspace's container-side
UID/GID. If the requested non-root UID already belongs to an image account,
that account is renamed to `secretary`. For Colima shares mapped to `0:0`,
the director runs as container root, matching the secagent's existing
behavior; `HOME` remains `/home/secretary` so config and SSH paths are stable.

Env: `BLUEDIRECTOR_DOCKER=1`, `BLUEDIRECTOR_ENV`, `AGENT_PORT=8766`,
`SECRETARY_HOME/UID/GID`, `BLUE_GIT_WORKSPACE`,
`BLUEBUTTON_RUNNER_URL`/`BLUEBUTTON_SECAGENT_URL` (container-name URLs
when siblings are dockerized, `host.docker.internal` otherwise),
`PKEEPER_*` fallback. Passthrough when set on host:
`BLUEDIRECTOR_BACKEND`, `GROQ_API_KEY`, `BLUEDIRECTOR_NO_AUTH`,
`BLUE_DIRECTOR_ALLOW_ORIGIN`. Publishes `127.0.0.1:<keeper
blue-director port>:8766`.

**Secagent** (`blue-secagent-<env>`): agent image + `AGENT_USER=<name>`
+ home bind mount same-path + `BLUE_AGENT_CONFIG=/run/blue-seed/
secagent-config.json` + dedicated state volume + seeded
`secretary_url` in `home/.config/blue-director/` so
`secretary-tools` inside reaches the sibling server. **No gitserver
key, no `blue-agent` network.**

For agent containers running as root on `0:0` VM shares, root's passwd home
is aligned with the named agent's persistent home. Session wrappers derive
`HOME` from passwd, so this keeps CLI authentication and the seeded
`secretary_url` visible instead of accidentally looking under `/root`.

**Agent users** (`blue-agent-<env>-<user>`): unchanged —
`blue-agent` net, home/projects volumes, gitserver key, published
sidecar port.

## Behavioral deltas inside the director container

- **Checkout probing is delegated for every agent user** —
  `_checkout_infos`/`projects_overview`/`checkout_gate` call
  `repo_status(checkout="all")` on each project's owning sidecar
  (docker users → container name; host users → the env sidecar port).
  Host-side `git` probes are bypassed — the container cannot see host
  paths.
- **Secretary git = scratch workspace only** — plan_queue merge
  detection clones canonical `repo:` sources into `/srv/blue/git`
  (`git_workspace.scratch_checkout`). Local-path `repo:` sources return
  None → fail-closed "not merged".
- **No host repo access at all** — the gitserver is canonical; host
  checkouts are just clones whose `origin` is the store URL the user
  pulls by hand (`ssh://git@127.0.0.1:<gport>/<project>.git` — `git
  remote set-url origin` on an existing checkout, or clone fresh).
- **`host_sleep` is unavailable** — dropped with the host runtime.

## Commands

```bash
bsec gitserver up                 # shared git infra ONCE (all envs reuse it)
bsec docker build                 # images: gitserver + agent
bsec docker up   --env dev        # render compose + seeds, up -d
                                  # (needs the gitserver running — it is
                                  #  probe-and-reused, never created)
             [--build]            # rebuild images first
             [--home DIR]         # secretary home (secagent:
                                  #  must equal config `path`)
             [--no-secagent]      # skip the dockerized secagent
             [--echo] [--no-auth] # testing: echo backend / open gates (director + sidecars)
bsec docker down  --env dev       # compose down for the env project
             [--gitserver]        #  + the shared gitserver project
bsec docker status [--env dev]    # compose ps per project + volumes
bsec docker users --env dev       # dockerized agent_users (+secagent)
bsec docker secretary --env dev   # exit 0 iff agent.secretary.runtime=docker
bsec docker secagent  --env dev   # dockerized secagent's user name
bsec docker home      --env dev   # resolved secretary home (docker runtimes)
bsec docker urls      --env dev   # {user: sidecar URL} JSON (keeper ports)
bsec docker seed <project>        # publish a host repo to the gitserver
```

Image layer caching: the agent and director Dockerfiles put every
expensive layer (apt, the node and uv binaries, the Claude Code npm
install, the Devin CLI download, and the director's locked dependency
`uv sync`) ahead of the repo sources. A rebuild after a source-only
change therefore re-runs only the venv/editable install and the steps
after it. The director stages `.context/manifests/` (just
`pyproject.toml`, `uv.lock` and the local packages' `pyproject.toml`)
for the dependency layer, and `.context/blue/` for the sources. The uv
image is pinned (`UV_IMAGE` build arg) rather than `:latest`.
`RUN --mount=type=cache` keeps npm/uv downloads between rebuilds, which
needs BuildKit (the `docker buildx` plugin; on macOS,
`brew install docker-buildx`). Without it, `bsec docker build` warns
and builds a copy of the Dockerfile with the mounts stripped (staged
as `.context/Dockerfile.legacy`). Layer order still caches in that
case; only the download caches are lost.

Rendered files (inspect, don't edit):

```
~/.config/blue-director/docker/
  gitserver/                      the shared store's state — repos/
                                  (the /srv/git bind mount),
                                  authorized_keys (enrollment file),
                                  remotes.yaml (mirror upstreams)
  shared/compose.yaml + .env      gitserver + blue-agent network
  <env>/compose.yaml + .env       secretary + secagent + agent services
  seed-*/                         per-service seeds (credentials.json,
                                  gitserver_key, home/, secagent-config.json)
  gitserver_id_ed25519[.pub]      stack keypair (generated by `up`,
                                  enrolled via `bsec gitserver grant`)
```

## Lifecycle mapping (launcher)

`scripts/blauncher` auto-detects the three runtime keys from the
env's `agent_config.yaml`; `bdirector` passes flags through:

| Flag | Docker effect |
|---|---|
| launch | `bsec docker up` before any window — failure aborts; dockerized services get `docker logs -f` windows (`docker-director`, `docker-secagent`, `docker-<user>`) |
| `-k env` | `bsec docker down --env` before the screen kill and port sweep |
| `-r dr` | `docker restart blue-director-<env>` + `/health` wait |
| `-r sec` | `docker restart blue-secagent-<env>` |
| `-r dk` | `docker restart` every dockerized container |
| `-b dk` | passed to `bsec docker up --build` |
| `-k git`/`-r git` | `bsec gitserver down` / down+up — the shared store survives |
| `--echo` / `BLUEDIRECTOR_NO_AUTH=1` | forwarded as `--echo`/`--no-auth` |
| `--home` | forwarded — must equal the config `path` when the secagent is dockerized |

A dockerized secretary/secagent never gets a host window — only the
log tail. The host `BLUEDIRECTOR_DOCKER_SIDECARS` map is only for a
host-mode secretary; the container resolves sidecars by name.

## Home resolution

Secagent dockerized: `agent.secretary.user.path` is authoritative
(must live inside the invoking user's home — the VM share boundary).
Server-only dockerized: `--home` > `BLUE_DIRECTOR_<ENV>_HOME` >
keeper launch profile `home_dir`. `bsec docker home` prints the
effective value; `bdirector` aligns its `--home` with it.

## Ops recipes

- **Upgrade**: `bdirector -<env> -b dk` — image rebuild + compose
  recreate (`up` auto-builds when a needed image is missing).
- **Reset scratch**: `docker volume rm blue-director-<env>-git`
  after `down` — clones re-seed on demand. Home bind mount untouched.
- **Logs**: `docker logs -f blue-director-<env>` (or the launcher's
  `docker-director` window).
- **Health**: `curl http://127.0.0.1:<port>/health` (public, polled by
  `up`).
- **Auth**: seeded `credentials.json` carries identity + peers +
  identity_key — the gate verifies human logins live via
  `POST /clients/verify` with that key. Without
  pkeeper on the host at `up` time there is no seed; the container
  then boots only with `BLUEDIRECTOR_NO_AUTH=1`.

## Failure notes

- `no compose implementation` → install the compose plugin or
  `docker-compose` (setup scripts cover it).
- `secretary home unknown` → `--home` / `BLUE_DIRECTOR_<ENV>_HOME` /
  launch-profile `home_dir`.
- `… outside the invoking user's home` → the Docker VM only shares
  `$HOME`; repoint `agent.secretary.user.path`.
- Container up, `/health` silent → `docker logs blue-director-<env>`
  (missing env configs, an unknown/removed secretary backend such as
  `gemini`, a store-mode conflict, or a
  keeper-dependent boot with no seeded credentials and no
  `--no-auth`).
