# Deployment modes

> **Purpose/ownership** — canonical vocabulary for *where services run*
> and *how many isolation units* a deployment has. Every doc, comment,
> help string and dispatch names one of these four modes — nothing else
> is a deployment mode (env names, sidecars, keeper roles are all
> orthogonal). Audience: anyone touching install, launch or config code.

## The two axes

A mode name is `<where>-<units>`:

- **where** — `host`: services run as host processes (screen windows or
  detached `setsid` daemons under the supervisor backend); `docker`:
  services run as containers under `runtime: docker`.
- **units** — `single`: one OS uid runs everything; `multi`: work is
  split across isolation units (dedicated OS accounts behind sudoers,
  or one container per service).

| Mode | Meaning |
|---|---|
| `host-single` | Host processes, one uid — `bsec init --single-user`, the launcher's `--single-user`. The Linux default; also the `dev` stack under `secretary` (ephemeral `blue env`/`bdocker env` stacks follow their config). |
| `host-multi` | Host processes, isolated OS accounts — `bsec user add` + args-pinned sudoers (`docs/reference/devin-acp-second-user.md`); the macOS `beta` stack. |
| `docker-multi` | Per-service containers — `runtime: docker` on `agent.secretary` (director), `agent.secretary.user` (secagent) and/or `agent_users.<u>` (workers); launched by `bdocker` (`docs/operations/bdocker.md`) or the host launchers' docker bring-up (`docs/operations/docker-director.md`). |
| `docker-single` | One fat container acting as the whole host — declared by `agent.env_mode: docker-single` and owned by `bdocker -e <env>` (build/provision/boot/kill delegate to `docker/docker-single/stack.sh`); `scripts/e2e/e2e-docker-single.sh` is the pinned `leg` lane (`docs/operations/docker-single-testbed.md`). |

