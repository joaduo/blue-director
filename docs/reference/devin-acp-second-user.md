# Agent Users — OS-Level Isolation for Coding-Agent Sessions

> **Purpose/ownership** — canonical design + mechanics of agent-user OS
> isolation: user/filesystem model, spawn chain, session env allowlist,
> lifecycle scripts, `safe.directory`, `bsec` provisioning. Audience:
> anyone changing dispatch, provisioning or permissions. Does not own:
> feature-level dispatch summaries
> (`docs/project-features/agent-orchestration.md`), dockerized runtimes
> (`docs/operations/docker-director.md`).

Status: **v1 implemented** (2026-11-09).

Every `devin acp` subprocess spawned by `devin-acp`/`blue-agent` runs
as a **dedicated, unprivileged OS user** (`worker`, …) —
never as the main user `myuser`, except via an explicit break-glass
`agent_users` entry. Each agent user owns its home, projects, Devin
state, and optionally its own SSH keys. `myuser` retains access through
POSIX group membership — no ACLs (Linux-portable).

Naming note: `bluebutton` was renamed **blue-director**. User-facing
commands are `bsec`.

## User & filesystem model

- One OS user per isolation domain: regular account, random unknown
  password, hidden where the platform allows (macOS `IsHidden`).
  Home = sandbox: Devin state, caches, TMPDIR, git config, `~/.ssh`.
- Shared access via a dedicated group (`blueagents`): `myuser` + each
  agent user. Project roots get `chgrp <group>` + `chmod 2775`; the
  spawn wrapper uses `umask 002`. Orchestrator-side clones into agent
  areas get `chgrp -R` + `chmod -R g+rwX` + setgid on dirs so the
  agent can rewrite `.git/`.
- Agent users get `blueagents` as **primary group** (macOS `-GID`,
  Linux `useradd -g`). `staff` must never be an agent's primary
  group: macOS puts every local user in `staff`, so `750`-on-`staff`
  homes — including `myuser`'s — would be traversable by all agents.
- Agent home root `750` + group → `myuser` can traverse; the agent's
  `~/.ssh`, `~/.local` stay owner-only.
- Unreachable from agent users: `myuser`'s home (**`700`**, owner-only —
  `750` only isolates when the owning group is exclusive), and
  `sudo` (agents get no sudoers entries). *Known gap*: agent↔agent —
  `blueagents` is shared, so agent homes/`projects/` are mutually
  reachable until per-agent groups land.

### Break-glass: `myuser` as an explicit `agent_users` entry

The main user can appear in `agent_users` for workflows needing its
own context (e.g. headed software):

```yaml
agent_users:
  myuser:
    path: "~/src/blue-director"
    projects:
      blue-agent:
        repo: "./blue-agent"    # relative to `path`; exists already
```

The same-user guardrail becomes "target user must be a configured
`agent_users` entry" — this entry is the only same-user path, and
self-spawn skips `sudo -u` entirely.

## Spawn mechanism

```
sudo -n -u <agent_user> /usr/local/libexec/blue-agent/devin-acp <real-devin-path> acp
```

- **Wrapper** `/usr/local/libexec/blue-agent/devin-acp` (root-owned,
  generic `exec "$@"`): applies the `ENV_SCRUB_SH` env allowlist
  first (see *Session environment allowlist*), then re-derives
  `HOME`/`USER`/`LOGNAME`, prepends the Homebrew bin dirs to `PATH`
  (sudo's `secure_path` drops `/opt/homebrew`, so brew toolchains
  like node/pnpm would be invisible to spawned sessions), forces a
  real `$SHELL` (agent users have `nologin`), `umask 002`. The devin
  binary path travels as argv — sudoers can pin the whole command
  line.
- **Sudoers** `/etc/sudoers.d/blue-agent-<name>` — one args-pinned
  fragment per agent user, installed by `bsec user add`
  (`visudo -cf` validated): only `<devin-path> acp` (spawn) and
  `<devin-path> --version` (preflight) under `NOPASSWD`, runas = that
  agent user only, plus the read-only `check-permissions` probe, the
  `git-safe-directory` helper (see below) and the `agent-env-check`
  toolchain probe (no args). Break-glass `myuser` needs no entry.
- **Code guardrails**: `run_as` is mandatory on `AcpConnection`; the
  target must be a configured `agent_users` entry; `create_session`
  validates cwd is inside a configured project dir; `ensure_started`
  runs a `sudo -n -u <user> /usr/bin/true` preflight.
