# Port Keeper

Local port & token registry for development services. Services ask Port
Keeper "which port is mine?" with a `(group, env, role)` identity and always
get the same port back. Optionally they can request a shared secret (token)
that other clients retrieve via `/resolve` to authenticate against them.

- **Primary interface is the CLI** — `port-keeper register/resolve/launch`
  read and write `registry.yaml` directly (flock-protected); no daemon
  needed.
- An **optional FastAPI server** (`port-keeper serve`) exposes the same
  operations over HTTP with Swagger UI at `/docs`, for clients that prefer
  it.
- **Client installs** — a `server_url:` key in `port_keeper.yaml` marks the
  install as a client of a remote daemon: `get`/`register`/`launch`/`list`/
  `identity`/`credential`/`env` go over HTTP and the file-owner commands
  refuse rather than touch a non-authoritative local `registry.yaml`.
  The stdlib `pkeeper`/`client.py` path is HTTP-only regardless.
- YAML persistence, hand-editable, hot-reloaded on every access.
- Localhost only. No auth — the machine is the trust boundary.

## Install & run

```sh
uv sync
uv run port-keeper register myapp dev api   # claim a port, no server
uv tool install .                         # optional: `port-keeper` on PATH
uv run port-keeper serve                  # optional HTTP daemon :3000
```

Config lives at `~/.config/port-keeper/port_keeper.yaml` (created by you,
all keys optional):

```yaml
port: 3000                       # Port Keeper's own well-known port
host: 127.0.0.1                  # localhost only — do not change
port_range: [8000, 9000]         # allocatable range
chunk_size: 10                   # ports per (group, env)
registry: ~/.config/port-keeper/registry.yaml
# server_url: http://127.0.0.1:3000   # client installs: the daemon is
                                     # authoritative; see "Client installs"

# Optional launch profiles, served via GET /launch/{group}/{env} for
# launcher scripts. Not part of allocation; edit freely — the daemon
# re-reads this file on each request.
groups:
  blue-secretary:
    dev:
      folder: /Users/me/src/blue-secretary
      sidecar_dir: /Users/me/src/blue-secretary/blue-agent
      pkeeper_dir: /Users/me/src/blue-secretary/port-keeper
      roles: [voice-server, blue-director, blue-agent, blue-web-client]

# Optional ephemeral envs (`env create`). Omit `templates` to keep the
# built-in blue-secretary template; a `templates` block replaces it.
ephemeral:
  max_envs: 8                    # concurrent ephemeral envs (create → 429)
  sweep_interval: 60             # daemon reap cadence, seconds
  templates:
    blue-secretary:
      prefix: dev                # env names: dev-<6 hex>
      roles: [voice-server, blue-director, blue-agent,
              blue-agent-secretary, blue-web-client]
      grants:                    # "CALLER TARGET": bare role = same env
        - voice-server blue-director
        - voice-server blue-secretary/shared/stt-server
        - blue-director blue-agent
        - blue-director blue-agent-secretary
        # canonical shared secrets (":*" = every named secret)
        - voice-server blue-secretary/shared/voice-server:*
        - blue-director blue-secretary/shared/blue-director:*
        - blue-agent blue-secretary/shared/blue-agent:*
        - blue-agent-secretary blue-secretary/shared/blue-agent:*
      default_ttl: 86400
      max_ttl: 604800
```

Override the config location with `--config PATH` or `PORT_KEEPER_CONFIG`.

## How allocation works

- Each distinct `(group, env)` claims an aligned chunk of `chunk_size` ports
  (`8000–8009`, `8010–8019`, …). `blue-agent/dev` and `blue-agent/beta` get
  separate chunks so they can run side by side.
- Each `role` takes the first port in its chunk that is unassigned **and**
  passes a live socket bind test (squatted ports are skipped with a
  warning).
- Chunk full or range exhausted → `507`. Fix by editing `registry.yaml`
  (see below) or enlarging `chunk_size` / `port_range`.
- **Pinned ports**: `port-keeper pin g e r PORT` (or a hand-written
  `registry.yaml` entry) fixes a role to an exact port — including
  outside `port_range`. Pinned out-of-range ports don't consume chunk
  slots and don't determine the group's chunk. `--force` takes a port
  from its current record.

## API

