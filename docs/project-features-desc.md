# Blue Secretary — project features

Blue Secretary is a voice/text personal secretary that turns speech into
plans for coding agents. A local voice server records the microphone,
the shared STT service transcribes it, and the secretary server runs the
conversation on a coding-agent backend (Devin or Claude), speaking the
reply back or rendering it in a client. Dispatched plans run as
dedicated OS users (or Docker containers) on their own checkouts, queued
and chained per project.

```
                 +-------------------- bus: WS /events -------------------+
                 |                                                      |
 [mac mic] -> voice server (:8765) -> shared STT service (:8773)         |
                 |  prompt (fire-and-forget)          ^                  |
                 v                                    | WS /stream       |
           secretary server (:8766) <---+             |                  |
                 |  turns, conversations,             |                  |
                 |  tools, plan queues                |                  |
                 v                                    |                  |
        secagent sidecar (:8771) -> secretary's agent session            |
        worker sidecar (:8767) -> dispatched agent sessions (OS users    |
                                or Docker containers via gitserver)     |
                                                                        |
 blueclient (vite :5177) -- text/voice chat, plans, agents, projects ----+
 blue-hud -- browser mic -> STT service WS /stream?codec=opus (direct)
 blue-smart (Android) -- takes + bus replies ----------------------------+
 blue-sms -- SMS app -> client container (adb-reverse localhost TCP/JSON + director bus)
 blue-telegram -- bot container (Telegram Bot API poll + director bus)
```

Port Keeper owns every port, service identity and credential; the stack
launcher (`bdirector`/`scripts/blauncher` — the frozen
`run_blue_director.sh` is the fallback — or `bdocker` for the
Docker-first path) wires one `screen`/daemon session per env
(`dev`, `beta`, ephemeral `dev-*`, resettable `dev_e2e`).

## Feature index

Each document summarizes what exists and where it lives; protocols and
operations are linked to their canonical deep-dive docs.

- **Secretary server** — `docs/project-features/bluedirector.md`:
  conversations, turns, per-conversation queues, per-client focus,
  backends, tools, plan drafts, secretary home, hot-reloaded config.
  Contract: `docs/reference/event-bus.md`,
  `docs/reference/agent-usage-guide.md`.
- **Voice + STT** — `docs/project-features/voice-and-stt.md`: mic
  recording, shared whisper service, silence gate, VAD segmentation, HUD
  stream, `say` TTS, barge-in, takes, voice REST.
  Corpus format: `docs/reference/stt-corpus.md`.
- **Agent orchestration** — `docs/project-features/agent-orchestration.md`:
  dispatch, branch modes, dirty/divergence gates, worktrees, plan
  queues, repo administration, finish-publish session tags, worker
  exec, agent users.
  Isolation design: `docs/reference/devin-acp-second-user.md`.
- **Web client** — `docs/project-features/blueclient.md`: chat, voice
  mode, drawers (conversations/plans/agents/projects/search), browser
  TTS, drafts.
- **HUD** — `docs/project-features/blue-hud.md`: live rolling transcript
  and STT stream tuning.
- **Android** — `docs/project-features/blue-smart.md`: hands-free client,
  media controls, bus replies, dev variant + remote deploy.
- **SMS** — `docs/project-features/blue-sms.md`: SMS Android
  gateway app + SMS client container bridging the director bus
  (`blue-sms/README.md` has the wire protocol + `__hdr` grammar).
- **Telegram** — `docs/project-features/blue-telegram.md`: bot
  container bridging Telegram chats to the director bus, one follower
  per chat (`blue-telegram/README.md` has commands + config).
- **Runtime & deployment** — `docs/project-features/agent-runtime-and-deployment.md`:
  installer, launchers, envs (`bdev`, `dev_e2e`), `bsec`, Tailscale,
  host sleep. Ops: `docs/operations/deployment-modes.md` (mode
  vocabulary), `docs/operations/dev-as-secretary.md`,
  `docs/operations/ephemeral-dev-envs.md`.
- **Docker runtime** — `docs/project-features/docker-runtime.md`:
  dockerized agents/secagent/director, shared gitserver, isolated
  networking, director-managed git, bdocker. Ops:
  `docs/operations/docker-director.md`, `docs/operations/docker-secagent.md`,
  `docs/operations/gitserver.md`, `docs/operations/bdocker.md`.
- **Port Keeper** — `docs/project-features/port-keeper.md`: port
  ownership, envs, identity/credential vault, verb-scoped grants,
  `user:H1` auth.
- **Testing** — `docs/project-features/testing-and-development.md`:
  unittest suite, Playwright e2e + live e2e, Docker installer matrix,
  Android e2e. Commands: `AGENTS.md` §10–§13.
- **Config** — canonical keys: `docs/config.example.yaml` (voice/server),
  `docs/agent_config.example.yaml` (secretary/agent).

## Documentation maintenance

`docs/README.md` is the canonical documentation index and ownership
guide: which file owns each topic, when to update the feature index vs.
a modular doc vs. a deep-dive doc, and the rule that every plan states
its documentation impact before implementation. Keep this file a concise
index — detail belongs in the owning document.