- `BlueBroker` routes `create_session` cwd → (agent_user, project)
  by longest-prefix match; the journal header records `agent_user`.

### Session environment allowlist

A spawned session never inherits the sidecar's environment. The
broker builds the child env explicitly — `devin acp` gets a filtered
env map (`AcpConnection(child_env=session_env)`), the claude SDK gets
a *masked* `options.env` (the SDK merges it over `os.environ`, so
non-allowlisted names are emptied, not omitted). Both filters are
driven by one source: `blue_agent/session_env.py`.

- Allowed: session base (`HOME`/`USER`/`LOGNAME`/`SHELL`/`PATH`/
  `LANG`/`LC_*`/`TMPDIR`/`TERM`/`TZ`), display+agent plumbing
  (`DISPLAY`, `XAUTHORITY`, `XDG_RUNTIME_DIR`, `SSH_AUTH_SOCK`),
  toolchain proxies (both casings), claude auth (`ANTHROPIC_*`,
  `CLAUDE_*`), opencode's own env (`OPENCODE_*` — third-party
  provider keys stay out; `opencode auth login` is the credential
  path), and the broker-deliberate `BLUE_AGENT_RUN_AS` /
  `BLUE_AGENT_CLAUDE_PATH`.
- Never propagated: `PKEEPER_*` (the sidecar's identity key was the
  main leak), master keys, `GROQ_API_KEY`, `GITHUB_TOKEN`, and any
  `*_KEY`/`_TOKEN`/`*_SECRET` not named above. Devin auth doesn't
  travel by env at all — the ACP `authenticate` handshake carries it.
