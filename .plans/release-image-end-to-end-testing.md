<!-- project: blue-director -->

# Release image end-to-end testing

# Release image E2E testing

**Status: done (2026-12-20)** — `scripts/e2e/release-e2e.sh fast` is
green end-to-end on this machine (auth → `__cmd:` tool surface →
`blue-setup --check` baseline → `project_create` → echo-worker
dispatch → ssh clone → `docker restart` + `blue-launch -r`
resilience → final `--check`). `live` is implemented but unverified —
it needs real `DEVIN_API_KEY` credentials, manual by design.

Product fixes the harness surfaced (landed with it):

- `setup_project.sh`: self-user (break-glass) lane fell through to a
  verify-only exit — the first dispatch of a gitserver-registered
  project failed with "checkout missing". Missing checkout now falls
  through to the clone path (`blue-agent/scripts/setup_project.sh`).
- `provision-gitserver.sh`: `bsec` wire verbs inside the fat container
  resolved the docker-multi keypair path (unenrolled) — aliased
  `~/.config/blue-director/docker/gitserver_id_ed25519` to the
  enrolled root key so in-container `project_create` mints
  authenticate (`docker/docker-single/provision-gitserver.sh`).
- `docker/release/provision.sh`: seeded `agent.runner.agents` gains
  `echo` — the zero-credential dispatch backend.
- Runner pitfalls encoded in `scripts/e2e/release-e2e.sh` comments:
  env name `e2e` is reserved (rewritten to `dev_e2e`), `/tmp` is not
  bind-mountable on colima-style daemons (temp dirs default to
  `$HOME/.cache`), `/health` precedes full-service readiness
  (`wait_services` polls `-S env`), and `list_projects` races
  ConfigWatcher reloads (bounded poll).

## Goal

A manual (never automatic) test harness for the release deployment —
the single fat Docker image (`docker/release/`, host-single, everything
as root for now). It must prove the whole deployment is correctly
configured: boot, auth, secretary tool surface, project creation,
dispatch, and the gitserver SSH lane — the steps `stack.sh smoke`
currently only touches shallowly.

Two lanes:

- **fast** — zero credentials. A smarter echo backend drives the
  secretary through deterministic tool calls. Runs in minutes; agents
  run it whenever they touch release/deploy code.
- **live** — real credentials (`DEVIN_API_KEY`, `GROQ_API_KEY`,
  optional `GITHUB_TOKEN`) injected through `blue-setup`; the real
  secretary agent creates a project and dispatches a real worker.
  Slow, manual only.

## Current state (what exists vs. what is missing)

Refreshed 2026-12-20 against `main` @ `0552cbb` + in-flight branch
`release-image-agent-user-and-worker-auth` (agent user seeding,
entrypoint watchdog, `shared/blue-agent` secret slots, setup-time
agent switch). If that branch is not yet merged when this runs, the
harness must tolerate both shapes — assert behavior, not exact config.

- `docker/release/install.sh` is the two-command host path
  (mkdir binds → pull → `docker run`); `stack.sh` remains the
  build/up/smoke driver. `stack.sh smoke` now also asserts the seeded
  agent user, the persistent `/home/agent/projects` checkout path, and
  a `project add`/`rm` round-trip (post-merge) — the E2E fast lane
  should go beyond that: real `dispatch_plan`, git clone over ssh,
  restart resilience.
- `blue-setup` is now a checklist menu (admin + per-agent entries +
  groq/github/tailscale/agent-switch), still pipe-friendly, with
  `--only`/`--dry-run`. Agent credential steps write to the
  `shared/blue-agent` vault slot and offer to switch
  `agent.secretary.agent` off `echo` + restart sidecars. A `--check`
  verify mode does NOT exist yet — still to build.
- `entrypoint.sh` (post-merge) runs a watchdog restarting dropped
  pk/dr/wk/sec/web services — restart resilience is partially covered;
  the fast lane should still regression-test `blue-launch -r` after
  `docker restart` (the stale-pidfile bug).
- `agent.runner.agent_users.root` is seeded with
  `path: /home/agent/projects` (persists via `/data/homes`) — the fast
  lane can assert a dispatched project's checkout lands there and
  survives `docker rm` + reinstall.
- `echo-acp` (`echo-acp/echo_acp/agent.py`) resolves replies via
  `!sleep`/`!fail`/`!reply`, an `ECHO_ACP_SCRIPT` file map/queue, then
  verbatim echo. It cannot call back into the system — this is the
  piece to extend.
- `echo` is a first-class agent kind for both secretary sessions and
  dispatched workers (`blue-agent/blue_agent/journal.py` AGENTS;
  `docs/agent_config.example.yaml` documents `agent: echo`).
- The secretary home seed (`home-skel/`) already ships
  `scripts/secretary-tools`, so the tool surface is reachable from
  inside the env home.
- Known live bug this harness should have caught: after a container
  restart the daemon pidfiles in `~/.cache/blue-director/screen-sessions`
  kept stale start-times while PIDs were recycled, so `blue-launch -r`
  refused with "another user's service". A restart-resilience check
  belongs in the fast lane.

## Design

### 1. Smart echo backend — `__cmd:` replies in echo-acp

Extend `echo-acp/echo_acp/agent.py` `_reply` with a command prefix:

- `__cmd:<tool> <json-args>` — run the secretary tool and reply with
  its JSON result. Examples:
  - `__cmd:list_projects`
  - `__cmd:project_create {"name":"test"}` (exact params per
    `secretary-tools list`)
  - `__cmd:create_plan_draft {"title":"...","body":"..."}` then
    `__cmd:dispatch_plan {...}`
