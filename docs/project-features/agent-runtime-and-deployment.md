# Agent runtime and deployment

How Blue Director is installed, launched and operated: installers,
stack launchers, environments, remote access and agent-user management.
The deployment-mode vocabulary (`host-single`, `host-multi`,
`docker-multi`, `docker-single`) is canonical in
`docs/operations/deployment-modes.md`; operational detail lives in
`docs/operations/`; Docker pieces are
summarized in `docs/project-features/docker-runtime.md`.

## Install

- `scripts/install` — non-sudo, idempotent bootstrap: `uv sync`,
  `uv tool install ./port-keeper`, `~/.local/bin` symlinks (`pkeeper`,
  `bsec`, `bagent`, `blue`, `bdocker`, `blauncher`, `bdirector`, `bdev`,
  `devservers`) + `git-*` copies,
  `~/.local/lib/screen_stack.sh`, `bsec init` (seeds
  `~/.config/blue-director/` configs), `blueclient` `npm ci`.
  `--check` verifies; `--check-local-bin`/`--install-local-bin` manage
  shell PATHs; `--setup-linux`/`--with-android` invoke consented
  prerequisite setup.
- `scripts/setup/setup_linux_dev_env.sh` — Ubuntu 26.04 prerequisites
  (x86_64 + aarch64): package consent, upfront sudo auth, distro
  uv/pnpm with user-level fallbacks; `--android` adds JDK/archive tools
  (x86_64 only).
- Host-single Linux workflow: `bsec init --single-user` seeds
  current-user configs and dev/beta homes under XDG data storage; no
  account/sudoers provisioning; Linux defaults to dev, no local voice,
  no automatic Tailscale; refuses configs declaring isolated agent
  accounts.
- `blue-smart/scripts/setup_linux_dev_env.sh` — checksum-verified
  Android cmdline-tools, existing SDK/JDK reuse, interactive
  `--accept-licenses`, optional `--write-bashrc`.
- Docker-first alternative: `scripts/bdocker/install` + `bdocker` —
  `docs/operations/bdocker.md`.

## Stack launcher

- `bdocker -e <env>` (`scripts/bdocker/`) is the single env surface —
  `bdockerlib/modes.py` routes the env's config to a mode
  (host-single / host-multi / docker-multi / docker-single) once; see
  `docs/operations/bdocker.md` for the routing table. `bdirector`
  (`scripts/bdirector`) is a thin alias mapping its legacy spellings
  (`-dev`/`-beta`/`-e`, `-S/-k/-r/-s/-b`, `-ls`, `-pull`) onto `bdocker`.
- `scripts/blauncher` is the host window engine
  `bdocker` delegates to — the whole env for host modes, the host-window
  subset for docker-multi. It runs
  one `screen` (or daemon-supervisor) session per env, one window per service:
  voice `vo`, director `dr`, worker sidecar `wk`, secagent `sec`, web
  `web`, docker `dk`, plus shared `stt`, `pk`, `git`,
  `sms`. The service vocabulary derives from the canonical
  `bdockerlib.services` table — one `SVC_TABLE` view drives
  `-s/-b/-r/-k/-S` ops, group expansion (`env`/`shared`/`all`) and
  dispatch order.