| Endpoint | Purpose |
|---|---|
| `POST /register` | `{group, env, role, want_token?}` → `{port, token?}`. Idempotent. |
| `GET /services/{group}/{env}/{role}` | Lookup one service (no token). |
| `GET /services` | List all (no tokens). |
| `POST /resolve` | `{group, env, role}` → `{port, token}` (`token: null` if none). |
| `GET /launch/{group}/{env}` | Launch profile from the `groups:` config (404 if absent). |
| `POST /envs` | `{group, ttl_seconds?}` → ephemeral env: keeper-chosen name, role ports, env-scoped `minter_key`. Unauthenticated; capped. |
| `GET /envs`, `GET /envs/{group}/{env}` | Live ephemeral envs (no keys). |
| `DELETE /envs/{group}/{env}` | Release — the env's own minter key (or master) as Bearer. |
| `GET /healthz` | Liveness. |
| `GET /docs` | Swagger UI for manual testing. |

```sh
curl -X POST localhost:3000/register \
  -H 'Content-Type: application/json' \
  -d '{"group":"blue-agent","env":"dev","role":"agent-server","want_token":true}'
```

Service integration guide (Python client module, endpoint semantics,
errors): `docs/port-keeper-api.md`.

## CLI

```sh
port-keeper register G/E/R [--token] [--field port|token]
port-keeper get G/E/R [--field port|token]
port-keeper launch G/E [key]                  # groups: launch profile
port-keeper pin G/E/R PORT [--force]          # exact port, no chunk
port-keeper list                              # tokens redacted
port-keeper release G/E/R
port-keeper serve [--config PATH] [--port N]  # optional HTTP daemon
port-keeper env list|create GROUP [--ttl S]|release G/E|reap
```

### Ephemeral envs

`env create GROUP` (daemon: `POST /envs`, client: `pkeeper env create`)
mints a throwaway env from the group's template: the keeper picks the
name (`<prefix>-<hex>`, so callers can't squat `dev`/`beta`), gives each
role a port in a fresh chunk, creates the launcher identity
`G/<env>/launcher` with mint scope `G/<env>/*` **only**, and seeds the
template grants. It returns the minter key once. `env release` (that key
or the master) drops the env's ports, identities, grants (as caller and
as target), minter entry and bookkeeping. Envs carry `expires_at`; the
daemon reaps expired ones every `sweep_interval`, and `create` reaps
before checking the `max_envs` cap. Create is unauthenticated, but the
daemon is loopback-only and browser origins are gated, so the cap and
TTL bound the damage. Records live in the registry's `envs:` section.

The built-in `blue-secretary` template also grants each role
`g/shared/<role>:*`. Secrets stored once on the `shared` mirror (API
keys, CLI tokens) are therefore readable by every env. The services
read their own role first, so a per-env value overrides the shared
one.

Identities are written `group/env/role` — the same shape `list` prints,
so you can copy-paste between them. Separate `group env role` args are
accepted everywhere too. Names may use `[A-Za-z0-9._-]` (letters,
digits, `.`, `_`, `-`) and must start with a letter or digit; `/` is
reserved as the key separator.

`--field` prints a single bare value (scripting-friendly). `launch`
prints eval-able `KEY=value` lines, or one bare value with a key.

## Bash usage

`scripts/pkeeper` is a PATH-safe shim for bash callers (execs
`port-keeper` on PATH, else `uv run --project <repo>`):

```sh
PORT=$(pkeeper register myapp dev api --field port)
TOKEN=$(pkeeper register myapp dev api --token --field token)
eval "$(pkeeper launch myapp dev)"               # launch profile vars
DIR=$(pkeeper launch myapp dev sidecar_dir)      # single key
```

## registry.yaml

```yaml
version: 1
services:
  - group: blue-agent
    env: dev
    role: agent-server
    port: 8010
    token: d8f3...
```

Hand-edit freely — the daemon and CLI re-check the file on every access
and reload on change. Delete entries to free ports, move entries to
retune chunks, or pin a specific port for a role. File is written
atomically with mode `0600`; mutations take an `fcntl.flock` on
`registry.yaml.lock` so concurrent CLI invocations can't double-allocate.
A corrupt file aborts startup and returns `500` at runtime (last good
state is kept in memory).

## Development

```sh
uv sync --dev
uv run pytest          # tests
uv run ruff check      # lint
```
