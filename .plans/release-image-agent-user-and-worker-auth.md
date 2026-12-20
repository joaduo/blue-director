# Release image: agent user + worker auth + persistent project checkouts

**Status: done** — all four findings implemented (see "What landed").

Follow-up hardening for `docker/release/` after first real use. Three
findings from a live container where the user completed `blue-setup`
(Devin auth + Groq key) and the secretary worked for chat, but project
tools and dispatch failed.

## Findings (verified on the running container)

### 1. No agent user in the single-user lane

`provision.sh` seeds `prod.agent_config.yaml` with the comment "no
`agent.secretary.user`, no `agent_users`" — sessions spawn as the
invoking uid (root). But `project_create` / `bsec project add` /
dispatch all resolve an **agent user** to own the checkout, and with
no `agent_users` map the secretary reports "no user for the agent".

Minimum viable secretaries (Devin auth + `GROQ_API_KEY`) should be
enough to create projects and dispatch — that is the product promise.

**Fix direction**: seed a default `agent.runner.agent_users` entry in
the single-user template — e.g. a single `agent` (or `root`) user with
`projects_paths`/`projects` — so project tools work out of the box.
Multi lane already seeds users from `docker/release/users.yaml`; the
single lane needs the same shape with one built-in user. Decide whether
that user is a real container uid (provision can `useradd`, like it
does for `git`) or just the `root` entry — root is simplest and matches
"everything runs as the invoking uid".

### 2. Worker (runner) auth 401 — sidecar lifecycle mismatch

Symptom in director log: `initial runner config push failed: blue-agent
error 401: authentication required`, and `BLUEBUTTON_RUNNER_URL`
pointing at `http://127.0.0.1:8000` while the provisioned `wk` service
lives on `:8767`.

What happened on the test box: the `wk` blue-agent sidecar was not
running; a `blue_agent serve --port 8000` had been started by hand
(interactive pts, no `PKEEPER_*` env), and the env was relaunched with
the runner URL aimed at it. The director's config push then failed
401 because that instance doesn't hold the env's keeper identity.

Two things to fix/harden:

- **Launch consistency**: whatever relaunches the env must keep
  `BLUEBUTTON_RUNNER_URL` pointed at the provisioned sidecar port
  (`:8767`), never at an ad-hoc instance. Check `launch.sh` /
  `blue-launch` for where `BLUEBUTTON_RUNNER_URL` is set and whether a
  stale value can survive a re-launch.
- **Sidecar supervision**: `wk` died (sidecar log shows a clean
  shutdown) and nothing restarted it — the env kept running degraded.
  Either the supervisor should restart it, or `blue-launch -S`/health
  should surface "runner down" loudly. Also worth checking *why* it
  shut down (log ends after a `/docs` probe).

### 3. Project checkouts land outside persistent state

With `agent_users.root.path: "~/projects"`, checkouts resolve to
`/root/projects` inside the container — container layer, lost on
`docker rm`. User data must live under `/data` (the whole point of the
mount layout).

**Fix direction**: point the seeded agent user's `path` at a persisted
location — e.g. `/data/home/<env>/projects` or `/home/agent/projects`
(`/data/homes` is already bind-mounted) — and document it. Re-cloning
from the in-container gitserver is cheap, but plans/memory edits users
make in checkouts should survive.

### 4. Secretary stays on echo after credentials are enrolled

The env boots with the secretary on the `echo` ACP agent so the stack
works credential-free — good default. But after `blue-setup` collects
Devin/Claude credentials, nothing switches
`agent.secretary.agent` off echo nor restarts the services that read
it, so the user keeps talking to the echo agent and concludes the
setup "didn't work".

**Fix direction**: when a setup step enrolls an agent credential
(Devin or Claude), offer to apply it — set `agent.secretary.agent`
to that agent in the env's `agent_config.yaml` (respecting an explicit
existing choice) and restart the affected services, asking the user
first ("restart the env to activate Devin? [Y/n]"). Re-running
`blue-setup` must be idempotent and must not clobber a manual switch.

Related footgun seen in the wild: the user, expecting the worker to
exist, manually started `blue_agent serve --port 8000` — an ad-hoc
instance without the env's keeper identity — and relaunched the env
against it, producing the 401s in finding 2. The setup/restart flow
should make the provisioned `wk` service the obvious and only runner;
docs should say "don't start blue-agent by hand".

## Scope