- Implementation: subprocess `scripts/secretary-tools <tool>
  <json>` (or `--arg` pairs) with cwd = the session workspace, a hard
  timeout (~120s), stdout JSON truncated to a sane reply size, stderr
  surfaced on failure. The tool script resolves the director URL via
  Port Keeper env (`PKEEPER_GROUP/PKEEPER_ENV/PKEEPER_ROLE`) — verify
  the ACP spawn env carries them or pass `SECRETARY_URL` explicitly.
- Keep it deterministic and side-effect-explicit: the prefix is the
  contract; document it in the `echo-acp` docstring and
  `docs/agent_config.example.yaml` next to `agent: echo`.
- Gate behind `ECHO_ACP_TOOLCALLS=1` (env) so existing e2e/dev stacks
  that bind echo are unaffected unless they opt in — the release env
  config sets it for the secretary agent only if needed (decide
  during implementation; default ON inside echo-acp is also
  acceptable since it is a test-only agent).

### 2. Manual runner — `scripts/e2e/release-e2e.sh`

Bash orchestrator in the style of `docker/release/stack.sh` and
`scripts/e2e/e2e-live.sh`. Never wired into CI or `stack.sh smoke`.

Common boot for both lanes:
- mktemp `--state-dir` / `--config-dir` (throwaway vault + state),
  `stack.sh --name <unique> up`, wait `/health`, enroll a throwaway
  human client for Basic auth (same trick as `cmd_smoke`).
- Always `stack.sh down` (+ `--no-volume`-style cleanup of the temp
  dirs) on exit; `--keep` flag to preserve for debugging.

**`fast` lane scenario** (all through `POST /chat` with Basic auth,
driving the echo secretary):
1. `__cmd:agent_backend` / `__cmd:list_projects` — tool surface
   reachable end-to-end.
2. `__cmd:project_create` a `release-e2e` project — proves the git
   lane: canonical remote minted, checkout provisioned.
3. `__cmd:list_plans`/`create_plan_draft` + `__cmd:dispatch_plan`
   with `agent: echo` — proves the worker path; poll
   `agent_sessions`/`plan_queue` until the turn completes.
4. Git assertions: `git ls-remote` / clone over
   `ssh://git@127.0.0.1:8011/<repo>.git` from inside the container —
   covers the SSH setup the user found incomplete.
5. Restart resilience: `docker restart <name>`, then
   `blue-launch -r agent` must succeed (regression for the stale
   pidfile bug) and `/health` must answer.
6. `blue-launch -S` — every expected service up.

**`live` lane scenario** (manual, slow — real credentials):
1. Seed secrets non-interactively: pipe answers into
   `blue-setup --only admin,devin,groq` (or `port-keeper secret set`
   directly — decide; blue-setup path also smoke-tests setup itself).
   Keys come from env vars / a gitignored `.env.release-e2e` — never
   committed.
2. Switch `agent.secretary.agent` to `devin` via `blue-setup --only
   agent` or config edit + conversation recreate.
3. Same scenario shape as fast but with natural-language prompts:
   "create a new project called release-e2e-live", then dispatch a
   trivial plan; verify `project_status`/`agent_sessions` show real
   progress. Groq key verified by an uploaded-take transcription or a
   direct vault read + STT probe (keep it optional/bounded).

### 3. `blue-setup` verify mode (setup-gap coverage)

Add `blue-setup --check` (or a sibling `blue-doctor`): read-only report
of every setup surface — which vault slots are set (admin client,
DEVIN/ANTHROPIC/GROQ/GITHUB keys), gitserver ssh handshake
(`ssh -T git@127.0.0.1:8011` style probe), tailscale login state,
`agent.secretary.agent` value, env_services sanity. The fast lane
runs it and asserts the zero-credential baseline; the live lane
asserts the seeded slots. This turns "setup incompleto" into a
visible, testable surface instead of tribal knowledge.

### 4. Docs

- `docs/operations/release-image.md` — new "E2E testing" section:
  the two lanes, how to run, credential handling.
- `docs/agent_config.example.yaml` — document the `__cmd:` prefix
  under `agent: echo`.
- `AGENTS.md` §10 — one line pointing at the manual runner so agents
  know it exists and when to run it.
- `docs/README.md` index if a new doc file is added (prefer extending
  release-image.md).

## Out of scope / follow-ups

- Non-root user inside the container (the user's stated next step):
  needs image USER changes, vault/home ownership, pkeeper perms —
  deserves its own plan once this harness exists.
- `BLUE_INNER_USERS=multi` lane coverage — the harness boots single;
  multi can be a third profile later.
- No DinD / `runtime: docker` agent runtimes (documented honest
  limit).

## Files

- `echo-acp/echo_acp/agent.py` — `__cmd:` prefix handling.
- `docker/release/setup.sh` — `--check` verify mode (menu-aware:
  report per-step slot state, not just vault keys).
- `docker/release/install.sh` — only if the runner needs a
  non-interactive equivalent for temp-dir boots (it already takes env
  overrides; verify it composes with mktemp state dirs).
- `scripts/e2e/release-e2e.sh` — new manual runner (fast + live).
- `docs/operations/release-image.md`, `docs/agent_config.example.yaml`,
  `AGENTS.md` — docs.
- Possibly `blue-agent` spawn env — only if `secretary-tools` URL
  resolution needs explicit env for ACP subprocesses.

## Verification

- `bash -n` on new/changed shell; `python -m unittest` for echo-acp if
  it gains tests (add a small `echo-acp` test for `__cmd:` parsing
  with a stubbed runner).
- `scripts/e2e/release-e2e.sh fast` green on this machine; `live` run
  once manually with real keys before calling the plan done.

