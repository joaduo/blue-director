# Docker-first deployment — `bdocker`

> **Purpose/ownership** — canonical operator doc for the Docker-first
> install + lifecycle surface (`scripts/bdocker/`): service boundary,
> compose, configuration, lifecycle, ephemeral envs, multi-user hosts.
> Audience: operators using `bdocker` instead of `bdirector`. Does not
> own: container internals (`docs/operations/docker-director.md`,
> `docs/operations/docker-secagent.md`).

`scripts/bdocker/` is the single env launcher — `bdocker -e <env>`
brings up, inspects and tears down every env; the config decides the
mode, not the command. `blue` (`scripts/blue`) is the user-facing front
door over every boot mode — its `up`/`down`/`status`/`env` routes land
here (the routing matrix lives in `docs/operations/deployment-modes.md`).
`bdirector` remains as a thin compatibility
alias (its `-dev`/`-beta`/`-e` spellings and service flags forward to
`bdocker`), `blauncher` is the internal host window engine it delegates
to, and `bdev` is a deprecated alias for `blue env` / `bdocker env`.

```sh
scripts/bdocker/install            # idempotent, no sudo; --check verifies
bdocker -e dev --echo              # bring dev up (agent-free echo director)
bdocker -e dev -S                  # status: health, ports, owners, drift
bdocker -e dev doctor              # config validation + drift, with remedies
bdocker -e dev -k env              # stop the env (shared infra stays)
bdocker env up --ttl 24h           # throwaway keeper-allocated env
bdocker env down                   # release it
```

## Mode routing — the config decides

`bdocker` resolves the env's launch shape once, in
`bdockerlib/modes.py`, from `agent.env_mode` + the `runtime:` keys:

| Config | Mode | Who runs the env |
|---|---|---|
| `agent.env_mode: docker-single` | docker-single | bdocker's fat-container branch (`docker/docker-single/stack.sh`) |
| any `runtime: docker` (secretary / secretary.user / agent_users) | docker-multi | compose for the docker services + `blauncher` for the host windows |
| no docker runtimes, isolated accounts (`agent.secretary.user` and/or host `agent_users`) | host-multi | the whole env delegates to `blauncher --multi-user` |
| neither of the above | host-single | the whole env delegates to `blauncher --single-user` |

Host-mode delegation hands the launcher the REAL `agent_config.yaml`
(`BSEC_AGENT_CONFIG` — never the docker-multi host-view stub), the
keeper port map, the launch-profile dirs (folder / sidecar_dir /
pkeeper_dir — the same `groups:` launch metadata `bdirector` eval'd)
and the bdirector-equivalent flag tail (`--home`, `-p`, `--sidecar`,
`--ts-port`, `--stt-reuse-only`, `--no-seed-grants`, `--reload`,
`--echo`, `--preview`, `--kill-window`, `--pkeeper-reinstall`,
`--supervisor`, `-br`). The launcher's `-s/-b/-r/-k/-S` vocabulary
accepts the canonical service spellings, so ops pass through
untranslated. `blauncher`'s `docker_detect` auto-guess remains only as
the fallback for direct invocation — `bdocker` never relies on it.

`bdirector` maps onto this: bare / `-beta` → `bdocker -e beta`, `-dev`
→ `bdocker -e dev`, `-dev_e2e` / `-e e2e` → `bdocker -e dev_e2e`,
`-pull` → a `git pull` on the selected checkout, `-ls` → the service
table. `--private-sidecar`/`--shared-sidecar` become `--sidecar
private|shared`; `--docker` is a no-op with a note (`runtime:` keys
decide now).

## Service boundary

| Service | Runtime | Scope | Keeper role | Alias |
|---|---|---|---|---|
| Port Keeper | host | shared | `port-keeper` | `pk` |
| STT | host (MLX/GPU) | shared | `stt-server` | `stt` |
| gitserver | docker | shared | `blue-gitserver` | `git` |
| android adb-reverse (optional) | host | shared | — | `and` |
| sidecar (`blue-agent serve`) | host | env / shared | `blue-agent` | `wk` |
| SMS client (optional) | docker | env | `blue-sms-client` | `sms` |
| Telegram client (optional) | docker | env | `blue-telegram-client` | `tg` |
| secagent | docker | env | `blue-agent-secretary` | `sec` |
| director | docker | env | `blue-director` | `dr` |
| workers | docker | env | `blue-agent-<user>` | `dk` |
| voice server | host (audio devices) | env | `voice-server` | `vo` |
| web client | host | env | `blue-web-client` | `web` |
| tailnet publish (optional) | host | env | — | `tail` |

The table lives in `scripts/bdocker/bdockerlib/services.py`. Lookup, group
expansion (`env`, `shared`, `all`), dependency order (start) and reverse
order (stop) are all derived from it. Rows also accept keeper roles and
the host launcher's spellings `agent` and `worker`. `and`/`android` is the shared
`bsec android` adb-reverse supervisor — one instance carries the phone's
fixed device-side port onto the selected env's SMS port; it is optional and env teardown never stops it (its ops
delegate to `bsec android up|down|status`, `adb` is a hard prerequisite).