- Same-user spawns (`run_as` = the broker's user) use the same
  allowlist — no sudo in the chain, so without the filter the child
  would see everything.
- The libexec wrappers (`devin-acp`, `claude-acp`, `claude-sdk-runas`,
  the probes) re-apply the same filter post-sudo as a defensive
  scrub — the generated `env_keep` could drift, and in same-user
  mode there is no `env_reset` at all. The scrub is generated by
  `ENV_SCRUB_SH` in the same module.
- Sudoers `env_keep` is generated too (`sudoers_env_keep()` →
  `bsec.users.sudoers_fragment`), excluding the vars `env_reset`
  already supplies correctly for the target user (`HOME`/`PATH`/
  `TMPDIR`/… — carrying the caller's values across users would be
  wrong, not just redundant).

### Claude backend spawn chain

`agent: claude` dispatches go through the same agent-user lifecycle
(routing, containment, scripts, worktrees, journals). The Claude Agent
SDK spawns the CLI itself, so isolation is injected at its `cli_path`:

```
SDK: <cli_path>=/usr/local/libexec/blue-agent/claude-sdk-runas <sdk args>
  → sudo -n -u <agent_user> /usr/local/libexec/blue-agent/claude-acp <claude-path> <sdk args>
    → exec <claude-path> <sdk args>   (HOME/USER/LOGNAME/SHELL/umask normalized)
```

- **`claude-sdk-runas`** (root-owned shim): reads `BLUE_AGENT_RUN_AS`
  and `BLUE_AGENT_CLAUDE_PATH` — exported by the broker via the SDK's
  `client_factory` hook — and invokes the pinned wrapper under
  `sudo -n -u`. It also covers the SDK's `<cli_path> -v` version
  probe, so version validation runs as the agent user too.
- **`claude-acp`** wrapper: same env normalization as `devin-acp`
  (re-derives `HOME`/`USER`/`LOGNAME` from `pw`, real `SHELL`,
  `umask 002`), then `exec`s the binary with args intact —
  stream-json flags pass through untouched.
- **`claude-auth-check`** probe: run by `bsec` (and the broker's
  readiness gate) as the agent user; exits 0 when auth resolves
  (`ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN`/`CLAUDE_CODE_OAUTH_TOKEN`
  env, `~/.claude/.credentials.json`, or `~/.claude/settings.json`
  `apiKeyHelper`).
- **Shared binary**: the SDK bundles a claude binary — `bsec user add`
  copies/resolves it to `/usr/local/libexec/blue-agent/claude`
  (root-owned, `0755`) once for all agent users; `claude_path` in the
  runner config overrides it. No per-user install.
- **Sudoers**: the fragment adds
  `claude-acp <claude-path> *` (arbitrary args — the SDK builds the
  stream-json command line) and `claude-auth-check` (no args). Its
  `env_keep` line is generated from `blue_agent.session_env`'s
  allowlist — `ANTHROPIC_*`/`CLAUDE_*` and the shim's
  `BLUE_AGENT_*` vars survive `sudo`'s env_reset; anything else is
  dropped twice (sudo, then the wrapper's scrub).
- **Readiness gate**: before any checkout mutation, `create_session`
  verifies the shim + wrapper exist, runs `<claude> -v` as the agent
  user, and runs the auth probe — failures surface as structured
  `AgentBackendError` (`agent_not_ready` / `agent_auth_missing` with
  `agent`/`agent_user`/`check` fields). `GET /backends` reports the
  same probes on demand (the broker's legacy mode — no `agent_users`,
  i.e. host-single — reports the broker's own env).

### OpenCode backend spawn chain

`agent: opencode` dispatches reuse the devin spawn chain verbatim —
`opencode acp` is a native ACP server, so the `devin-acp` wrapper and
the pooled-conn model apply unchanged:

```
broker: sudo -n -u <agent_user> /usr/local/libexec/blue-agent/devin-acp <opencode-path> acp
  → exec <opencode-path> acp   (HOME/USER/LOGNAME/SHELL/umask normalized)
```

- **`opencode-acp`** is a `devin-acp` subclass (`OpencodeConnection` +
  `OpencodeSession`): no `authenticate` RPC, modes `build`/`plan`
  (`build` is the full-execution default; every bypass-ish config
  alias maps onto it), no revert/fork extension. One proc per
  (agent_user, conversation) multiplexes that pair's sessions —
  pooled and reaped exactly like `devin acp` conns.
- **Binary resolution**: `opencode_path` in the runner config wins;
  else the agent's own install (`~/.opencode/bin/opencode` — the
  canonical `curl … opencode.ai/install` target — then
  `~/.local/bin/opencode`), then the shared libexec copy
  `/usr/local/libexec/blue-agent/opencode` (`bsec user add`/doctor
  `--fix` seeds it from the caller's install when found), then PATH.
- **Auth is out of band**: `opencode auth login` (or the TUI's
  `/connect`) as the agent user writes its credential store under
  `~/.local/share/opencode/` — `auth.json` pre-2.6, `opencode.db`
  `credential` rows on 2.6.x. No credential travels
  the wire or the env (only `OPENCODE_*` is on the session-env
  allowlist). OpenCode ships provider-free models, so the readiness
  report treats auth as a diagnostic — `ok`/`missing`/`unknown` —
  never a spawn gate; a provider-bound model surfaces its own error
  at prompt time.
- **Sudoers**: same pinned-args contract as devin —
  `devin-acp <opencode-path> acp` and `… --version` (no auth probe).

## Lifecycle scripts (run as `myuser`)

Heavy lifting is delegated to scripts declared in
`agent_user_setup_scripts` (bare name → `<blue-agent repo>/scripts/`,
`~/` → home-relative, absolute as-is), always run as the main user so
they can read its repos/credentials and pass data via env vars:

| Script | When | Purpose |
|---|---|---|
| `setup_user` | lazy, idempotent | agent env upkeep (devin CLI per platform, tool installs) |
| `setup_project` | before first session | bootstrap empty local sources, clone or `git worktree` shared sources + group/setgid perms |
| `setup_plan` | plan-driven session | checkout plan branch + copy plan into `<PROJECT>/.plans/` |
| `teardown_plan` | every turn end | post-turn cleanup (report-only v1) |
| `setup_new_project` | `bsec project add` only | mint the canonical repo (seed commit) — out-of-band, never run by the broker |

`setup_new_project` shares the `setup_scripts` maps and override
precedence (config `agent_user_setup_scripts` → per-user
`setup_scripts:`) but is consumed by `bsec project add`, not the
dispatch lifecycle. Its env contract differs too: `REPO_PATH` (dir to
mint), `PROJECT_NAME`, `SEED_BRANCH` (default `main`), `SEED_FILES`
(optional colon/newline list of `src:dest` seed copies — default
writes `README.md` with `# <PROJECT_NAME>`). Contract: the repo must
end with ≥1 commit (empty repos break `setup_plan`); the packaged
script refuses non-empty dirs that aren't already the seeded repo and
no-ops on a seeded one, as the main user — no agent perm-fix phase.

A local `REPO_SOURCE` that is a repo with no commits yet gets
bootstrapped by `setup_project` before cloning: a lone `.gitignore`
commit (`Initialize repository`, command-scoped identity — config is
never written, unrelated files never join the commit). Without it the
clone would sit on an unborn `HEAD` forever and pushes back into the
source's checked-out branch would keep failing. Opt out with
`BOOTSTRAP_EMPTY_REPO=0`; remote URL sources are never touched.

Common env: `AGENT_USER`, `AGENT_HOME`, `PROJECT_NAME`,
`PROJECT_PATH`, `REPO_SOURCE`; per-step extras (`BRANCH`,
`PLAN_PATH`, `PLAN_NAME`, `SHARED_SOURCE_PROJECT`, `BLUE_ID`,
`DEVIN_PATH`, `EXTRA_TOOLS`). `setup_user` additionally gets the
backend contract: `AGENT_BACKEND` (`devin`|`claude`|`echo`|
`opencode`), `AGENT_CLI_PATH`
(that backend's resolved binary), plus `DEVIN_PATH`, `CLAUDE_PATH`
and `OPENCODE_PATH` — it runs once per `(backend, user)` pair so each
backend's checks apply. Non-zero exit aborts the step
(fail-closed). Branch name = plan slug. Scripts fire lazily inside
`BlueBroker` — the broker owns invocation so teardown can't be
forgotten; all idempotent.

## Git `safe.directory` (dubious ownership)

Checkouts and worktrees are owned by the main user and only
group-shared with the agent, so git run AS the agent refuses them:
`fatal: detected dubious ownership in repository`. `safe.directory`
is only honored from protected config (system, global, `-c` on the
command line). The repo's own `.git/config` doesn't count, and an
agent should not edit its global config ad hoc. So the broker
registers every checkout explicitly in the **agent's**
`~/.gitconfig`:

- **What**: one entry per checkout the agent is handed: the main
  project clone, every `<project>-N` worktree picked by
  `worktree="auto"`, and the checkout a `repo_sync`/`repo_branch` op
  touched. Paths are stored resolved (realpath). Git matches only the
  **worktree path** against `safe.directory`, so the shared source repo
  holding `.git/worktrees/<name>` needs no entry. This was checked on a
  real worktree: registering only the source does not unlock the
  worktree.
- **How**: `sudo -n -u <agent> /usr/local/libexec/blue-agent/git-safe-directory
  add <path>...`. The helper is root-owned and pinned in sudoers as
  `<helper> *`. It re-derives `HOME` from the passwd database (never
  from the caller), so the entry can only land in that agent's own
  gitconfig. It skips entries that already exist (`add` never
  duplicates), only accepts absolute existing dirs (or a literal `*`),
  and writes with `umask 022` so `~/.gitconfig` is never
  group-writable. Subcommands: `add`, `check` (`git status` as the
  agent), `list`.
- **When**: after `setup_project` and checkout selection on every
  dispatch (deduped per broker process), on `POST /projects/provision`
  (re-asserted every time and reported under `git_safe_directory`),
  and after `repo_sync`/`repo_branch` writes. Lifecycle scripts can be
  overridden, but the broker step can't be skipped by doing so.
- **Failure is non-fatal**: a missing helper, an unauthorized sudoers
  pin, or a helper error becomes a session setup warning and a log
  line. The dispatch goes ahead, and the agent will just hit git's
  ownership error. A successful registration is journaled as a
  `lifecycle` event with `step: git_safe_directory`.
- **Stale entries**: entries for deleted worktrees are left behind.
  Git ignores entries whose path no longer exists, and a re-created
  `<project>-N` at the same path reuses its entry.
- **Mode** (`BLUE_AGENT_GIT_SAFE_DIRECTORY` env on the blue-agent
  server): `paths` (default, explicit per-checkout entries,
  auditable), `all` (one `safe.directory = *` entry, so there is
  nothing to track, but git then trusts every repo on the machine for
  that user; only worth it on an already-isolated box), `off` (never
  touch the agent's gitconfig).
- **Alternative considered**: injecting `safe.directory=*` per spawn
  through `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_0`/`GIT_CONFIG_VALUE_0` in
  the wrapper. It needs zero per-user state, but it opens the whole
  filesystem to git for every session, leaves nothing to audit after
  the fact, and doesn't help `bsec user runas` shells. It was
  rejected in favor of explicit entries; `all` mode covers the
  "keep it simple" case.
- **Self-user** (break-glass `myuser`): skipped, since the caller owns
  its checkouts.

Existing users pick up the helper with `bsec user doctor <name> --fix`
(reinstalls libexec and regenerates sudoers).

## Config

`agent_config.yaml` → `agent.runner.agent_users` +
`agent_user_setup_scripts`; full annotated example:
`docs/agent_config.example.yaml`. `agent_users.<name>.path` is
relative to the agent user's home; `projects.<name>.repo` accepts a
local path, SSH URL (user-managed creds), or public HTTPS. Projects
sharing a source become git worktrees. Projects are dispatchable
before their checkout exists — blue-agent provisions them lazily.

`blue-agent serve` never parses `agent_config.yaml` — bsec resolves
it and pushes the block via `PUT /config` (RAM-resident,
hot-swappable); `serve --config` is bootstrap only.

## `bsec` CLI

User management lives in blue-director (`bsec/` package,
`~/.local/bin/bsec` → `uv run python -m bsec`), which imports
blue-agent as a path dependency:

- `bsec user add <name>` — MANUAL one-time: create OS user
  (sysadminctl/dscl on macOS, useradd on Linux), `blueagents` group
  (also the agent's **primary** group — never `staff`), libexec
  install (devin + claude wrappers, `claude-sdk-runas` shim,
  `claude-auth-check` + `check-permissions` + `agent-env-check`
  probes, `git-safe-directory` helper, shared claude binary),
  args-pinned
  sudoers (`devin acp`, `devin --version`,
  `check-permissions <caller_home>`, `claude-acp <claude-path> *`,
  `claude-auth-check`, `git-safe-directory *`, `agent-env-check`),
  macOS node toolchain via brew (`node` + `pnpm` formulas, installed
  by the caller who owns the brew prefix; shared pnpm store at
  `/usr/local/share/blue-agent/pnpm-store` group-shared via
  `blueagents`, per-user `~/.config/pnpm/rc` + `~/.zshenv`/`.bashrc`
  PATH backstops seeded by the home-setup script), end-to-end devin +
  claude spawn verify, claude auth probe, env probe, caller-home
  isolation audit. `--fix`
  repairs findings (home `chmod`, primary-group move).
- `bsec user list` / `bsec user doctor <name>` — config + OS status;
  doctor runs the same isolation audit unattended via the
  NOPASSWD-pinned probe, the `agent-env-check` probe (node/npm/pnpm
  versions + resolved pnpm store, as the agent under the
  wrapper-normalized env), and runs `git status` AS the agent in
  every
  checkout under its projects root (clones and `<project>-N`
  worktrees) to catch "dubious ownership". `--fix` applies repairs,
  reinstalls libexec, regenerates the sudoers fragment, installs
  missing brew formulas + the shared pnpm store dir, and registers
  the failing checkouts as `safe.directory`.
- `bsec user runas <name> CMD...` — run a command as the agent
  (interactive sudo, through the libexec wrapper) for hands-on "what
  can this user see" checks; the pinned probe covers the
  programmatic case.
- `bsec project add <name> [--user U] [--canonical gitserver|host]
  [--repo-path DIR] [--repo-url URL] [--adopt] [--empty]` — start,
  import or adopt a project, no sudo: provision the canonical repo
  on the
  shared gitserver store (the default — minted in a temp dir by the
  resolved `setup_new_project` script, packaged default
  `blue-agent/scripts/setup_new_project.sh`, overridable via the
  `setup_scripts` maps — which `git init -b main`s + writes a seed
  commit since an empty repo breaks dispatch, or cloned from
  `--repo-url`), then insert `projects.<name>.repo` under the agent
  user in `agent_config.yaml` via a comment-preserving surgical
  edit. `--canonical host` is the local-only escape hatch (mints
  `repos_root/<name>`, default `~/src/<name>`). `--adopt` skips
  provisioning entirely: it registers a `<name>.git` already on the
  store (pushed by hand or by another env) after re-asserting the
  receive matrix — refuses when the repo is missing or has no
  `main` branch, and can't combine with `--repo-url`/`--template`/
  `--github`/`--canonical host`. `--empty` instead creates
  `<name>.git` bare with NO seed commit — the way to land an
  existing external repo's history verbatim afterwards (the store
  is append-only, so a seeded repo could never be replaced): a
  later `project add <name> --repo-url <url>` late-imports while
  the store repo stays empty, and refuses once it holds commits.
  `empty` can't combine with `--repo-url`/`--template`/`--adopt`/
  `--canonical host`; `--github` still creates the (also empty)
  upstream remote and records it for `gitserver mirror`. An
  empty-created project registers normally but dispatch refuses
  until the repo has commits. `--user` defaults to
  `worker` (or the sole configured user); refuses on name
  collision, unknown/ambiguous user, or a non-empty repo dir.
  `bsec project list` shows the registrations.
- `bsec project rm <name> [--user U] [-D|--delete-files]` — reverse
  of `add`: removes `projects.<name>` from `agent_config.yaml` with
  the same comment-preserving surgical edit (an emptied `projects:`
  key is dropped too, unless it still anchors commented-out examples).
  The owner is inferred from the registration itself — `--user` only
  when the name lives under several users. `-D` also deletes the
  canonical repo dir, guarded: only a dir with `.git` is touched
  (never `$HOME` or `/`); agent-user clones are left alone.
- `bsec config` — exports the `agent.runner` block as JSON for
  `blue-agent serve --config`.

## Auth, secrets & git

- Devin API auth needs no per-user login — the host sends the key via
  `authenticate`; each user gets independent sessions.dbs.
- Claude auth IS per-user: the inner process runs as the agent user,
  so `myuser`'s `~/.claude` credentials don't apply. Either run
  `claude login` as the agent user (`bsec user runas <name> claude`),
  drop a `settings.json` `apiKeyHelper` in its `~/.claude`, or export
  `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN`/`CLAUDE_CODE_OAUTH_TOKEN`
  in the broker's environment — it's on the session allowlist, so
  sudoers `env_keep` forwards it through `sudo -u` (and same-user
  spawns keep it too). The sidecar also self-reads the same three
  names (plus `DEVIN_API_KEY`) from PortKeeper at boot
  (`export_secrets` in `blue_agent/api.py`), so seeded secrets reach
  the broker env without `local.env`.
  `bsec user doctor <name>` and `GET /backends` report the result.
- Local pull/sync is the main setup path (orchestrator clones from
  `myuser`'s repos); push-back automation is the user's job for now.
- SSH remotes rely on user-managed creds inside the agent user
  (deploy keys recommended — repo-scoped).
- Agent file-logs are unreachable by design; broker stderr drain is
  the debug channel. Updates are machine-wide; `bsec user doctor`
  verifies `devin_path`.

## Platform notes

| Concern | macOS | Linux |
|---|---|---|
| Create user | `sysadminctl -addUser` + `IsHidden` | `useradd -m -s nologin` |
| Groups | `dscl` | `groupadd`/`usermod -aG` |
| HOME lookup | `dscl … NFSHomeDirectory` | `getent passwd` |
| Devin binary | system app (verify only) | per-user install via `setup_user` |

Headless browser automation works as another user; headed stays
`myuser`-side. On macOS the node toolchain is machine-level: one
Homebrew install (`node` + `pnpm`) shared by every agent user, with
the brew bin dirs prepended to `PATH` inside the ACP wrappers and a
group-shared pnpm store — `bsec user add`/`setup`/`doctor --fix`
provision it and `doctor` verifies it per user via the pinned
`agent-env-check` probe. Other per-user toolchains (python/uv,
Playwright browsers) are provisioned by
`setup_user`/`setup_project`; shared `PLAYWRIGHT_BROWSERS_PATH` and
system Chrome avoid most installs.

## Current state (2026-11-09)

- Agent OS users (`worker`, …) provisioned via `bsec user add`;
  doctor all-green.
- Sidecar running current code (`bagent -s` → `PUT /config
  supported`); wrapper root-owned, sudoers args-pinned.
- `agent_config.yaml`: `agent_users` = worker→`myproject` (+
  commented examples); `myuser` break-glass commented out.
- Not yet verified end-to-end: first real dispatch turn as an
  agent user (lifecycle scripts against real repos, `sudo -u`
  spawn inside broker); secret-isolation spot checks; bluedirector
  restart needed to load `AgentProjectsRegistry`.
- Known gaps: `setup_user` is verify+warn only (no tool installs);
  `teardown_plan` v1 is report-only; bluedirector loads config once at
  boot (project adds need restart — the sidecar itself is
  hot-swappable via `PUT /config`).