The **release image** (`docker/release/`, `ghcr.io/<owner>/blue-director`)
is a *distribution*, not a fifth mode: it packages host-single (default)
or host-multi (`BLUE_INNER_USERS=multi`) inside one pull-and-run
container — see `docs/operations/release-image.md`. Its end-user
installer/manager is `docker/release/blue` (reached through
`docker/release/blue.sh`'s `curl | bash`) — a different file from the
`blue` shim despite sharing the installed name.

**One front door, one launcher, four shapes.** `blue` (`scripts/blue`)
is the user-facing shim: one flag surface over every boot mode — it
only *routes*, each scope keeps its own engine. `bsec` is the
provisioning/admin engine (`scripts/bsec`, `python -m bsec`): agent
OS users, projects, the shared gitserver, the docker-multi compose
stack, the SMS/Telegram client legs and config seeding/queries.
`bdocker -e <env>` is the single env launcher for every host/docker
mode — the env's
`agent_config.yaml` picks the shape
(`scripts/bdocker/bdockerlib/modes.py`: `env_mode: docker-single` →
docker-single; any `runtime: docker` → docker-multi; isolated accounts
→ host-multi; otherwise host-single). `blauncher` is the host window
engine `bdocker` delegates to — the whole env for host modes (with the
real `agent_config.yaml`), the host-window subset for docker-multi —
not a user-facing command. `bdirector` is a compat alias that forwards
its legacy spellings to `bdocker`; `bdev` is a deprecated alias for
`blue env`. `blauncher` is the only host launcher — the frozen bash
`run_blue_director.sh` it ported is retired.

### The `blue` routing matrix

| Command | Routes to |
|---|---|
| `blue up|down|status|doctor|logs|init [-e ENV]` | `bdocker -e ENV <action>` — config decides the mode |
| `blue up --mode host-single|host-multi` | `bdocker -e ENV --single-user|--multi-user` |
| `blue … --mode docker-multi|docker-single` | `bdocker -e ENV` (`runtime:` keys / `env_mode:` declare it) |
| `blue … --mode release [--dev]` | `docker/release/stack.sh` (`up`/`dev`, `update`, `status`, `restart`→`reload`, `logs`, `shell`, `exec`, `build`, `smoke`, `setup`, `clean`) — the shim records the boot lane in `~/.local/state/blue-director/blue/` so follow-ups don't restate `--dev`/`--name` |
| `blue restart [LIST]` | `bdocker -e ENV -r LIST` (default `env`) / release `reload` |
| `blue sync [STAGE]` | `stack.sh dev-sync` (release dev containers only) |
| `blue test fast|live` | `e2e.sh --fast` / `e2e-live.sh <env>` (host modes) · leg lane up+smoke+down (docker-single) · `release-e2e.sh fast|live` (release) |
| `blue test leg|live-env|reset` | `e2e-docker-single.sh`, `e2e-live.sh <env>`, `e2e-env-reset.sh <env>` |
| `blue env up|down|status|list` | `bdocker env` — ephemeral keeper envs (`bdev` aliases here) |
| `blue <noun> …` (anything unrecognized) | `bsec <noun> …` verbatim — `user`, `project`, `gitserver`, `docker`, `smsclient`, `telegram`, `android`, `config`, `env-services`, `env-mode`. `blue bsec …` is the explicit hatch for a noun a blue verb shadows (`blue bsec init`, since `init` routes to bdocker). |

Mode-specific flags map once: `--users single|multi` →
`--single-user`/`--multi-user` (host) / `--multi` (docker-single) /
`--inner-users` (release); `-e` → `bdocker -e` / `stack.sh --env`
(`BLUE_ENV`); `--name`/`--image`/`--state-dir`/`--config-dir` → the
stack.sh spellings; `blue -n` prints the delegation without running it.
stack.sh's own flags (`--dir`, `--publish`, `--no-mounts`, …) aren't
shim flags — placed after the verb they forward verbatim (`blue up
--mode release --dir ~/blue-director-data`).
On the bsec fallthrough only `-e` is honored — mapped onto bsec's own
`$BLUEDIRECTOR_ENV` rather than joining the argv (a positional tail
like `bsec user runas <name> CMD…` would swallow it); the other
selection flags are rejected, and internal callers (provision
scripts, container entrypoints, bdocker/blauncher internals) keep
invoking `bsec`/`python -m bsec` directly — the shim is a front door
for humans and agents, not a replacement inside automation.

## Per-mode invariants

- **host-single** — no `bsec user add` accounts, no sudoers fragments;
  the director, secagent and every spawned session run as the invoking
  uid. A config that declares isolated accounts is refused at launch
  (`bsec config --single-user` fails closed). Inside `blue-agent` the
  broker calls this "legacy mode" (no `agent_users` configured) —
  sessions spawn as the broker's own uid.
- **host-multi** — each dispatched agent is a dedicated nologin OS
  account in `blueagents`, reachable only through args-pinned sudoers
  libexec (`bsec user runas`, `/usr/local/libexec/blue-agent/*`). The
  secagent is one such account (`agent.secretary.user` → `secretary`
  for dev, `secretary-beta` for beta).
- **docker-multi** — each dockerized service is its own container on
  the env's compose project. **Containers never get a Docker socket**
  (or `NET_ADMIN` — the worker guard is the single exception and it is
  not a user-facing service). Voice, web, Port Keeper, STT and the
  launch tooling stay host processes — docker-multi is a hybrid, not
  an all-container mode.
- **docker-single** — the testbed form: the whole env is one
  disposable fat container — a sandbox (echo ACP secretary, no
  secrets, `runtime:` keys stripped, no DinD). `bdocker` owns the
  container lifecycle end-to-end; the host launchers refuse the env
  (`blauncher`'s docker detection dies on `env_mode: docker-single`).
  The inner lanes are config-declared: `agent.docker_single.
  {inner_users: single|multi, git: gitserver|local|shared}`.

## Cross-mode invariants

- **Shared services are probed by port, never owned.** Port Keeper,
  the shared STT, the gitserver and the shared sidecar are detected by
  health probe on their keeper port whoever launched them: a healthy
  answer means reuse, a free port means this user may start one, a
  taken-but-unhealthy port aborts.
- **Env teardown never stops shared.** `-k env` / `down` touch only
  the env's own services; shared infra needs `-k shared` / `-k all`
  and even then only what this user owns.
- **Flags stay flags.** `--single-user`, `runtime: docker`,
  `env_services`, keeper roles/envs and env names are spelled as-is —
  the mode names live in prose, comments and help text, not in CLI or
  config spelling.

## Testability matrix

| Mode | Verification lanes |
|---|---|
| `host-single` | `tests/test_linux_install.py` (init/export validation, disposable homes); `tests/test_blauncher.py` (launcher unit suite incl. `--single-user` + docker-plumbing mapping); Playwright e2e `scripts/e2e/e2e.sh` (real director + echo secagent, throwaway home, current uid — `blue test fast`); `scripts/e2e/test_install_docker.sh` (real installer, disposable Ubuntu container). |
| `host-multi` | `tests/test_users_isolation.py`, `test_users_safe_directory.py`, `test_users_node.py` (mocked sudo/dscl — provisioning, sudoers pinning, isolation audit); `blue-agent/tests/test_agent_users.py` (broker agent-user mode); **docker-single `--multi`** — `e2e-docker-single.sh up --multi && smoke-multi` runs the real `bsec user add` + sudoers + per-uid spawn path in the fat container and asserts the session uid; the `beta` stack is the live exercise. |
| `docker-multi` | `tests/test_bdocker.py` (bdocker lifecycle, non-owner coexistence); `tests/test_docker_runtime.py`, `test_secagent_docker.py`, `test_gitserver.py`, `test_docker_network.py`, `test_isolated_compose_docker.py`, `test_repo_manager.py`; opt-in `BLUE_GUARD_DOCKER_TEST=1` real-container test; the `dev_e2e` env + `scripts/e2e/e2e-live.sh dev_e2e` (resettable dockerized env — `docs/operations/dev-as-secretary.md`). |
| `docker-single` | `tests/test_bdocker.py::TestDockerSingle` (config schema + dispatch, RecordingRunner); `docker/docker-single/stack.sh` — `up` provisions a fat ubuntu:24.04 container + boots the env inside it (`smoke` gate: director `/health`, published web client, one echo turn, gitserver-lane ssh banner); `up --multi` + `smoke-multi` add the host-multi lane (real `bsec user add` accounts, per-uid echo spawn). Driven by `bdocker -e <env>` on `env_mode: docker-single` envs or by the `e2e-docker-single.sh` `leg` lane (`blue test fast --mode docker-single`). Requires a host-side docker daemon; no DinD inside. |
| release image *(distribution)* | `docker/release/stack.sh build` + `up` + `smoke`; `scripts/e2e/release-e2e.sh fast|live` (`blue test fast --mode release`); `scripts/e2e/release-manager-e2e.sh` — `docker/release/blue` manager mechanics against a toy image (no real image build). |

`tests/test_blue.py` covers the `blue` shim itself — flag parsing,
per-mode delegation argv, the release lane file and the `bsec`
passthrough — with no real services.