The voice server is a per-env host service. Each env has its own instance
and port, and voice servers are never shared between envs.

## How it composes

- **Docker env services** go through `bsec docker up|down`, which renders
  `~/.config/blue-director/docker/<env>/compose.yaml` with compose project
  `<env>`. Single containers are managed with `docker start|stop|restart`.
- **Shared Docker infrastructure** goes through `bsec gitserver up|down`.
  `bdocker` detects it by keeper port + ssh probe — never `docker
  inspect`, so a store hosted in another daemon counts the same. A
  plain `bdocker` up **fails fast** when it doesn't answer (it names
  `bsec gitserver up` in the infra owner's checkout plus a `bdocker -e
  <env> doctor` pointer); only an explicit `bdocker -s git` — or the env
  declaring `git` in `env_services` — bootstraps it from this checkout.
- **Per-env sidecar clients** (SMS + Telegram) each ride their own
  compose project outside `bsec docker up`: `bdocker.sms: true` or
  `sms` runs `bsec smsclient up --env <env>` → `blue-sms-<env>` (its
  keeper port is the phone app's listen port, localhost-published —
  the phone reaches it via `adb reverse`);
  `bdocker.telegram: true` or `tg` runs `bsec telegram up --env <env>`
  → `blue-telegram-<env>`,
  and self-skips until the env's `TELEGRAM_BOT_TOKEN` keeper secret
  exists (`blue-director/<env>/blue-telegram-client`).
- **Host services** are launched with `scripts/blauncher`. docker-multi
  envs delegate per-service (`-s vo,web`) with a host-only config view
  through `BSEC_AGENT_CONFIG`, so the launcher manages screen windows
  only and never containers — `bdocker` owns the Docker side. Host-mode
  envs delegate the WHOLE env with the real config; the launcher owns
  every window, sidecar included. The shared/private sidecar scope is
  the launcher's `--sidecar` flag — `bdocker` forwards it and defaults
  it like `bdirector` did (shared when envs share one blue-agent
  checkout).
- **Port Keeper** is always reached over HTTP, using the vendored stdlib
  client. Every bdocker child process gets a private `pkeeper` shim first
  on `PATH` (under the bdocker state dir), so `bsec` and the host launcher
  register and resolve against the shared keeper daemon even when the
  operator's own `pkeeper` is a full CLI that would prefer a local registry
  file. The operator-facing `pkeeper` installation is never modified.

## Configuration

Fixed envs use `~/.config/blue-director/<env>.agent_config.yaml` and
`<env>.config.yaml`. The installer (or `bdocker -e NAME init`) seeds a
Docker-first agent config when the file is absent and never overwrites an
existing one:

```yaml
agent:
  secretary:
    runtime: docker            # director container
    user:
      name: secretary
      path: "/abs/path/inside/your/home"   # bind-mounted secretary home
      repo: "/abs/path/inside/your/home"   # clone source (self-sourced here)
      branch: "dev"
      runtime: docker          # secagent container