- Ports come from Port Keeper (`blue-director/<env>/<role>`) —
  mandatory, no fallback table. For host envs `bdocker` resolves them
  itself and passes `-p vo=…,dr=…,wk=…,sec=…,web=…,stt=…,sms=…`
  plus `--home` + the launch-profile dirs (the keeper `groups:` launch
  metadata `bdirector` eval'd) to the launcher.
- `-k env` is whole-session teardown; single-service stops leave the
  window shell alive; shared services warn and ignore `-e`; another
  user's shared service is refused. Restarts rebuild the command fresh
  (`.pgid` marker + `.hist` command seeding per window).
- `-x [SVC]` attaches to the session; with a service token it targets
  that service — `screen -x -p <window>` when it has a screen window,
  `docker logs -f` for container-backed services (a dockerized
  secagent/director, `git` → `blue-gitserver`), `tail -f` for file
  logs (`and` → `~/.config/blue-director/android-reverse.log`) and
  daemon-backend window logs. Ctrl-C exits the follow. A bare `-x` on
  the daemon backend tails `$SESSION-*.log`. `-S` lists `git`/`and`
  among the shared probes (report-only; `-S and`/`-S git` echo the
  `bsec` reports).
- Supervisor backend `--supervisor auto|screen|daemon`
  (`SCREEN_STACK_BACKEND`): `auto` probes screen, else detached `setsid`
  processes + pidfiles + `~/.cache/blue-director/logs/`.
- Per-env wiring rides env vars exported per window:
  `BLUEBUTTON_AGENT_URL`, `BLUEBUTTON_RUNNER_URL`,
  `BLUEBUTTON_SECAGENT_URL`, `BLUEBUTTON_STT_URL`,
  `BLUEBUTTON_VOICE_PORT`/`BLUEBUTTON_AGENT_PORT`, `BLUEDIRECTOR_ENV`,
  `PKEEPER_GROUP`/`PKEEPER_ENV`, `BLUE_REPO_{SHA,BRANCH,DATE,DIRTY}`.
- Shared `blue-agent` sidecar session when both envs use the same
  sidecar repo (`--sidecar shared`); shared `blue-stt` session every
  env's voice server points at via `BLUEBUTTON_STT_URL`.
- `scripts/blue` — the unified front door: one flag surface routing to
  `bdocker` (host/docker modes), `docker/release/stack.sh` (release),
  the `scripts/e2e/` lanes (`blue test`) and `bdocker env` (`blue env`);
  any unrecognized command forwards verbatim to `bsec` (`blue user
  add` is `bsec user add`; `blue bsec …` is the explicit hatch).
  Routing matrix: `docs/operations/deployment-modes.md`.
- `scripts/bdev` — DEPRECATED alias for `blue env`: ephemeral
  per-worktree stacks allocated from Port
  Keeper `envs` (keeper-generated `dev-<hex>` names, fresh port chunks,
  env-scoped minters, TTL + reap); canonical doc
  `docs/operations/ephemeral-dev-envs.md`.
- `dev_e2e` — resettable live-e2e twin of `dev`
  (`scripts/e2e/e2e-env-reset.sh`); canonical doc
  `docs/operations/dev-as-secretary.md` (also covers the dev stack under
  the `secretary` user and the daemon supervisor backend).

## `bsec` — agent-user CLI

- `bsec/` (`~/.local/bin/bsec` → `uv run python -m bsec`). Every noun
  is also reachable through the `blue` front door — `blue user list`
  is `bsec user list`; automation keeps calling `bsec` directly.
- `bsec user add` creates dedicated agent OS users (hidden, nologin,
  `blueagents` primary group, `/usr/local/libexec/blue-agent/` libexec,
  args-pinned sudoers); `--is-secretary` marks secretary users;
  `user setup`/`user list`/`user doctor` (`--fix` repairs libexec,
  sudoers, `safe.directory`, group perms); `user runas <name> CMD...`
  runs a command as the agent via interactive sudo.
- `bsec project add|rm|list` — mint (`agent.projects.skeleton` or
  packaged `skeleton/`), import, adopt (`--adopt`: register a repo
  already on the store — pushed by hand or by another env — without
  minting/cloning/pushing; requires `<name>.git` with a `main`
  branch) or empty-create (`--empty`: no seed commit, so real
  history can be pushed/imported later without an unrelated-history
  merge; `repo_url` on the existing registration is the late import,
  accepted only while the store repo stays empty) the canonical
  repo onto the shared gitserver store,
  optional GitHub mirror via `agent.projects.github`,
  `--canonical gitserver|host` (`host` = legacy `repos_root` escape
  hatch), `--template`.
- `bsec init`, `bsec config` (`--for secagent` exports the secagent's
  one-user `agent_users` JSON for `blue-agent serve --config`),
  `bsec docker|gitserver|smsclient|android` (see docker-runtime +
  `docs/operations/gitserver.md`; `android`/`and` is the SMS phone's
  adb-reverse supervisor — `docs/project-features/blue-sms.md`).
- `scripts/migrate-to-blue-director` — one-shot rename for machines
  that still carry pre-rename `blue-secretary` state (no runtime
  compat exists: the code only ever reads `blue-director`). Dry-run by
  default, `--yes` applies: moves `blue-secretary` dirs under
  `~/.config`, `~/.local/share`, `~/.local/state`, `~/.cache` to
  `blue-director` and rewrites `blue-secretary`/`BLUE_SECRETARY`
  tokens inside them plus the Port Keeper vault
  (`registry.yaml`/`port_keeper.yaml` — path-valued keys like
  `folder:`/`home_dir:` are reported for manual review). Client
  credentials don't survive: the H1 realm moved to
  `blue-director:1`, so stored passwords get re-entered once.
- Config resolution: `--config` > `BSEC_AGENT_CONFIG` >
  `~/.config/blue-director/[<env>.]agent_config.yaml`.
- Isolation design: `docs/reference/devin-acp-second-user.md`; macOS
  node/pnpm provisioning for agent users is shared machine-level
  (Homebrew + group pnpm store).

## Remote access and network gates

- Both launchers publish each env through Tailscale Serve on its own
  HTTPS port as part of bring-up — `bdirector` and `bdocker` both
  default `beta` to :443 and `dev` to :8443 (`/` → vite, `/agent` →
  secretary, `/voice` → voice server — the paths the vite proxy already
  uses, and `/agent` is mounted whenever the director answers, even
  dockerized). `--no-tailscale` skips; `--ts-port` overrides the port;
  `-k env` removes the mounts; the `tail` service republishes
  (`-s tail`/`-r tail`) and inspects (`-S tail`). Custom and ephemeral
  envs publish only on explicit `--ts-port`; Linux never publishes.
  Every server listens on loopback only.
- Host/Origin allow-lists (one env var per service, comma-separated,
  `.suffix`/`*` wildcards, loopback always allowed):
  `BLUE_WEB_CLIENT_ALLOW_HOST` → vite `server.allowedHosts`;
  `BLUE_DIRECTOR_ALLOW_ORIGIN`/`VOICE_SERVER_ALLOW_ORIGIN` →
  `bluedirector/net_access.py` `OriginGate` (ASGI, HTTP + WS);
  `PKEEPER_SERVER_ALLOW_ORIGIN` → Port Keeper. Requests without `Origin`
  (phone app, bus clients, curl) pass. A `--ts-port` env merges the
  published tailnet hostname into the client Host list AND the
  director/voice Origin lists — the launcher reads it from
  `tailscale serve status`, or `status --json` before the mounts
  apply, when building those windows (so the release container, where
  bdocker's `allow_env` stays off, accepts the tailnet URL without a
  manual export).
- `host_sleep` secretary tool — `bluedirector/host_sleep.py`
  (`POST /tools/host_sleep`): optional `wake_at` registers a
  `wakeorpoweron` pmset alarm via `sudo -n pmset schedule` before
  sleeping; the detached sleep is logged to
  `<home>/.storage/host-sleep.log`.
  `sudo scripts/setup/setup_wake_schedule.sh` installs the args-pinned
  sudoers fragment (once per stack user).
- Service authentication (Bearer tokens, `user:H1`, grants, seeds):
  `docs/project-features/port-keeper.md`.
