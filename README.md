# Blue Director

A personal secretary that turns text or speech into plans for coding
agents. The director server runs the conversation on a coding-agent
backend (Devin or Claude ACP) — plan drafts, agent dispatch, plan
queues, repo administration and multi-env stacks.

Shared STT service transcribes it on-device (MLX
Whisper), and the reply TTS is rendered in the
web client or Android app.

```
                            STT -> director server
                                          |  event bus
              blueclient / blue-smart <---+
                                          v
                  secagent + worker sidecars -> agent sessions
                  (dedicated OS users or Docker containers)
```

## Docker install (no checkout needed)

On any machine with Docker, the whole stack ships as one public image
— `docker/release/install.sh` is three commands
(`mkdir` + `docker run` + `docker exec … blue-setup`), so read it,
then run it:

```bash
curl -fsSL https://raw.githubusercontent.com/joaduo/blue-director/main/docker/release/install.sh -o install.sh
bash install.sh    # then open http://localhost:8080/
```

A guided variant (`install-full.sh` — docker check, waits for boot)
is what `curl | bash` points at; run from a file it also installs
itself as `blue` into `~/.local/bin` for later re-runs/upgrades.
Details: `docs/operations/release-image.md`.

## Requirements

- macOS (Apple Silicon for the bundled STT path); Ubuntu 26.04
  x86_64/aarch64.
- [uv](https://docs.astral.sh/uv/) (`brew install uv`)
- `ffmpeg` (`brew install ffmpeg`) — decodes uploaded audio
- Node.js 20.19+ or 22.12+ — only for the `blueclient/` web UI
- A coding agent CLI (Devin or Claude) for the agent backend

## Quickstart

```bash
scripts/install          # non-sudo, idempotent bootstrap
bdirector -dev           # whole dev stack (screen session per service)
bdirector -dev -S        # status
bdirector -dev -k env    # stop
```

`bdirector -dev --echo` runs an agent-free smoke test.

Configs seed into
`~/.config/blue-director/` (`config.yaml` + `agent_config.yaml`,
`<env>.`-prefixed per env).
Secrets go in `local.env` (mode 600).
The secretary home (the agent's workspace repo) is provisioned by
`bsec user add` / `scripts/setup/create_secretary_home_repo.sh`.

For a single piece instead of the stack:

```bash
uv run python -m bluedirector serve            # director :8766
uv run python -m bluedirector voice stt        # shared STT service :8773
cd blueclient && npm install && npm run dev    # web client :5177
```

Voice is optional. On first use the models download in the background
(Whisper ~1.5 GB, Chatterbox + S3Tokenizer ~3.2 GB) and macOS asks for
microphone permission on the first recording.

## Where things live

- `bluedirector/` — director server + `voice/` subpackage
- `blue-agent/` — sidecar broker hosting agent CLI sessions
- `blueclient/`, `blue-smart/`, `blue-sms/`,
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
