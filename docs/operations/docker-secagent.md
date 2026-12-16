# Secagent in Docker — `agent.secretary.user.runtime: docker`

> **Purpose/ownership** — canonical operator doc for running the
> secagent (the secretary's own sidecar) in a container: enablement,
> seed, mounts, home resolution, lifecycle. Audience: anyone enabling or
> debugging `agent.secretary.user.runtime: docker`. Does not own: the
> wider container stack (`docs/operations/docker-director.md`).

The **secagent** — the secretary's own `blue-agent serve` sidecar
behind `agent.secretary.user` (Port Keeper role
`blue-agent-secretary`) — can run inside a `blue-agent-<env>-<name>`
container, exactly like a dockerized dispatched-agent user. The
director, voice server, STT, web client, Port Keeper and the
launch tooling all stay on the host; only the secagent moves.

Absent/`host` = the host modes (host-single / host-multi —
`docs/operations/deployment-modes.md`): the secagent is a screen window
running `blue_agent.cli serve --config <home>/temp/secagent-config.json`
on the host.

```
host ─┬─ voice server ─ STT ─ vite client ─ Port Keeper ─ screen stack
      │      (all unchanged, all loopback as today)
      ├─ bluedirector serve ── BLUEBUTTON_SECAGENT_URL ──┐
      │                                              │ 127.0.0.1:<keeper port>
      └─ docker  ┌ blue-agent-<env>-<secretary> ─────┴───┐
                 │  blue-agent serve :8767               │
                 │  --config /run/blue-seed/…            │
                 │  secretary home  ← bind mount, same   │
                 │    path as the host                   │
                 │  .blue_agent/state ← named volume     │
                 └──────────┬───────────────────────────┘
             blue-agent network │  blue-gitserver (:22)
                     ┌──────────┴───────────┐
                     │  blue-agent-<env>-<user> sidecars (if any)
                     └──────────────────────┘
```

## Enable

```yaml
# <env>.agent_config.yaml
agent:
  secretary:
    user:
      name: secretary
      path: "/Users/myuser/src/secretary-dev-home"  # ABSOLUTE, inside your home
      repo: "/Users/myuser/src/secretary-home"
      branch: "dev"
      runtime: docker        # secagent sidecar in a container
```

For a dockerized secagent the `path` is authoritative and must be an
**absolute path inside the invoking user's home**: the Docker VM
(Colima/Docker Desktop) only shares that tree, so a path outside it
silently mounts a stray directory inside the container and the first
journal write fails later. `bsec docker home --env <env>` prints the
resolved home — the `bdirector` launcher probes it so the servers'
`--home` and the container bind mount always agree, and fails the
launch early when the path escapes your home or an override
(`--home`/`BLUE_SECRETARY_<ENV>_HOME`) disagrees with it. A keeper
launch-profile `home_dir` that disagrees is ignored with a warning.

Then launch as usual — `bdirector -dev` detects the key
(`bsec docker secagent --env dev` prints the configured user name),
brings the container up before any screen window exists, and skips
the host secagent window. A manual bring-up works too — the shared
gitserver must already be up (`bsec gitserver up` once; env `up`
probe-and-reuses it, see `docs/operations/gitserver.md`):

```bash
.venv/bin/python -m bsec docker up --env dev \
    --config /path/to/dev.agent_config.yaml
```

`bsec docker up --no-secagent` (and a start set that excludes
`sec`, e.g. `-s wk,dr,web`) skips the container (and its window).

## What `up` does for the secagent

1. **Home resolution** — config `path` wins; `--home` and
   `BLUE_SECRETARY_<ENV>_HOME` must resolve to the same directory
   (a mismatch errors). The resolved home must live inside the
   invoking user's home, as must a local-path `repo` source. A
   missing home is created; a home that exists but is not a
   directory fails.
2. **Share probe** — a sentinel file is written into the home and a
   throwaway container checks it through a real bind mount, proving
   the daemon sees *this* directory (an unshared path mounts an
   unrelated empty dir inside the VM) and that the workspace owner
   can write it. The probe also reports the uid/gid the mount
   exposes, which can differ from the host stat.
3. **Checkout** — the secretary home is cloned on the HOST while the
   dir is still empty (`repo` + `branch`; store URLs —
   `ssh://git@host.docker.internal:<port>/` or the retired
   `ssh://git@gitserver/` alias — are reached through the published
   loopback port with the enrolled keypair). This must happen before
   the container boots: `serve`
   writes runtime state into the bind mount the moment it starts, so
   a post-start clone could never land in a nonempty dir.
4. **Container** — created with `AGENT_USER=<name>` plus
   `AGENT_UID`/`AGENT_GID` from the probe: the entrypoint creates (or
   adopts/realigns) the account with those ids so the agent user can
   write the mounted workspace — files appear on the host under that
   owner. When the share maps everything to **uid/gid 0** (Colima
   virtiofs shows host files as `root:root` inside the VM), no named
   account can write the mount — the whole stack runs as **root**:
   serve, the spawned CLIs (runas/self-user checks accept euid 0
   under `BLUE_AGENT_DOCKER=1`), and provisioning. Guest-root writes
   map back to the invoking host user. `BLUE_AGENT_DOCKER=1` marks
   the runtime for the lifecycle scripts.
5. **Provisioning** — `setup_secretary_project.sh` runs inside the
   container as the runtime user (`docker exec`, right after the
   container is up): with the checkout already present it just
   asserts the skeleton dirs (`plans/`, `memory/`, `temp/`,
   `.devin/`, `.storage/`, `.blue_agent/`). Idempotent. No
   `bsec user add` is needed: the account lives inside the container.
6. **Reconciliation** — the container carries a config-fingerprint
   label (mounts + non-secret env + port + image id). A stopped
   container with drifted config is recreated (named volumes kept);
   a *running* stale container aborts `up` — recreate it with
   `bsec docker down` or `docker rm -f` so live sessions are never
   killed silently. `up` also warns when the image predates its
   build inputs (`docker/agent/` + the packaged repo dirs) —
   rebuild with `bsec docker up --build`.

## What the container sees

Same `blue-agent` image as the dispatched agents' containers —
`blue-agent serve` running as the mounted home's container-side
uid/gid (or as **root** when the share maps to uid 0, as on
Colima/virtiofs — the only identity that can write the mount; the
agent user is still `useradd`'d for name lookups). Wiring deltas
vs a plain agent_user container:

| Piece | Agent user | Secagent |
|---|---|---|
| Broker config | pushed by the dispatcher | generated by the `bsec config --for secagent` resolver into the seed dir, mounted read-only; `serve --config /run/blue-seed/secagent-config.json` |
| Workspace | `*-home` + `*-projects` volumes, gitserver clones | the **secretary home bind-mounted at the same host path** — sessions edit `plans/`, `memory/`, `.storage/` in place; recorded session dirs stay meaningful across modes |
| State | inside the home volume | dedicated `blue-agent-<env>-<name>-state` volume at `<home>/.blue_agent/state` (`BLUE_AGENT_STATE_DIR`) |
| Port Keeper | none | identity `blue-secretary/<env>/blue-agent-secretary` minted at `up` and seeded into `credentials.json` (`identity` + `identity_key` — no `PKEEPER_IDENTITY`/`_KEY` envs are injected); live fallback reaches the keeper via `host.docker.internal` |
| GitHub push | none (workers never hold GitHub access) | `GH_TOKEN` keeper named secret on `blue-secretary/<env>/blue-agent-secretary` (self-read, keeper-only — never the host env), frozen into the seed and exported at boot only by the secretary role; `gh` reads it natively |
| Worker `*-projects` volumes | rw at the same absolute path (its own checkouts) | mounted **read-only** for inspection — under `docker_git: secagent` the DIRECTOR is the repo actor (rw mounts + the `secagent_<env>_id_ed25519` gitserver key seed it, not the secagent); the secagent holds no gitserver credential and its seed carries no `repo_manager` block — see `docs/operations/docker-director.md` |
| Published port | `blue-secretary/<env>/blue-agent-<user>` | `blue-secretary/<env>/blue-agent-secretary` — `BLUEBUTTON_SECAGENT_URL` on the host keeps working unchanged |

The generated config's `~/…` projects root is rewritten to the
mounted home's absolute parent — inside the container `~` resolves
to `/home/<name>`, not the mounted home. The `repo:` stays as
configured: a local path must also live inside the invoking user's
home to reach the container through the share; an
`ssh://git@host.docker.internal:<port>/…` URL provisions through
the gitserver instead. `setup_user`/`setup_secretary_project` run self-user
inside the container — `setup_secretary_project` does the real
clone+skeleton there, `setup_user`'s checks are PATH-based in this
runtime.

## Commands and lifecycle

| Action | Host mode | Docker mode |
|---|---|---|
| launch | `secagent` screen window | `bsec docker up` (via the launcher) + a `docker-<name>` log-tail window |
| `-r sec` | re-runs the window's recorded command | `docker restart blue-agent-<env>-<name>` |
| `-k sec` / `-k env` | window TERM | `docker stop`/compose down removes the container |
| secagent excluded (`-s` without `sec`) | no window | container skipped (`--no-secagent` on `up`) |
| clean slate | — | `bsec docker reset <name>` (container + home/state volumes — the bind-mounted home itself is never deleted) |
| home probe | — | `bsec docker home --env <env>` prints the resolved home (empty when host-mode) |

`bsec docker users` lists the secagent name alongside dockerized
agent_users; `bsec docker status` shows the container and its
volumes; `bsec docker secagent` is the launcher-facing probe (prints
the user name, exit 1 when host-mode).

## Failure notes

- A `path` (or an explicit home override) outside the invoking
  user's home aborts early — the Docker VM only shares that tree.
  The `~/…` form resolves under the *agent* user's home and fails
  this check for the same reason; use an absolute path inside your
  own home.
- An explicit `--home`/`BLUE_SECRETARY_<ENV>_HOME` that disagrees
  with the configured `path` is a configuration error — the mount
  and the broker's project path are the same directory.
- The share probe fails when the daemon can't see the real home
  (path not in the VM's mounts) or the workspace owner can't write
  it — the diagnostic names which.
- A nonempty home that is not a git checkout is refused (the
  host-side clone needs an empty dir — `serve` fills the mount with
  runtime state as soon as the container boots, so this can only be
  resolved before boot). Move the dir aside or point at a fresh one;
  nothing is deleted automatically.
- A share that exposes the home as uid/gid 0 makes the stack run as
  root inside the container — that's the only writable identity the
  VM gives it; host-side, files still land under the invoking user.
- When sessions fail to spawn with permission errors on `~/.local`
  or the workspace after an image change, the image predates the
  build inputs — `bsec docker up --build` (the fingerprint's image
  id then drifts stale containers into recreation).
- The container inherits `serve`'s auth requirement: without a minted
  `blue-agent-secretary` identity it refuses to boot — `up` warns
  when pkeeper can't mint one.
- A running container created with different mounts/env stops the
  launch with a recreate hint (`bsec docker down` / `docker rm -f`)
  instead of being silently reused.
- Dockerized agent_users and a dockerized secagent are independent —
  mix and match freely; both ride `bsec docker up/down/status`.
- Switching the flag back off is safe: the next launch re-creates the
  host secagent window; `-k env` still removes a stale container.
