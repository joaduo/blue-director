<!-- project: blue-director -->

# Fix host-single first-boot bugs: dead `--echo` flag + PortKeeper owner bootstrap

# Goal

Fix two real first-boot bugs found while exercising a fresh host-single
install on xenia14 (`blue-host-single` test user), plus investigate a
third launcher convergence gap. All three were reproduced live against
`main@04a5244`.

# Context

Fresh `git clone` + `scripts/install` + `bdirector -dev --echo` on a new
OS user failed three times before the env came up:

1. **PortKeeper identity mint failed — services will refuse to boot.**
   `blauncher` mints per-service identities via HTTP
   `POST /identity`, which requires the master key
   (`$PKEEPER_MASTER_KEY` or `master_key:` in
   `~/.config/port-keeper/port_keeper.yaml` —
   `port-keeper/src/port_keeper/client.py` `identity()` raises
   `PortKeeperAuthError` without one). A brand-new owner install has no
   `port_keeper.yaml` at all — nothing provisions it. Manual fix that
   worked: `port-keeper master-key` (local registry op, creates the key
   on first use — `port-keeper/src/port_keeper/cli.py:414`) then write
   `master_key: <key>` into `port_keeper.yaml`.

2. **`bdirector -dev --echo` kills the director window.**
   `scripts/blauncher/blauncherlib/builders.py` `window_env()` sets
   `win_backend_flag = " --echo"` (`echo == 1`), appended to
   `python -m bluedirector serve` in `build_cmd_agent()`. But
   `bluedirector/cli.py` `serve()` has no `--echo` option (options:
   `--host --port --home --env --reload --no-auth`) → typer aborts the
   window instantly ("No such option: --echo"), `agent` stays `down`.
   The flag was clearly designed for this argv — the option went
   missing in a refactor. The working equivalent today is
   `agent.secretary.agent: echo` in `<env>.agent_config.yaml`
   (consumed at `bluedirector/secretary/core.py:409`, hot-reloadable
   via `apply_config`); with `backend: blue-agent` it routes through
   the env secagent's echo-acp — verified end-to-end on xenia14.
   Note `blauncherlib/docker.py:97` also appends `--echo` to
   `bsec docker up` — check that lane accepts it before touching
   shared plumbing.

3. **`up` does not respawn dead windows.** After fixing the flag,
   `bdirector -dev` printed `session 'bluebutton-dev' already running`
   and attached — the dead `agent` window stayed dead
   (`bdirector -dev -S` kept showing `agent :8001 down`) until
   `bdirector -dev -r dr`. If `up` is meant to converge the env to
   "all env services up", a dead window inside a live session should
   be relaunched.

# Steps

1. **Fix the PortKeeper owner bootstrap** in `scripts/install`
   (or `bsec init` if that's judged the better home): when
   `PK_CLIENT=0` (no `server_url:` in `port_keeper.yaml`), ensure
   `~/.config/port-keeper/port_keeper.yaml` exists and `master_key:`
   is filled — mint via `port-keeper master-key` (only fills an empty
   slot; never overwrite an existing value; never touch a client
   install's yaml). Extend `scripts/install --check` to flag an
   empty/missing `master_key:` for owner installs. Coverage:
   `tests/test_linux_install.py` (disposable-home reruns).

2. **Restore `--echo` on `bluedirector serve`** in
   `bluedirector/cli.py`: an `--echo` option that overrides
   `agent.secretary.agent` to `echo` for this process (patch the
   loaded cfg dict or an env override — match how `--home`/`--env`/
   `--no-auth` already inject). Keeps the launcher untouched — the
   flag already lands on the serve argv. Verify the docker lane
   (`blauncherlib/docker.py:97` → `bsec docker up --echo`) still
   resolves correctly. Coverage: a cli/typer unit test asserting the
   override; `tests/test_blauncher.py` already covers launcher window
   plumbing.

3. **Investigate `up` window convergence** in
   `scripts/blauncher/blauncherlib` (session-aliveness vs per-window
   health): if `up` is intended to converge env services, make it
   respawn windows whose process died (screen window alive, command
   exited) instead of only attaching. Confirm intended semantics
   first — `-r <list>` exists, so this may be deliberate; fix or
   document.

4. **Docs** (AGENTS.md §8): update the owning docs —
   `docs/operations/deployment-modes.md` / launcher docs if `up`
   semantics change; `docs/agent_config.example.yaml` already
   documents `agent: echo` — mention `--echo` only if the flag becomes
   real again. `docs/config.example.yaml` untouched unless config keys
   change.

5. **Validate on xenia14** against the `blue-host-single` user (the
   exact failing path): fresh-ish rerun — delete
   `~/.config/port-keeper/port_keeper.yaml`, rerun `scripts/install`,
   then `bdirector -dev --echo` must come up with director healthy on
   :8001 and a `/chat` echo turn succeeding without the config edit.

# Constraints

- Do NOT touch the `xpg`, `blue-director`, `blue-docker`, `secretary`
  or `worker` users/installs on xenia14; `blue-host-single` is the
  sandbox.
- Keep `port_keeper.yaml` handling secret-safe: the master key is
  0600 user data — never logged, never committed.
- `--echo` must not leak into non-director windows; the fix lives in
  `bluedirector serve`, not in window builders.

# Done when

- Fresh owner install: `scripts/install` leaves a working
  `master_key:` (or whatever mechanism replaces it) and first
  `bdirector -dev` mints identities without manual steps.
- `bdirector -dev --echo` boots a healthy director and an echo turn
  completes, matching the `agent: echo` config path.
- `up` on a live session either respawns dead env windows or the
  chosen semantics are documented.
- Relevant unit suites pass (`test_linux_install`, `test_blauncher`,
  cli coverage) + a real launch on xenia14 `blue-host-single`.