- `docker/release/provision.sh` — single-lane `agent_users` seed,
  persistent checkout path, (maybe) an `agent` OS user if we don't use
  root.
- `docker/release/launch.sh` / `blue-launch` — runner URL consistency,
  sidecar restart/supervision.
- `docker/release/setup.sh` — possibly a step that verifies/prints the
  agent user (or fold into `admin`); keep the checklist optional.
- `docs/operations/release-image.md` — document the default agent
  user, where checkouts live, and the runner-port contract.
- Tests: extend the release smoke (`stack.sh smoke`) to assert an
  agent user exists and a project_create/dispatch dry path works.

## Non-goals

- Multi-user lane already handles agent users via `users.yaml`.
- No changes to host-multi installs — this is release-image only.

## Verification

- Fresh volume → `install.sh` → `blue-setup` (devin+groq only) →
  secretary can `project_create` a repo and the checkout lands under a
  persisted path; runner push succeeds (no 401 in director log);
  after enrolling Devin the secretary actually answers as Devin (not
  echo); `docker rm` + reinstall keeps the checkout.

## What landed

- **`bsec/users.py`** — `_self_user()` (pwd uid == euid); the
  `--single-user` export refusal now only rejects foreign-uid
  `agent_users` (a self entry like `root` is the invoking uid, not
  isolation). Needed because `single_user=1` is forced on Linux so
  `bsec config --for secagent --single-user` runs on every launch.
  Coverage: `test_single_user_export_allows_self_uid`.
- **`docker/release/provision.sh`** — exports `USER`/`LOGNAME` (bsec
  CALLER); seeds `agent_users.root` (`path: /home/agent/projects` —
  `/home` → `/data/homes` bind, survives `docker rm`),
  `agent_user_setup_scripts`, `agent.projects.repos_root:
  /data/git-local`, and `agent.secrets` targeting
  `shared/blue-agent` (the mirror BOTH sidecars export — an env-role
  slot would only reach `wk`). Plumbing block: `blueagents` group,
  dirs, `install_libexec()` + `install_claude_binary()` (the self-user
  spawn needs `/usr/local/libexec/blue-agent/*`), and a
  `port-keeper grant` giving the director read+create+update+delete on
  `shared/blue-agent:*` (seed_grants only covers env roles). Multi
  lane graft switched to the shared targets too.
- **`docker/release/launch.sh`** — `BLUE_AGENT_DOCKER=1` (root
  self-user marker), unsets stale `BLUEBUTTON_RUNNER_URL`/
  `BLUEBUTTON_SECAGENT_URL`, refuses `-p/--ports` remaps (ports are
  provisioned pins — this is how the ad-hoc `:8000` sidecar incident
  happened).
- **`docker/release/entrypoint.sh`** — watchdog loop: every 30s, while
  the `bluebutton-<env>` session lives, `-S`-probes pk/dr/wk/sec/web
  and `-s`-restarts dropouts (the clean `wk` shutdown in finding 2
  left the env serving 401s); killed in `shutdown()` before `-k env`,
  exits on its own when the session vanishes.
- **`docker/release/setup.sh`** — agent creds now write to
  `shared/blue-agent` (matching the allowlist); `vault_id()` resolves
  `shared/<role>`/bare/full forms. New helpers: `secretary_agent`,
  `set_secretary_agent` (extracted from `step_agent`),
  `offer_sidecar_restart` (`blue-launch -r sec,wk` — fresh creds only
  load at sidecar boot), `offer_agent_apply` — after devin/claude
  enrollment, offers to switch `agent.secretary.agent` off `echo`
  (never clobbers an explicit choice; closed stdin → notes only, no
  prompts) then offers the restart.
- **`docker/release/stack.sh`** — smoke asserts `agent_users` seeded,
  `/home/agent/projects` exists, `bsec project add`/`rm` round-trips
  `smoke-probe` (host or gitserver canonical per `--git` lane), plus
  the vault round-trip moved to the shared mirror.
- **`docs/operations/release-image.md`** — watchdog row, root
  self-user + `/home/agent/projects` persistence + "never hand-start
  blue-agent" runner contract, `shared/blue-agent` vault slot, the
  post-enrollment apply/restart offer, new smoke items, `git-local/`
  on the `/data` volume.

Not covered: a real container boot (`stack.sh up` needs docker) — the
smoke script changes run on the next `stack.sh smoke` invocation.
