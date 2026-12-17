# Blue Director documentation

Canonical index and maintenance guide for the project's documentation.
Audience: coding agents and maintainers deciding *where* a fact belongs.

## Hierarchy

1. **`README.md** — project entry point: what Blue Director is, the
   shortest quickstart, links into this index. No detail lives only there.
2. **`docs/README.md`** (this file) — documentation index and ownership
   rules.
3. **Feature reference** — what exists and where it lives in code:
   - `docs/project-features-desc.md` — top-level feature index and
     architecture map. Update it only when a major capability is added or
     removed, or the high-level architecture changes.
   - `docs/project-features/*.md` — one document per ownership boundary
     (subsystem). These summarize capabilities and point at the code;
     they are not protocol or operations manuals.
4. **Deep documentation** — the canonical detail:
   - `docs/reference/` — protocols, formats, contracts and deep behavior.
   - `docs/operations/` — deployment, runtime environments and operator
     workflows.
   - `docs/config.example.yaml` and `docs/agent_config.example.yaml` —
     canonical for concrete config keys (see `AGENTS.md` §12).

## Canonical index

Feature reference:

- `docs/project-features-desc.md` — feature index + architecture map.
- `docs/project-features/bluedirector.md` — secretary server,
  conversations, turns, tools, REST surface, secretary home.
- `docs/project-features/voice-and-stt.md` — voice server, shared STT
  service, TTS, recordings, voice REST.
- `docs/project-features/agent-orchestration.md` — dispatch, plan queues,
  worktrees, repo administration, agent sessions.
- `docs/project-features/blueclient.md` — web client UI and frontend
  state.
- `docs/project-features/blue-hud.md` — HUD transcript app.
- `docs/project-features/blue-smart.md` — Android app.
- `docs/project-features/blue-sms.md` — SMS Android app + SMS client.
- `docs/project-features/blue-telegram.md` — Telegram bot client.
- `docs/project-features/agent-runtime-and-deployment.md` — install,
  launchers, environments, remote access, agent users (`bsec`).
- `docs/project-features/docker-runtime.md` — dockerized stack, gitserver
  integration, compose orchestration.
- `docs/project-features/port-keeper.md` — port ownership, env/service
  roles, identity and credential access.
- `docs/project-features/testing-and-development.md` — test architecture
  and environment conventions.

Reference (`docs/reference/`):

- `event-bus.md` — secretary bus contract: event ids, kinds, turns,
  sources, speaker assignment, message directives, client focus.
- `agent-usage-guide.md` — secretary server API and `agent_config.yaml`
  walkthrough for operators and client authors.
- `devin-acp-second-user.md` — agent-user OS isolation model: spawn
  chain, env allowlist, lifecycle scripts, `safe.directory`.
- `stt-corpus.md` — STT corpus capture/replay format for silence-gate and
  WER regression testing.

Operations (`docs/operations/`):

- `deployment-modes.md` — canonical deployment-mode vocabulary
  (`host-single`, `host-multi`, `docker-multi`, `docker-single`),
  invariants, testability matrix.
- `dev-as-secretary.md` — dev stack under the `secretary` user, live-e2e
  auth seeding, `dev_e2e` reset.
- `docker-single-testbed.md` — fat-container env mode:
  `agent.env_mode: docker-single` + `agent.docker_single` config, the
  `bdocker -e <env>` lifecycle, the `stack.sh`/`e2e-docker-single.sh`
  lanes, smoke gates.
- `release-image.md` — the distributable GHCR image
  (`docker/release/`): pull-and-run install, `blue-setup` first-run
  CLI, volumes/ports, upgrade/backup, GHCR publish.
- `docker-director.md` — director/secagent/worker containers, isolated
  networking, director-managed git, compose lifecycle.
- `docker-secagent.md` — secagent-in-Docker specifics.
- `ephemeral-dev-envs.md` — `bdev` throwaway stacks and shared-secret
  provisioning.
- `gitserver.md` — shared canonical git store: reachability, keys,
  append-only store, GitHub mirroring.
- `bdocker.md` — Docker-first install + lifecycle (`scripts/bdocker/`).

Config examples (canonical for keys): `docs/config.example.yaml`,
`docs/agent_config.example.yaml`.

Component-local docs kept in place: `blue-sms/README.md` (SMS wire
protocol + control header), `blue-telegram/README.md` (Telegram bot
commands + config), `port-keeper/docs/port-keeper-api.md` (keeper API),
`claude-acp/README.md`, `blue-utils/` scripts.

## Ownership and routing

| Topic | Feature file (what/where) | Canonical detail (how) |
|---|---|---|
| Bus events, turns, speakers, directives, focus | `docs/project-features/bluedirector.md` | `docs/reference/event-bus.md` |
| Secretary REST, tools, sessions, home | `docs/project-features/bluedirector.md` | `docs/reference/agent-usage-guide.md` |
| Mic, STT, silence gate, TTS, takes | `docs/project-features/voice-and-stt.md` | `docs/reference/stt-corpus.md` |
| Dispatch, queues, worktrees, repo ops | `docs/project-features/agent-orchestration.md` | `docs/reference/devin-acp-second-user.md` |
| Web client UI | `docs/project-features/blueclient.md` | `docs/reference/event-bus.md` |
| HUD | `docs/project-features/blue-hud.md` | `docs/reference/event-bus.md` |
| Android app | `docs/project-features/blue-smart.md` | `docs/reference/event-bus.md` |
| SMS | `docs/project-features/blue-sms.md` | `blue-sms/README.md` |
| Telegram | `docs/project-features/blue-telegram.md` | `blue-telegram/README.md` |
| Install, launch, envs, tailscale, `bsec` | `docs/project-features/agent-runtime-and-deployment.md` | `docs/operations/deployment-modes.md`, `docs/operations/dev-as-secretary.md`, `docs/operations/ephemeral-dev-envs.md`, `docs/operations/docker-single-testbed.md`, `docs/operations/release-image.md` |
| Docker stack | `docs/project-features/docker-runtime.md` | `docs/operations/docker-director.md`, `docs/operations/docker-secagent.md`, `docs/operations/gitserver.md` |
| Docker-first lifecycle | `docs/project-features/docker-runtime.md` | `docs/operations/bdocker.md` |
| Ports, identity, credentials, grants | `docs/project-features/port-keeper.md` | `port-keeper/docs/port-keeper-api.md` |
| Tests | `docs/project-features/testing-and-development.md` | `AGENTS.md` §10–§13 (commands) |
| Config keys | mention in owning feature doc | `docs/config.example.yaml`, `docs/agent_config.example.yaml` |

## Maintenance rules

- Every plan states its documentation impact before implementation; a
  plan with no documentation impact says so explicitly.
- When a change affects a subsystem, update that subsystem's file under
  `docs/project-features/`; update the owning reference/operations
  document when protocol or operational behavior changes.
- Update `docs/project-features-desc.md` only for new/removed major
  capabilities or architecture changes.
- Config key changes update the config examples (`AGENTS.md` §12);
  mandatory verification commands live only in `AGENTS.md`.
- Never duplicate detail between a feature doc and a deep-dive doc:
  summarize in the feature doc and link to the canonical document.
- Feature docs describe *what exists and where it lives*; operations
  docs describe *how to run it*; reference docs describe *protocols,
  formats and deep behavior*.
- Ephemeral plan files are never referenced from permanent
  documentation — see `AGENTS.md` §9 for the rule.
