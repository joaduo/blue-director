# Blue Director

A personal secretary that turns text or speech into plans for coding
agents.

## Install

Two lanes — both need Docker already installed and running.

### Quick — `curl | bash`

```bash
curl -fsSL https://raw.githubusercontent.com/joaduo/blue-director/main/docker/release/blue.sh | bash
```

Fetches and runs the `blue` installer/manager: it lands on PATH as
`~/.local/bin/blue`, pulls the image, starts the container and waits
for health — the first run pulls a multi-GB image, so it takes a few
minutes. First-run setup stays opt-in: `blue setup` opens the
credential checklist whenever you're at a terminal. Afterwards manage
with `blue status`, `blue logs`, `blue update`, `blue restart`,
`blue down`, `blue up`.

### Safe — `docker run` only

No host scripts — nothing is fetched or executed outside the
container:

```bash
# assumes Docker is installed and running
mkdir -p ~/blue-director-data
docker run -d --init --name blue-director -p 8080:5177 -e BLUE_ENV=prod -v ~/blue-director-data:/data ghcr.io/joaduo/blue-director:latest
docker exec -it blue-director blue-setup   # first-run setup
```

The trade-off: safe runs everything inside the container with nothing
executed on the host, and you drive plain `docker` commands yourself;
quick installs the `blue` manager for the lifecycle verbs (`update`,
`status`, recreate on drift).

### What `blue-setup` asks for

An interactive checklist — everything is opt-in:

- **admin login** — the web-client user/password, needed to log in at
  `http://localhost:8080/`
- **agent credential** — a Claude Code OAuth/API token or a Devin API
  key so the secretary can run real coding sessions (it stays a demo
  `echo` responder otherwise)
- **Groq API key** — only for cloud speech-to-text on uploaded audio
- optionally: GitHub push tokens, Tailscale publish, container sudo

`blue status` verifies the container is up; `blue setup` re-runs the
checklist any time. Details: `docs/operations/release-image.md`.

The director server runs the conversation on a coding-agent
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
