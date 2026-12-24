# Docker runtime — containers, gitserver, compose

Optional dockerized stack: agent users, the secagent, the director and
the SMS gateway can run in containers with git crossing the host
boundary only through a shared gitserver. All of this is opt-in via
`agent_config.yaml` `runtime:` keys; the operator docs are canonical:

- `docs/operations/docker-director.md` — director-in-Docker, isolated
  worker networking, director-managed git, credentials/seeding, compose
  lifecycle, ops recipes.
- `docs/operations/docker-secagent.md` — secagent container specifics.
- `docs/operations/gitserver.md` — the shared canonical store.
- `docs/operations/bdocker.md` — Docker-first install + lifecycle.
- `docs/operations/deployment-modes.md` — the four-mode vocabulary this
  runtime is the `docker-multi` member of.

## Pieces

- `docker/agent/` + `bsec/docker.py` (`bsec docker build|up|down|status|
  urls|seed|reset`) — Ubuntu 24.04 agent image with pinned, verified
  Devin CLI; layer-cache-ordered Dockerfiles; `up` auto-builds missing
  images, `--build` replaces changed agent containers preserving named
  volumes. An `agent_users.<name>` entry with `runtime: docker` runs the
  whole agent stack inside ONE `blue-agent-<env>-<user>` container
  (sidecar + agent CLIs self-user + checkouts on named `*-home`/
  `*-projects` volumes); creds + gitserver ssh key arrive via a read-only
  `/run/blue-seed` mount, never baked into the image.
- `docker/gitserver/` — `blue-gitserver`, shared INFRASTRUCTURE (peer of
  Port Keeper): bare repos over ssh, append-only store on a host bind
  mount (`docker/gitserver/repos/`), enrolled `authorized_keys`,
  GitHub as a downstream mirror (`bsec gitserver mirror`).
- `agent.secretary.user.runtime: docker` — the secagent runs in a
  `blue-secagent-<env>` container; the secretary home is bind-mounted at
  the same host path; seeded `credentials.json` carries its identity +
  peer token (file→env→keeper resolution, no live keeper calls inside).
- `agent.secretary.runtime: docker` — the director runs in a
  `blue-director-<env>` container on both the env-owned
  `blue-agent-<env>` bridge and the private `blue-director-<env>`
  net; `bsec docker up` renders
  `~/.config/blue-director/docker/<env>/compose.yaml` + `.env` and runs
  `docker compose -p <env> up -d`. Credentials freeze at `up` into
  per-service `/run/blue-seed/credentials.json`. The gitserver is
  external to every compose project — containers reach it over
  `host.docker.internal:<keeper port>` (there is no shared `blue-agent`
  network anymore; each env declares its own bridge).
- `agent.runner.docker_network: isolated` — protected core, one bridge +
  firewall guard (`docker/worker-guard/`) per worker, egress allowlisted
  to the Internet plus the gitserver's gateway `host:port` only,
  director-initiated sidecar streams, no worker host ports
  (`bsec/docker_network.py`; `docker_subnet_pool`,
  `docker_protected_cidrs`).
- `agent.runner.docker_git: secagent` — workers lose gitserver access
  entirely; each worker's `*-projects` volume mounts rw into the director
  container, making `bluedirector/repo_manager.py` + `scripts/repo/blue-repo`
  the sole repo actor (`prepare`/`publish`/`pull`/`commit`/...).
- `scripts/bdocker/` — Docker-first install + lifecycle (additive;
  `install` seeds Docker-first env configs, `bdocker` Typer app drives
  up/down/status/doctor/logs/env with one service table; envs declaring
  `agent.env_mode: docker-single` dispatch onto the fat-container
  sandbox in `docker/docker-single/` instead — the `docker-single`
  mode member) — `docs/operations/bdocker.md`,
  `docs/operations/docker-single-testbed.md`.
- `docker/release/` — the distributable Blue Director image
  (`ghcr.io/<owner>/blue-director`): the checkout baked at `/opt/blue`,
  real keeper auth, host bind mounts for all durable state (`/data`
  only keeps disposables), in-container gitserver +
  tailscale, `blue-setup` first-run CLI. The build is two-staged:
  `Dockerfile.base` bakes toolchain + all dependencies as
  `ghcr.io/<owner>/blue-director-base` (workflow
  `.github/workflows/release-base-image.yml`, `base-*` tags), and the
  thin `Dockerfile` builds FROM it — only drifting lockfiles re-sync
  (`.github/workflows/release-image.yml`, `v*` tags) —
  `docs/operations/release-image.md`.

## Secretary-side integration

- `BlueRunner.client_for(project)` routes session/repo calls to the
  container sidecar (`BLUEDIRECTOR_DOCKER_SIDECARS` map or `sidecar_url`);
  `start()` sends `plan_content` in-band (containers can't read host
  plan files — `setup_plan` materializes `$PLAN_CONTENT`); checkout
  probing delegates to `repo_status(checkout="all")`.
- Docker agent sidecars are untokened loopback-published (no keeper
  identity inside containers); host-mode users keep the sudo-runas model
  — both kinds coexist.
- Keeper roles: `blue-director/<env>/blue-agent-<user>` +
  `blue-director/shared/blue-gitserver`.
