# host-multi test bed (remote Linux host)

> **Purpose/ownership** — operator note for running a `host-multi`
> environment on a *real* Linux box reached over SSH (as opposed to
> `docker-single`'s fat container). It covers the account layout, the
> env shape, and the platform gotchas found while bringing one up on
> Ubuntu 26.04. Vocabulary: `docs/operations/deployment-modes.md`;
> the sibling `docker-single-testbed.md` is the containerized
> equivalent.

## Layout

Three OS users on the host:

- **`blue-director`** — the principal account: owns the checkout,
  runs `bdocker`, holds `~/.config/blue-director/<env>.agent_config.yaml`.
  Created once by hand with **passwordless sudo**
  (`/etc/sudoers.d/blue-director` → `blue-director ALL=(ALL)
  NOPASSWD: ALL`, `chmod 440`, `visudo -cf`). Every later step runs
  as this user.
- **`secretary`** — the secagent account (`agent.secretary.user`).
- **`worker`** — the dispatched-agent account (`agent_users`).

`secretary`/`worker` are minted by `bsec user add` — never by hand:
nologin shells, `blueagents` group, args-pinned sudoers fragments.

The shared source store (canonical clones the agent checkouts
materialize from) lives outside any private home —
`/var/lib/blue-director/src/` with `blue-director:blueagents`
group-sticky ownership works well. Keep `~blue-director` at `0700`;
put the code checkout under that shared store too — the broker
spawns `<checkout>/blue-agent/.venv/bin/<agent>-acp` *as the agent
user*, so a checkout under the 700 home can never exec.

## Access pattern

There is no SSH access as `blue-director` — the operator account
(`ssh operator@<testbed-host>.ts.net`) drives everything and drops
privileges per command:

```sh
sudo -n -u blue-director bash -lc '...'     # one-offs
sudo -n -u blue-director tmux               # long installs / bdocker up
```

Wi-Fi hosts drop SSH: run anything long under tmux on the remote and
read the log after reconnecting. Nested quoting through ssh breaks
easily — pipe scripts via `ssh ... 'sudo -n -u blue-director bash -s'`
instead of stacking `-c` strings.

## Env config (multi-user)

`bdocker -e <env> --multi-user up` delegates to `blauncher
--multi-user`; the mode is implied by the config — a
`agent.secretary.user` plus host `agent_users` entries:

```yaml
agent:
  secretary:
    backend: blue-agent
    agent: echo                 # no API keys on the box → echo
    permission: { mode: bypass }
    user:
      name: secretary
      path: "~/projects/xenia"          # secretary home clone
      repo: "/var/lib/blue-director/src/secretary-home"
      branch: "xenia"
  runner:
    kind: blue
    agents: [devin, claude, echo]
    default_agent: echo
    permission: { mode: bypass }
    agent_users:
      worker:
        path: "~/projects"
        projects:
          sandbox:
            repo: "/var/lib/blue-director/src/sandbox"
bdocker:
  voice: false        # no audio/STT on a headless test box
  web: true
  sms: false
  telegram: false
```

## Boot requirements that are easy to miss

- **Port Keeper `master_key:`** — the launcher mints keeper
  identities for every service at boot; that needs the master key in
  `~/.config/port-keeper/port_keeper.yaml` (`port-keeper
  master-key` prints one) or `PKEEPER_MASTER_KEY` in the launch env.
  Without it the boot dies on the first identity mint.
- **`blue-agent/.venv` interpreter must be world-reachable** —
  `uv` prefers *managed* interpreters under `~/.local/share/uv`,
  which sits inside the 0700 home: agent users get
  `Permission denied` at the spawned script's shebang exec (rc=126),
  not at the file itself. The launcher handles this automatically:
  in multi-user mode `validate_dirs` pins
  `blue-agent/.python-version` to the *path* of a system interpreter
  (`uv python find` under `UV_PYTHON_PREFERENCE=only-system`,
  honoring `requires-python`) whenever the interpreter uv would
  pick isn't world-executable — a version pin would get re-resolved
  to a managed python on every `uv sync`. The fix is gated on
  reachability, so world-traversable dev homes are untouched.
  Symptom of a missing system python: a launch WARNING about
  `EACCES on .../.venv`.

  (the root project's own venv can stay uv-managed — only
  `blue-director` runs it).
- **echo-acp needs its own sudoers pin** — the `bsec user add`
  fragment pins the configured `devin` binary only; an `echo` lane
  needs an explicit pin for `echo-acp` (see
  `docs/reference/devin-acp-second-user.md`).

## Platform notes (why the code looks like it does)

- **GNU screen ≥ 4.09 re-tokenizes `-X` argv** — `-dmS` passes the
  window argv verbatim, but `screen -X screen` re-parses with the
  server's own tokenizer (no single-quote support): the window's
  SIGINT-shield wrapper lost its `'…'` quotes and bash expanded
  `$SIG{INT}` away. `screen_stack_new_window` therefore runs
  `bash <wrap> <hist>` — single-token argv only; the shield lives in
  a generated wrapper script, the command in the `.hist`.
  `port-keeper/scripts/screen_stack.sh selftest` exercises this.
- **`/tmp` may be a separate mount (tmpfs)** — `tempfile`+`os.replace`
  across mount points raises `EXDEV` (`Invalid cross-device link`);
  atomic writes must `mkstemp(dir=<target dir>)`
  (`blauncherlib/state.py:_atomic_write`).
- **`~/.local/bin` is on PATH through four channels, none optional**
  — login shells (`~/.profile`, stock), interactive non-login
  (`~/.bashrc` / `~/.zshenv` seeded by `setup_home_agent.sh`),
  spawned agent sessions (the `_BREW_PATH` block in
  `bsec/users.py`, shared by `devin-acp`/`claude-acp`/
  `agent-env-check`), and non-login `sudo -u` shells
  (`Defaults>blue-director secure_path="…"` in the hand-written
  `/etc/sudoers.d/blue-director` — the only mechanism that reaches
  `sudo -u <user> bash -c`, which reads no rc file).
- **Windows listed by `screen -Q windows`** are the debug view of
  choice when a service "relaunched but :port not answering" — dead
  window shells keep their last output on the window's hardcopy
  (`screen -S <ref> -p <n> -X hardcopy <file>`).
- **Tailscale Serve publication is on by default** — a Linux host env
  resolves `--ts-port` to :443 (`envs.resolve_ts_port`), so `up`
  mounts `/`→client and `/agent`→director on the machine's tailnet
  name; the client/director windows get the tailnet Host/Origin
  allow-lists baked at launch (the launcher resolves the DNSName
  live from tailscaled). One-time host requirement: the env owner
  must be a tailscaled *operator* — `sudo tailscale set
  --operator=blue-director` — or every `serve` call is denied.
  `--ts-port N` overrides the port, `--no-tailscale` (or
  `bdocker.tailscale: false` in the env config) opts out.

## Smoke checklist

- `bsec user list -e <env>` / `bsec user doctor -e <env> <user>`
  clean (expected warnings on a keyless box: missing `devin`
  binary, missing `claude` auth, `pnpm` outside agent PATH).
- `curl 127.0.0.1:<agent-port>/health` → 200.
- Echo turn through the secagent: fetch the token with
  `pkeeper credential blue-director <env> blue-agent-secretary`
  (director identity key → `PKEEPER_IDENTITY_KEY`), then
  `POST /sessions {cwd, agent:"echo", prompt}` on the secagent port.
- Per-uid proof: `ps -eo user,cmd | grep echo-acp` shows the spawned
  ACP process owned by the agent account (`secretary`, `worker`),
  never `blue-director`.
- Dispatch path: `POST :<director>/dispatch {plan_path, project,
  agent:"echo"}` runs the whole lane — checkout materializes under
  the agent user's `~/projects`, turn completes as that uid.
