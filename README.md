# Blue Director

A personal secretary that turns text or speech into plans for coding
agents.

## Install

### Manual Install — just docker container

Safe zero-trust install.

```bash
# Where all the blue director information will be stored (mounted on the docker container)
mkdir -p ~/blue-director-data

# Download and run the docker (Docker should be installed and running)
docker run -d --init --name blue-director -p 8080:5177 -e BLUE_ENV=prod -v ~/blue-director-data:/data ghcr.io/joaduo/blue-director:latest

# Finish setup
docker exec -it blue-director blue-setup   # first-run setup
```

Runs everything inside the container with nothing
executed on the host, and you drive plain `docker` commands yourself.

### Quick Install

```bash
curl -fsSL https://bluedirector.dev/install.sh | bash
```

Fetches and runs the `blue` installer/manager: it lands on PATH as
`~/.local/bin/blue`
You need Docker already installed and running.

`blue status` verifies the container is up; `blue setup` re-runs the
checklist any time. Details: `docs/operations/release-image.md`
(incl. testing the whole release lane against a scratch GitHub
account via `BLUE_REPO_SLUG`).

### What `blue-setup` asks for

An interactive checklist — everything is opt-in:

- **admin login** — the web-client user/password, needed to log in at
  `http://localhost:8080/`
- **agent credential** — a Claude Code OAuth/API token or a Devin API
  key so the secretary can run real coding sessions (it stays a demo
  `echo` responder otherwise)
- **Groq API key** — only for cloud speech-to-text on uploaded audio
- optionally: GitHub push tokens, Tailscale publish, container sudo

## Architecture

The director server runs the conversation on a coding-agent
backend (Devin or Claude ACP) — plan drafts, agent dispatch, plan
queues, repo administration and multi-env stacks.

Shared STT service transcribes it on-device (MLX
Whisper), and the reply TTS is rendered in the
web client or Android app.

```
                           STT <-> director server
                                          |  event bus
              blueclient / blue-smart <---+
                                          v
                  secagent + worker sidecars -> agent sessions
                  (dedicated OS users or Docker containers)
```


## Where things live

- `bluedirector/` — director server
- `blue-agent/` — sidecar broker hosting agent CLI sessions (workers)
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


## Contribution and status

Contributions and ideas are welcomed.

Feel free to open an issue.
