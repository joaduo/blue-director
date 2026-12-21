# docker-single testbed

> **Purpose/ownership** — canonical operator doc for the `docker-single`
> deployment mode: one fat `ubuntu:24.04` container that *is* a Linux
> host, running either the host-single stack (`blauncher
> --single-user`) or the host-multi stack (`blauncher --multi-user`,
> real `bsec user add` OS accounts) against the bind-mounted checkout.
> Audience: agents and operators testing deployment/launch work
> end-to-end without touching real envs. Vocabulary:
> `docs/operations/deployment-modes.md`.

## Two ways to drive it

**An env declares it** — `agent.env_mode: docker-single` in
`<env>.agent_config.yaml` makes `bdocker -e <env>` own the fat
container (`blue-ds-<env>`): `up` builds/creates/provisions/boots it,
`down` kills the inner stack and removes the container, the service
ops delegate into the container's inner launcher, and the extra
actions (`build`, `smoke`, `smoke-multi`, `reload`, `reset`, `clean`,
`shell`, `exec`) are the stack's lanes. The host launchers
(`blauncher`/`bdirector`) refuse the env outright — bdocker owns it.

```yaml
agent:
  env_mode: docker-single
  docker_single:
    inner_users: single          # single | multi (inner lane)
    git: gitserver               # gitserver | local | shared
    # publish: 127.0.0.1:18022   # web publication; absent → keeper
                                 # blue-web-client record (or -p web=N)
    # secretary: / users:        # multi-lane account seed ({env}
                                 # placeholders allowed) —
                                 # docker/docker-single/users.yaml
                                 # is the fallback
```

```sh
bdocker -e sandbox init --docker-single   # seed the config shape
bdocker -e sandbox up                     # build + provision + boot
bdocker -e sandbox smoke                  # single-lane gate
bdocker -e sandbox -k dr                  # stop the inner director
bdocker -e sandbox -S                     # container state + inner -S
bdocker -e sandbox status dr              # same, scoped
bdocker -e sandbox logs dr                # inner director window log
bdocker -e sandbox -x                     # bash inside (docker exec -it)
bdocker -e sandbox reset                  # fresh container (cache volumes kept)
bdocker -e sandbox clean                  # down + image + blue-<env>-ds-* volumes
bdocker -e sandbox doctor                 # config + daemon + container checks
```

`--multi` forces the host-multi inner lane for that `up`/`reset`
(overrides `docker_single.inner_users`); `--context` picks a docker
context; `-p web=N` overrides the publication for that invocation.

**The fixed `leg` lane** — `scripts/e2e/e2e-docker-single.sh` is a
thin wrapper over the shared orchestrator
(`docker/docker-single/stack.sh`) that pins env `leg` and the
historical `127.0.0.1:18022` publication. Every stack command passes
through unchanged — it's the CI/dev lane that needs no config:

```sh
scripts/e2e/e2e-docker-single.sh up && scripts/e2e/e2e-docker-single.sh smoke
scripts/e2e/e2e-docker-single.sh up --multi && .../e2e-docker-single.sh smoke-multi
```

`blue test fast --mode docker-single` (or `blue test leg`) runs the
same lane as up + smoke + down from the unified front door.

## Requirements

- A **host-side** docker daemon (colima or any reachable daemon) — the
  lane needs `docker` on the host's PATH. Dockerized agent workers
  have no socket, so the orchestrator must run it under host-single or
  a host `agent_user`.
- No DinD inside by design: `runtime: docker` cannot be exercised
  there. The inner modes are host-single (default) and host-multi
  (`inner_users: multi`, in-container `useradd`).
- The preflight warns when the colima profile behind the active
  context has < 4 GiB (uv sync + vite want headroom) and prints the
  resize command.

## The inner env (always a sandbox)

Whatever the outer config says, `provision.sh` generates the inner
env sandbox-shaped: echo ACP secretary (deterministic verbatim
replies), `BLUEDIRECTOR_NO_AUTH=1` opens every gate, stt/tts disabled,
file-mode Port Keeper with canonical port pins, `env_services: [sec,
dr, wk, web]` — the director, its private blue-agent worker, the
secagent (echo) and the vite web client. Every `runtime:` key from a
seed is stripped — no DinD. The outer config is only the seed
carrier; **never put secrets in it** — the sandbox has none and must
not gain any.