bdocker:
  voice: auto                  # auto (macOS + reachable STT) | true | false
  web: true
  sms: false
```

### `env_services` — the env's own service set

A root-level `env_services` list in `agent_config.yaml` (sibling of
`bdocker:`, not inside it) redefines the `env` group token — for a bare
launch, `-s env`, and the env half of `-s all` — in **both** launchers
(`blauncher`'s service table derives from the canonical
`bdockerlib.services` table, so the vocabulary is the same):

```yaml
env_services: [sec, dr, dk, vo, web, tail, sms, and, tg, stt]
```

- Values are service keys, aliases or keeper roles — the same vocabulary
  as `-s` lists — plus the `shared` and `all` group tokens. `env` inside
  the list is rejected as self-referential; an unknown token fails the
  launch loudly.
- Shared members (`stt`, `git`, `and`) ride *up* with the env — e.g. the
  shared adb-reverse supervisor comes up when the env declares `and` —
  but env teardown stays shared-safe: `-k env` / `-r env` never stop them
  (`-k and`, `-k shared`, `-k all` still do).
- Explicit CLI tokens resolve on top: `bdocker -e dev -s env,sms`.
- Selected services keep their hard prerequisite gates and **abort** with
  a clear reason instead of being silently dropped: `dr`/`sec`/`dk` need
  `runtime: docker` on the matching `agent.*` entries, `and` needs `adb`
  on PATH (`bsec android up` prints the platform-tools install hint),
  `sms`/`tg` keep their opt-in/token gates, `vo` degrades without a
  reachable STT.
- It does not subsume the `bdocker:` booleans — those describe docker
  placement/opt-ins separately — and docker runtime placement still comes
  from `agent.*.runtime`.
- Absent → the built-in env set (`sidecar secagent director workers
  smsclient telegram voice client tail`).

The default home is `~/.local/share/blue-director/<env>`. The dockerized
secagent's provisioning needs `agent.secretary.user.repo` even when the home
is already a checkout. `bsec` also checks that `branch` exists in a local
repo. The seeded config points `repo` at the home itself (a *self-sourced*
home). For a self-sourced home, `bdocker` seeds the checkout from
`home-skel/` when it is missing and creates the env `branch` ref when that
is missing. Point `repo` elsewhere (a path or a store ssh:// URL) and
`bsec` clones it into the empty home instead (store URLs use the
`ssh://git@host.docker.internal:<port>/` form inside containers,
`ssh://git@127.0.0.1:<port>/` on the host).

`bdocker doctor` reports one remediation per failure and is mode-aware —
a host-mode config is checked against the host contract
(`agent.secretary.user` presence/home for host-multi) instead of the
docker-runtime contract, and `--static` runs the config-only checks with
no daemons. Live checks cover:

- the Docker daemon and Compose (docker-multi only);
- Port Keeper reachability and role resolution;
- port clashes;
- host processes holding a container's keeper port;
- the gitserver's keeper port (ssh banner probe — never `docker
  inspect`, so foreign-daemon stores pass the same way);
- container image, published port and secagent bind mount;
- config drift;
- the tailnet publication for published envs (CLI resolves, serve
  mounts exist on the env's https port).

Drift detection works like this: each successful `up` records a fingerprint
of the env's two config files and its home under
`~/.local/state/blue-director/bdocker/<env>.json`. A changed config is
reported as drift. Containers are also checked against their keeper-expected
published ports: a container publishing a stale keeper port is drifted even
when its config fingerprint is unchanged. `-r env` recreates the containers,
and `up` never kills running containers silently; when container port drift
is detected, `up` re-runs the compose render so the containers are recreated
onto the keeper-published ports. `bdocker` never edits user config.

### `env_mode: docker-single` — the whole-env fat container

An env can declare `agent.env_mode: docker-single` — then bdocker owns
the whole env as ONE disposable fat container (`blue-ds-<env>`) instead
of a per-service stack: there are no dockerized services to compose; the
container *is* the host. `up` builds/creates/provisions/boots it through
the shared orchestrator (`docker/docker-single/stack.sh` — the same
machinery the `e2e-docker-single.sh` `leg` lane drives); `down`/`-k env`
kills the inner stack and removes the container; `-s`/`-r`/`-k`/`-b`/`-S`
on individual service tokens delegate into the container's inner
launcher (same service vocabulary — `env`/`all` resolve to the
container-level lifecycle). The host launchers refuse the env —
`blauncher`'s docker detection dies on the declared mode.

```yaml
agent:
  env_mode: docker-single
  docker_single:
    inner_users: single        # single | multi — the inner lane
    git: gitserver             # gitserver | local | shared — the inner store
    publish: 127.0.0.1:18022   # web publication; absent → keeper
                               # blue-web-client record (or -p web=)
    # secretary: / users:      # multi-lane seed ({env} placeholders);
                               # docker/docker-single/users.yaml default
