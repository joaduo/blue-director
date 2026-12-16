# Dev env under the `secretary` user

> **Purpose/ownership** — canonical operator doc for the dev stack under
> the `secretary` unix user: layout, one-time setup, run/iteration loop,
> daemon supervisor backend, live-e2e auth seeding, the resettable
> `dev_e2e` env. Audience: anyone running or resetting the dev stack.
> Does not own: ephemeral worker envs
> (`docs/operations/ephemeral-dev-envs.md`), feature summaries
> (`docs/project-features/agent-runtime-and-deployment.md`).

The `dev` env of Blue Secretary runs entirely as the `secretary` unix
user — the same user whose home hosts beta's secretary home. Secretary
can start, restart and stop it without sudo and without touching the
infra owner's processes.

Workers who need their own throwaway stack (one per worktree) use
`bdev` instead — see `docs/operations/ephemeral-dev-envs.md`.

## Layout

| What | Where |
|---|---|
| Code (own clone) | `/Users/secretary/src/blue-secretary-dev` — `origin` = `/Users/myuser/projects/blue-secretary` (the agents' checkout, group `blueagents`) |
| Secretary home | `/Users/secretary/projects/dev` (`<user>/projects/<env>`, like beta) |
| Configs / secrets | `~secretary/.config/blue-secretary/dev.config.yaml`, `dev.agent_config.yaml`, `local.env` |
| Ports (Port Keeper) | `blue-secretary/dev/*`: voice 8020, director 8021, web client 8022, sidecar 8023, secagent 8024, blue-hud (opt-in — `bdirector -dev -s hud`) · `blue-secretary/shared/stt-server` 8010 |

The old per-env home `/Users/secretary-dev/projects/dev` (one unix user
per env) is superseded. It held no memory and only two test plans, so
nothing is migrated.

## One-time setup (as `secretary`)

```sh
/Users/myuser/projects/blue-secretary/scripts/setup/setup_secretary_dev.sh
$EDITOR ~/.config/blue-secretary/local.env   # GROQ_API_KEY (optional)
```

The script is idempotent. It clones, runs `uv sync`, and links
`~/.local/lib/screen_stack.sh` plus `~/.local/bin/{pkeeper,bdirector}`
into the clone. It also creates the home and seeds the host-single dev
configs (`bsec init --env dev --single-user`).

## Running

```sh
bdirector -dev            # start (reuses shared services that answer)
bdirector -dev -s hud     # also start the opt-in BlueHUD window
                          # (pnpm dev on the dev/blue-hud keeper port)
bdirector -dev -S         # status
bdirector -dev -k env     # stop — only secretary's own session/processes
```

How it works across users:

- **Port Keeper**: the infra owner's daemon on `:3000` is reached over HTTP. The
  `pkeeper` in secretary's `~/.local/bin` is `port_keeper/client.py` run
  as a CLI (`get`/`register`/`launch`/`list`/`identity`/`credential`).
  `scripts/install` detects the client install (`server_url:` in
  `~/.config/port-keeper/port_keeper.yaml`) and keeps it that way —
  `pkeeper` links to `client.py` and the owner-only `port-keeper`
  entry points are not installed; the `port-keeper` CLI itself also
  routes through the daemon in client mode, so a local
  `registry.yaml` is never authoritative here. The launcher minter
  key's scope must cover the env being brought up
  (`blue-secretary/dev_e2e/*` for dev_e2e) — that is what authorizes
  `bsec docker up` to mint each service's `identity_key`.
  For service auth, secretary's own `~/.config/port-keeper/port_keeper.yaml`
  needs `server_url:` plus the launcher `master_key:` (the same key as
  `master.key` in the infra owner's `registry.yaml`) — that is what `pkeeper
  identity` presents when `bdirector` mints the stack's identity keys.
  The keeper owner also seeds the `grants:` block once (`port-keeper
  grant …`, registry-owner only) so the services can read each other's
  access tokens; without either, services refuse to boot (unless
  `BLUEDIRECTOR_NO_AUTH=1` is set explicitly).
- **Launch profile**: the keeper's `blue-secretary/dev` profile points at
  `/Users/myuser/src/blue-secretary`, which secretary can't read.
  `bdirector` then ignores the profile's code paths and uses its own
  checkout (`BLUE_SECRETARY_DEV_DIR` forces a path; `BLUE_SECRETARY_DEV_HOME`
  forces the home).
- **Single-user (host-single)**: the home is inside secretary's
  `$HOME`, so `bdirector` adds `--single-user`. The dev secagent runs
  sessions as secretary itself and needs no sudoers.
- **Shared services** (port-keeper, `blue-stt`, the shared sidecar):
  another user's screen sessions and (on macOS) their `lsof` entries
  are invisible, so the stack launcher probes the port instead. If
  the health URL answers, the service is reused. If the port is free,
  secretary starts its own session (a `blue-stt` started by secretary
  serves beta too). If the port is taken but unhealthy, the launch
  aborts. Status shows foreign listeners as `pid ? (other user)` and
  `blue-stt=external`.
- **Tailnet**: `bdirector -dev` publishes dev's host services through
  Tailscale Serve on :8443 as part of bring-up (beta is :443) — the
  mounts live in tailscaled, so `bdirector -dev -k env` unpublishes them
  even though there is no local process to kill. `--no-tailscale` skips
  the publication; `-s tail` republishes and `-S tail` shows the mounts
  and their backend reachability.

## No screen: the daemon supervisor

macOS's `/usr/bin/screen` (4.00.03) can't create sessions for a
service user with no login session. Its SCREEN daemon dies at once and
silently, without creating the socket. `scripts/blauncher` (and
`run_port_keeper_server.sh`) therefore pick a supervisor backend with
`--supervisor auto|screen|daemon`. The default `auto` spins a
throwaway `screen -dmS` and uses screen only if its socket appears.
For `secretary` it falls back to `daemon`:

- Each service is a detached `setsid` process: its own session and
  process group, reparented to launchd, no terminal. `-k env` applies
  the same TERM → grace → SIGKILL teardown to those groups and never
  touches other users' listeners.
- PIDs (plus the process start time, against PID reuse) are kept in
  `~/.cache/blue-secretary/screen-sessions/<session>@<svc>.pid`, next
  to the `.hist` files. The `.hist` files still hold each service's
  launch command for a manual rerun.
- Output is appended to `~/.cache/blue-secretary/logs/` — one file per
  session and service: `bluebutton-dev-voice.log`, `-agent`,
  `-sidecar`, `-secagent`, `-client`, plus `blue-stt-stt.log` and
  `blue-agent-serve.log` for shared services secretary starts. Each
  start writes a timestamped banner with the command. A log over 10 MB
  is renamed to `.log.1` at the next start.
- A port-keeper started by secretary logs to
  `~/.cache/screen-stack/logs/port-keeper-serve.log` (pidfile in
  `~/.cache/screen-stack/run/`), the lib's defaults.
- `-S` reports `bluebutton-dev=up(daemon)` and, per service, the
  listener `pid` plus the pidfile's `proc`. Foreign listeners still
  show as `pid ? (other user)`.
- There is nothing to attach to. `bdirector -dev -x` prints the log
  paths. Follow them with:

  ```sh
  tail -f ~/.cache/blue-secretary/logs/bluebutton-dev-*.log
  ```
- A crashed service just exits; there is no window left to restart it
  from. `-S` shows it down, and `-k env` followed by a start brings it
  back.

Why not a LaunchAgent: `launchctl bootstrap user/<uid> <plist>` fails
with `5: Input/output error` for a service user without a login
session (also seen with a regular login user, which hits the same screen failure), even
though the `user/<uid>` domain prints as active. The only form that
works there is `launchctl submit`, which is deprecated. The
detached-pidfile backend needs no plists, works the same on Linux, and
keeps the existing kill/status semantics. The main user's GUI session still
gets screen through `auto`. Force a backend with
`--supervisor screen|daemon` (passed through by `bdirector`) or
`SCREEN_STACK_BACKEND`.

## Secretary backend

The secretary always runs on a coding agent hosted by the secagent
sidecar (`agent.secretary.backend: blue-agent`, also what `auto`/unset
means). The Gemini backend was removed — a config or
`BLUEDIRECTOR_BACKEND` still naming `gemini` makes `serve` exit 1 with
a clear error. `--echo`/`--e2e` remain explicit testing overrides.

A home whose conversation store was written by the old Gemini backend
(`records` era) hits the store-mode conflict on boot: the error names
the fix — move the conversations dir aside (`mv <dir> <dir>.gemini`)
and restart. Nothing is migrated.

## Iteration loop

1. Dispatch the change to an agent. The agent commits in
   `/Users/myuser/projects/blue-secretary`.
2. As secretary: `git -C ~/src/blue-secretary-dev pull --ff-only`
   (or `bdirector -dev -pull`).
3. Restart: `bdirector -dev -k env && bdirector -dev`.

## Live e2e (Playwright against the running env)

`scripts/e2e/e2e-live.sh dev` runs `blueclient/e2e-live` against the
*running* stack — the real client on its keeper port, the real
director and auth gate behind it. Nothing is spawned or wiped; the
only write is one normal prompt into the current conversation. Ports
are read with `pkeeper get` (never registered) and the runner fails
fast when the client or director isn't listening.

Human-client auth uses an e2e client minted once per env user:

```sh
# 1. Pick a password, derive H1 — pure hashing, works anywhere:
H1=$(printf %s "$PASS" | port-keeper client hash e2e)
#    (or: printf 'blue-secretary:1:e2e:%s' "$PASS" | shasum -a 256 | cut -d' ' -f1)

# 2. The registry owner stores it, scoped to the env:
printf %s "$H1" | port-keeper client set dev/e2e 'blue-secretary/dev/*'

# 3. Keep the on-wire credential + optional plaintext locally (0600):
printf '{"user":"e2e","h1":"%s","password":"%s"}\n' "$H1" "$PASS" \
  > ~/.config/blue-secretary/e2e-auth.json
```

The suite seeds `{user, h1}` into `localStorage['blueclient.auth']`
before app scripts run — a returning session, no password on disk
needed by the browser. `password` is optional: only the login-modal
spec types it (it skips when absent). `E2E_ENV` and `E2E_AUTH_FILE`
override the env (`dev` default) and the file path. `pkeeper client
set` writes the keeper's vault — that is the infra owner's
registry, so step 2 runs as the keeper owner; `hash` is local and
needs nothing.

## dev_e2e — a resettable env for e2e-live

Two lanes for live-env e2e: `dev` stays the persistent env
(dogfooding, non-destructive specs over accumulated state) and
`dev_e2e` is its disposable twin — same checkout, own secretary home,
keeper env, compose project, containers and volumes. Its whole point
is being reset: kill, wipe state, relaunch, run the suite. The name
uses an underscore, not a hyphen — `BLUE_SECRETARY_DEV_E2E_*` shell
overrides must stay exportable.

| What | Where |
|---|---|
| Secretary home | `/Users/secretary/projects/dev_e2e` |
| Configs | `~secretary/.config/blue-secretary/dev_e2e.{config,agent_config}.yaml` |
| Ports | `blue-secretary/dev_e2e/*` — minted once, kept across resets |
| Containers / volumes | compose project `dev_e2e`: `blue-secagent-dev_e2e`, `blue-agent-dev_e2e-*` |
| Dispatchable project | `e2e` on the shared gitserver (history survives resets) |

### One-time provisioning (as `secretary`)

```sh
REPO=~/src/blue-secretary-dev

# 1. Keeper: mint scope + e2e client (registry owner):
$REPO/scripts/e2e/setup-e2e-env-keeper.sh

# 2. Secretary home:
$REPO/scripts/setup/create_secretary_home_repo.sh ~/projects/dev_e2e

# 3. Configs — copy dev's, then in dev_e2e.agent_config.yaml set
#    agent.secretary.user.path to /Users/secretary/projects/dev_e2e:
cp ~/.config/blue-secretary/dev.config.yaml \
   ~/.config/blue-secretary/dev_e2e.config.yaml
cp ~/.config/blue-secretary/dev.agent_config.yaml \
   ~/.config/blue-secretary/dev_e2e.agent_config.yaml

# 4. The `e2e` project on the shared gitserver (once):
$REPO/scripts/bsec project add e2e --env dev_e2e
$REPO/scripts/bsec docker seed e2e --env dev_e2e
#    then point the registered `repo:` at
#    ssh://git@host.docker.internal:<port>/e2e.git
#    in dev_e2e.agent_config.yaml — the worker re-clones per boot.
```

### Reset → suite

```sh
$REPO/scripts/e2e/e2e-env-reset.sh dev_e2e                    # kill, wipe, relaunch
$REPO/scripts/e2e/e2e-env-reset.sh dev_e2e --profile fixture  # restore canned home
$REPO/scripts/e2e/e2e-env-reset.sh dev_e2e --no-launch        # kill + wipe only
$REPO/scripts/e2e/e2e-live.sh dev_e2e                         # run the suite
```

The reset **wipes**: the home's contents except a `fixtures/` dir
(`.storage/`, plans, memory, temp, caches, logs — a `.git` home repo
is `reset --hard` afterwards so the tracked skel comes back) and the
env's docker named volumes, so containers re-provision from zero. It
**keeps**: the keeper port records (stable ports — the suite and the
auth file don't churn), the `e2e` gitserver repo, the compose project
dir + `.env` (regenerated on `up`), and every shared service
(port-keeper, stt, shared sidecar, gitserver). Docker images are
shared — a reset never rebuilds them.

Profiles: `fresh` (default) leaves an empty home — the boot-from-zero
smoke; `fixture` restores `tests/fixtures/e2e-home/` over the wiped
home — the "boots over old state" case with canned conversations,
plans and memory (`E2E_FIXTURE_DIR` relocates it). Grow the fixture
per bug found.

Two `@reset`-tagged specs pair with the profiles —
`e2e-live/specs/fresh-boot.spec.ts` (empty home boots to a sane
first-run state) and `fixture-boot.spec.ts` (canned conversations
listed, plan draft grouped under its conversation). They are not
`@fast`: they only make sense right after the matching reset, and the
suite itself stays agnostic — resetting is a harness decision, the
flow is always reset → suite.