Only the web client is published (`docker_single.publish`, or the
env's keeper `blue-web-client` record, or `-p web=`). Inside:
director `:8766`, private blue-agent `:8767`, secagent `:8771`,
vite `:5177`.

## `inner_users` — the account-model lanes

- `single` (default) — host-single shape: no isolated accounts, every
  session runs as root.
- `multi` — `provision-multi.sh` drives the REAL host-multi deploy
  path: `bsec user add` (useradd, the `blueagents` group, libexec
  wrappers, args-pinned sudoers, per-type home-setup scripts), then
  `blauncher --multi-user`. The multi-lane seed comes from
  `agent.docker_single.{secretary,users}` in the outer config —
  `{env}` placeholders substitute the env name — falling back to
  `docker/docker-single/users.yaml`. The generated inner
  `<env>.agent_config.yaml` carries `agent.secretary.user` +
  `runner.agent_users` with host runtimes only.
- The stack still runs as root — multi means the *agent-session uids*
  are isolated: the secagent spawns the echo ACP through `sudo -n -u
  <env>-secretary` + the libexec wrapper, exactly like a real
  host-multi `devin acp` spawn. `smoke-multi` asserts the uid.
- Honest limits: worker accounts are provisioned but never exercised
  — worker agents need real auth the sandbox never carries. Root
  invoking sudo ignores the args pin, so the sudoers fragments are
  verified to exist/parse but the uid is what confines the session.

## `git` — the canonical-store lanes

The multi lane's seed repos and the secretary workspace clone route
through one of three inner stores:

- `gitserver` (default) — the sandbox runs its own canonical store
  *inside the container*: plain `sshd` (the shared store's
  `sshd_blue.conf` policy — `AllowUsers git`, key-only, forced command
  through `git-serve`) + the `blue-gitserver-*` verbs installed from
  `docker/gitserver/` onto a `git` user with its bare store at
  `/srv/git`, listening on `127.0.0.1:8011` (pinned as
  `shared/blue-gitserver` in the inner keeper). Root's in-container
  key is minted and enrolled during provision, so `bsec user add`
  clones go through the same ssh + forced-command path as a real
  deployment — no DinD, the dedicated `docker/gitserver` image is not
  used. `smoke` asserts the ssh banner.
- `local` — plain `git init` canonical repos under `/root/src`
  (the pre-store-lanes behavior). Secretary/worker `repo:` entries
  stay local paths.
- `shared` — opt-in: inner `repo:` entries point at the host's shared
  gitserver (`ssh://git@host.docker.internal:<port>` —
  `docker_single.git_port`, else the shared `blue-gitserver` keeper
  record) via `--add-host host.docker.internal:host-gateway` and a
  mounted ssh identity (`docker_single.ssh_identity` — enrolled on the
  store with `bsec gitserver grant`). The lane never seeds the shared
  store — repos must already exist there. Never a silent default.

## Layout

- `docker/docker-single/Dockerfile` — `ubuntu:24.04` + git,
  openssh-server, python3, `uv`, Node 22 + pnpm, build-essential,
  ffmpeg, screen, lsof, jq.
- `docker/docker-single/stack.sh` — the env-parameterized
  orchestrator (build/up/smoke/smoke-multi/reload/reset/down/clean/
  shell/exec/status/logs). `bdocker` and `e2e-docker-single.sh` both
  drive it; `DS_*` env vars mirror its flags.
- `docker/docker-single/provision.sh` — in-container bootstrap: the
  real `scripts/install`, the inner sandbox configs, file-mode keeper
  pins, the git lane, `docker-single.env` lane state (rewritten via
  `docker/lane-env.sh`, which preserves keys provision doesn't own).
- `docker/docker-single/provision-gitserver.sh` — the in-container
  store lane (git user, `/srv/git`, sshd on `:8011`, root key
  enrollment).
- `docker/docker-single/users.yaml` + `provision-multi.sh` — the
  host-multi lane's fallback seed + provisioning (outer
  `agent.docker_single.{secretary,users}` overrides the seed).
- `docker/docker-single/launch.sh` — in-container launcher wrapper;
  `up` calls it, `-r env` reloads, `-k env` stops, `-S` reports —
  always in the provisioned lane.
- `scripts/e2e/e2e-docker-single.sh` — the fixed `leg` lane.

Container `blue-ds-<env>`; named toolchain volumes `blue-<env>-ds-*`
(`/src/.venv`, `blue-agent/.venv`, `port-keeper/.venv`,
`blueclient/node_modules`, uv/npm caches) shadow the bind mount so a
Linux toolchain never clobbers the host checkout. `reset` keeps them
(repeat boots are cheap); `clean` drops them.

## smoke — the gate

1. `GET 127.0.0.1:8766/health` inside the container answers
   `{"ok":true}`.
2. `GET http://<publish>/` from the host answers the vite page — the
   `BLUE_WEB_CLIENT_BIND=0.0.0.0` knob in
   `blueclient/vite.config.ts` widens vite's bind so the published
   port reaches it.
3. `POST /conversations/new` then `POST /chat` with a
   `docker-single-smoke-<ts>` marker — the echo agent echoes the text
   verbatim, proving a full turn (director → secagent ACP → reply).
4. Under the `gitserver` lane: the in-container sshd answers on
   `:8011` with an ssh banner.

`smoke-multi` = `smoke` + uid assertion: after the echo turn it reads
`ps -eo uid,args` in-container and requires the spawned `echo-acp acp`
proc to run under `id -u <env>-secretary` (the `sudo -n` parent is
filtered out), then runs `launch.sh -S env` as the env-scoped health
report.

## Agent walkthrough

Typical loop for deployment work — through bdocker on a seeded env,
or the pinned `leg` lane:

```sh
scripts/e2e/e2e-docker-single.sh up        # once (build included if missing)
# …edit code on the host — /src is the same checkout…
scripts/e2e/e2e-docker-single.sh reload    # bounce the stack on the new code
scripts/e2e/e2e-docker-single.sh smoke     # verify
scripts/e2e/e2e-docker-single.sh logs dr   # follow the director's window log
scripts/e2e/e2e-docker-single.sh exec bdirector -e leg -S   # raw stack status
scripts/e2e/e2e-docker-single.sh down      # done
```

Window logs live at `~/.cache/blue-director/logs/bluebutton-<env>-<svc>.log`
inside the container (`logs agent|secagent|sidecar|client` follows
one; bare `logs` follows all).

## Not covered (later milestones)

- `cycle N` restart harness for the self-restart supervisor work.
- Secret injection (`-e` whitelist from host `local.env`,
  `--secret K=V`) for real-agent/STT lanes; stub STT.
- Multi-lane worker dispatches (worker agent_users are provisioned
  but need real agent auth to exercise).
- Per-key ssh enrollment for inner worker accounts on the
  `gitserver` lane (only root/the orchestrator is enrolled today —
  enough for `bsec user add` clones; worker-side pushes would need
  their own keys).