```

`bdocker -e <env> init --docker-single` seeds the shape. Extra actions
are the stack's lanes: `build`, `smoke`, `smoke-multi`, `reload`
(in-place restart), `reset` (fresh container, cache volumes kept),
`clean` (down + image + `blue-<env>-ds-*` volumes), `shell`, `exec`,
plus `--multi` (force the host-multi lane) and `--context` (pick a
docker context). The inner env is always a generated sandbox — echo ACP
secretary, NO_AUTH, no voice/STT, no docker runtimes — the outer config
only seeds users/repos (`docker_single.{secretary,users}`) and must
never carry secrets. Full reference:
`docs/operations/docker-single-testbed.md`.

## Lifecycle

- **Default / `up`:** starts the shared prerequisites first (keeper, STT
  when voice is enabled, gitserver, SMS and Telegram when enabled). Then
  it starts the
  Docker env services, waits for director `/health`, and starts the host
  env windows. Host env services that already answer are left alone.
  Publication on the tailnet is part of bring-up, not an extra step:
  `beta` publishes its host services through Tailscale Serve on :443,
  `dev` on :8443. `--no-tailscale` opts out; `--ts-port PORT` chooses a
  different https port. A host env's `bdocker.tailscale` config can
  pin a port (`tailscale: <n>`), pick the default (`true`) or opt out
  (`false`). Linux host envs publish on :443 by default — a headless
  host env is a tailnet server; custom and ephemeral envs elsewhere
  stay unpublished unless `--ts-port` is passed explicitly. The
  `tail` service is the control surface —
  `-s tail` publishes, `-r tail` republishes, `-k tail` unpublishes,
  `-S tail` shows the mounts; the mounts live in tailscaled, so `down`
  removes them (on the port recorded at the last up) even when there is
  no host process to kill.
- **`-s` / `-r` / `-k` / `-b` / `-S [LIST]`:** same flag shape as
  `scripts/blauncher` (the host window engine `bdocker` delegates to).
  - `-k env` stops the whole env.
  - `-k all` also stops shared infrastructure, but only what this user
    owns.
  - `-b dr|sec|dk` runs `bsec docker build` followed by `up --build`.
  - `-b web` builds the bundle.
  - `-b git|sms` rebuilds the shared images.
- **`logs [LIST]`:** runs `docker logs --tail N [-f]` for containers. For
  host windows it prints an attach hint (`bdocker -e ENV -x`).
- **`-br`:** opens the web client once it answers.
- **`-n/--dry-run`:** prints mutating commands without running them.
  Probes still run, and no keeper records are created.
- **`--echo` is per-invocation:** starts and restarts always rebuild
  their launch commands from the current flags, so pass `--echo` on
  every `-s`/`-r` that should keep the echo backend.
- **Recreating after drift:** a drift-triggered recreate (`-r`) always
  restores every configured Docker env container, not only the selected
  ones. Config drift and container port drift both force recreation rather
  than an in-place restart. On the host side, starts never replay a
  recorded launch command: the launcher always rebuilds it fresh from the
  current keeper ports and flags, so a stale record can't resurrect an old
  port.

Destructive cleanup is never part of `down`: it doesn't delete volumes,
wipe the home or reset secrets. Use `bsec docker reset USER` or
`scripts/e2e/e2e-env-reset.sh` for that.

Compatibility flags: on host-mode envs, `--single-user`/`--multi-user`
select the lane for this invocation and `--sidecar private|shared`
fixes the sidecar scope — all three forward to `blauncher` verbatim,
alongside `--supervisor`, `--reload`, `--preview`, `--kill-window`,
`--pkeeper-reinstall`, `--no-seed-grants` and `--stt-reuse-only`. On
docker-multi envs `--single-user`/`--multi-user` are implied (bdocker
always runs as the invoking user) and `--sidecar` is ignored with a
note — it is host-sidecar terminology. `--ts-port` and
`--no-tailscale` govern the tailnet publication in every mode. A
published env
also exports the tailnet allow-lists (`TAILNET_NAME`,
`BLUE_WEB_CLIENT_ALLOW_HOST`, `BLUE_DIRECTOR_ALLOW_ORIGIN`,
`VOICE_SERVER_ALLOW_ORIGIN`) to its host windows and docker children —
an operator's own values always win. On Linux (and inside the release
container) that export stays off; `--ts-port` still works because the
launcher resolves the published hostname from tailscaled itself —
`serve status` first, `status --json`'s Self.DNSName when the mounts
aren't applied yet — and merges it into the client window's
allow-list at build time.

## Ephemeral envs

`bdocker env up` is the ephemeral-env launcher (`blue env` routes here;
the deprecated `bdev` shim aliases it too):

1. It calls `env create blue-director` on the shared keeper. The keeper
   returns a `dev-<hex>` name, ports in a fresh chunk and an env-scoped
   minter key.
2. It stores that state in `<worktree>/.bdocker-env/state.json` (mode
   `0600`).
3. It seeds `~/.config/blue-director/dev-<hex>.*` configs.
4. It starts the env. As with fixed envs, the private `pkeeper` HTTP shim
   goes first on `PATH`; for an ephemeral env the minter key is also passed
   for the launch only.

Ephemeral envs never start Port Keeper, and they reuse the shared STT
without starting it. The home defaults to `<worktree>/.bdocker-home` and
is kept across up/down cycles.

`env down` stops the env's containers and windows, then releases the
keeper env. It also removes the env's configs, compose render, state and
the per-env `docker/seed-*-<env>` dirs, which hold that env's frozen keeper
credentials. Its named volumes are kept and listed. Use
`env down --volumes` to remove them as well.
`env status` shows the env; `env list` lists the keeper's live envs. Fixed
envs are never touched.

## Multi-user hosts (non-owner use)

`bdocker` runs entirely as the invoking user: that user's checkout,
configs, home, state and Docker context. No sudo is involved. On a
host-multi host — where Blue Director already runs under other accounts
(see `docs/operations/dev-as-secretary.md`):

- Shared services are probed by port and health, never by screen session
  or process list. Healthy ones are reused whoever owns them. Ownership
  (`mine`, `foreign`, `unknown`) comes from `lsof` and appears in status
  output.
- A missing shared host service is started only when its port is free and
  this user may own it. Port Keeper is started only by a user with a
  `~/.config/port-keeper/` registry. STT is started only on macOS and
  never with `--stt-reuse-only`.
- A port that is occupied but unhealthy fails with the exact `lsof`
  command and a remap hint.
- Shared containers are attributed by their compose `working_dir` label.
  `-k`, `-r` and `-b` never touch containers or host processes owned by
  another user. They print `not touched` instead.
