# Blue Secretary

A voice/text personal secretary that turns speech into plans for coding
agents. A local FastAPI voice server records the Mac microphone, the
shared STT service transcribes it on-device (MLX Whisper), and the
secretary server runs the conversation on a coding-agent backend (Devin
or Claude ACP), speaking the reply back with `say` or rendering it in
the web client, HUD, or Android app.

```
[mac mic] -> voice server -> shared STT service -> secretary server
                                                      |  event bus
              blueclient / blue-hud / blue-smart <----+
                                                      v
                          secagent + worker sidecars -> agent sessions
                          (dedicated OS users or Docker containers)
```

When the transcript reaches the secretary it becomes a fire-and-forget
`prompt` on the event bus; the reply streams back as bus events and is
spoken by whichever client the secretary assigned the turn to (browser,
voice server, phone — or nobody). Text chat, plan drafts, agent
dispatch, plan queues, repo administration and multi-env stacks are all
part of the same server.

## Requirements

- macOS (Apple Silicon for the bundled STT path); Ubuntu 26.04
  x86_64/aarch64 for the host-single core stack (no local voice).
- [uv](https://docs.astral.sh/uv/) (`brew install uv`)
- `ffmpeg` (`brew install ffmpeg`) — decodes uploaded audio
- Node.js 20.19+ or 22.12+ — only for the `blueclient/` web UI
- A coding agent CLI (Devin or Claude) for the secretary backend;
  `--echo` works agent-free

## Quickstart

```bash
scripts/install          # non-sudo, idempotent bootstrap
bdirector -dev           # whole dev stack (screen session per service)
bdirector -dev -S        # status
bdirector -dev -k env    # stop
```

`bdirector -dev --echo` runs an agent-free smoke test. Ports come from
Port Keeper (`blue-secretary/<env>/<role>`) — there is no fallback
table, so the keeper must be reachable. Configs seed into
`~/.config/blue-secretary/` (`config.yaml` + `agent_config.yaml`,
`<env>.`-prefixed per env); secrets go in `local.env` (mode 600). The
secretary home (the agent's workspace repo) is provisioned by
`bsec user add` / `scripts/setup/create_secretary_home_repo.sh.

On first use the models download in the background: Whisper (~1.5 GB)
and Chatterbox + S3Tokenizer (~3.2 GB). macOS asks for microphone
permission on the first recording.

For a single piece instead of the stack:

```bash
uv run python -m bluedirector voice serve      # voice API :8765
uv run python -m bluedirector voice stt        # shared STT service :8773
uv run python -m bluedirector serve            # secretary :8766
cd blueclient && npm install && npm run dev    # web client :5177
```

## Where things live

- `bluedirector/` — secretary server + `voice/` subpackage
- `blue-agent/` — sidecar broker hosting agent CLI sessions
- `blueclient/`, `blue-hud/`, `blue-smart/`, `blue-sms/`,
  `blue-telegram/` — clients
- `bsec/` — agent-user + project + docker/gitserver/sms/telegram CLI
- `port-keeper/` — port/token registry (shared infrastructure)
- `docker/` — agent image, gitserver, worker guard, director
- `blue-utils/` — rules + `git-branch-*` tools delivered per dispatch
- `home-skel/` — secretary-home template; `scripts/` — launchers/setup
- `tests/`, `blueclient/e2e*/`, `blue-smart`/`blue-sms` suites — testing

## Documentation

- `docs/README.md` — canonical documentation index and ownership guide
- `docs/project-features-desc.md` — feature index + architecture map,
  with modular docs under `docs/project-features/`
- `docs/reference/` — protocols and contracts (event bus, agent API,
  agent-user isolation, STT corpus)
- `docs/operations/` — environments, Docker runtime, gitserver, bdocker
- `docs/config.example.yaml` + `docs/agent_config.example.yaml` —
  canonical config key references
- `AGENTS.md` — project directives and mandatory verification commands

Detailed install/operations (dev-as-secretary, ephemeral envs, Linux
setup, Docker-first `bdocker`) live in `docs/operations/`; per-subsystem
capabilities live in `docs/project-features/`.
