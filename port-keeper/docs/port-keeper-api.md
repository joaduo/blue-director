# Port Keeper — Integration Guide

How a service (or the agent writing one) gets its port and token from a
running Port Keeper. For installation and operations see `README.md`.

Port Keeper answers "which port is mine?" for a `(group, env, role)`
identity and always returns the same port. Two access paths:

- **Direct (default)**: read/write `registry.yaml` via the `port-keeper`
  CLI or `port_keeper.client` with `mode="direct"`/`"auto"` — no daemon
  needed. Mutations are `flock`-protected.
- **HTTP**: an optional daemon (`port-keeper serve`) at
  `http://127.0.0.1:3000` — no auth, localhost is the trust boundary.
  Browser pages are the exception: a request carrying an `Origin`
  header from a non-loopback host gets `403`, unless that host is in
  the comma-separated `PKEEPER_SERVER_ALLOW_ORIGIN` environment
  variable. Requests without `Origin` (CLI, clients, curl) are not
  checked.

- `group` — project name, e.g. `blue-agent`
- `env` — environment, e.g. `dev`, `beta`
- `role` — what this process does inside the project, e.g. `agent-server`,
  `webclient`

Use `[A-Za-z0-9][A-Za-z0-9._-]*` for all three (the bundled clients
validate this).

## When to call what

1. **A server**, *before binding its socket*: `POST /register` → `{port,
   token?}`. Pass `want_token: true` if other services will authenticate
   against you. One call covers both — the port must be known before the
   server starts, and the token arrives in the same response.
2. **Bind** to the returned port. Never pick a different port yourself —
   if the bind fails, fix whatever is squatting (or `release` the entry)
   instead of drifting away from the registry.
3. **A client of a service**, any time: `POST /resolve` → `{port, token}`
   (`token: null` if none was issued). `GET /services/{g}/{e}/{r}` is the
   same lookup without the token.

Registrations are idempotent and stable: restarting a service and
re-registering returns the existing record. `want_token` only *issues* a
token when none exists — it never rotates one — but the response always
carries `token` whenever the record has one.

## Python client (`port_keeper.client`)

The fastest path is `src/port_keeper/client.py` — a small stdlib-only
module with no package-internal imports. Either:

- **vendor it**: copy that single file into your project, or
- **import it**: `from port_keeper import client` if `port-keeper` is a
  dependency.

```python
from port_keeper.client import register, resolve

# Server side — before binding:
svc = register("blue-agent", "dev", "agent-server", want_token=True)
uvicorn.run(app, host="127.0.0.1", port=svc.port)
# svc.token is the shared secret to expect from callers.

# Client side — anywhere, any time:
svc = resolve("blue-agent", "dev", "agent-server")
url = f"http://127.0.0.1:{svc.port}/api"
headers = {"Authorization": f"Bearer {svc.token}"}  # if svc.token
```

Both functions take `keeper_port=` (defaults to `$PORT_KEEPER_PORT` or
`3000`) and `wait=` (seconds to retry while the daemon is unreachable;
`0` tries once). Both also take `mode=` — `"auto"` (default) uses direct
file access when the `port_keeper` package is importable and HTTP
otherwise, `"direct"` forces file access (with `config_path=` override),
`"http"` forces the daemon. Errors:

- `PortKeeperError` — daemon unreachable or non-200 response (e.g. `507`
  allocation exhausted)
- `ServiceNotFoundError` — `resolve` on an unregistered service
- `ValueError` — invalid `group`/`env`/`role` (checked client-side)

`launch(group, env)` returns the `groups:` launch profile (HTTP only,
`ServiceNotFoundError` when none) and `list_services()` the redacted
registry.

### As a CLI (agent-side `pkeeper`)

Run as a script, `client.py` is a stdlib-only HTTP `pkeeper` for users
that can't read the registry file (other unix users on the same box).
It mirrors the full CLI's output, so launchers like `bdirector` work
unchanged — symlink or copy it to `~/.local/bin/pkeeper`:

```sh
pkeeper get|resolve GROUP ENV ROLE [-f port|token]
pkeeper register GROUP ENV ROLE [--token] [-f port|token]
pkeeper launch GROUP ENV [KEY]    # eval-able KEY=value lines
pkeeper list
pkeeper env create GROUP [--ttl SECONDS]   # JSON incl. minter_key
pkeeper env get|release GROUP ENV          # release: $PKEEPER_MASTER_KEY = minter key
pkeeper env list
```

The daemon address comes from `$PKEEPER_SERVER_URL` →
`$PORT_KEEPER_PORT` → `127.0.0.1:3000`.

## Raw HTTP

No dependencies needed — any HTTP client works. With `curl`:

```sh
curl -s -X POST localhost:3000/register \
  -H 'Content-Type: application/json' \
  -d '{"group":"blue-agent","env":"dev","role":"agent-server","want_token":true}'

curl -s -X POST localhost:3000/resolve \
  -H 'Content-Type: application/json' \
  -d '{"group":"blue-agent","env":"dev","role":"agent-server"}'
```

Minimal stdlib Python (if you can't vendor `client.py`):

```python
import json, urllib.request

def register(group, env, role, want_token=False, keeper_port=3000):
    req = urllib.request.Request(
        f"http://127.0.0.1:{keeper_port}/register",
        data=json.dumps({
            "group": group, "env": env, "role": role,
            "want_token": want_token,
        }).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        return json.load(resp)  # {"group", "env", "role", "port", "token"}
```

For a bash launcher, `scripts/pkeeper` exposes the same operations via
the CLI: `register ... --field port|token` prints one bare value and
`launch GROUP ENV [key]` prints the `groups:` launch profile as
`KEY=value` lines (or a single bare value).

## Endpoint reference

| Endpoint | Purpose |
|---|---|
| `POST /register` | `{group, env, role, want_token?}` → `{group, env, role, port, token}`. Idempotent. `token` is only returned to a caller holding a key with read access to that role (see below). |
| `POST /resolve` | `{group, env, role}` → same shape; `token: null` if none or unauthorized. |
| `POST /identity` | `{group, env, role}` → `{identity_key}`. **Master key, or a minter scoped to `g/e/r`** — the launcher calls this at boot to mint each service's identity key. |
| `POST /credentials` | `{group, env, role, name?}` → `{value, name}`; `name` omitted → the target's access token, `name` set → that named secret. Requires a valid identity/master key and a matching grant. |
| `PUT /credentials/{group}/{env}/{role}/{name}` | `{value, mode?}` → `{verb: "created"|"updated"}`. Creates or updates one named secret under the **write-grant** ACL (below); `mode: "create"|"update"` pins the verb (409 on an existing create, 404 on a missing update). The value never returns in the response. |
| `DELETE /credentials/{group}/{env}/{role}/{name}` | → `{verb: "deleted"}`. Needs a `delete` grant on `target:name` or `target:*` (404 when the secret doesn't exist, 403 without the grant). |
| `GET /credentials/{group}/{env}/{role}/secrets` | → `{secrets: [name, …]}`. Names only — for status UIs. Master, the role itself, and grant holders may inspect. |
| `GET /services/{group}/{env}/{role}` | Lookup → `{group, env, role, port}` (never the token). |
| `GET /services` | List all records (no tokens). |
| `GET /launch/{group}/{env}` | Launch profile from the `groups:` block in `port_keeper.yaml` (404 if absent). Free-form dict for launcher scripts; re-read per request. |
| `POST /envs` | `{group, ttl_seconds?}` → `{group, env, ports{role: port}, minter, minter_key, created_at, expires_at}`. Ephemeral env from the group's `ephemeral.templates` entry (404 without one, 429 at the `max_envs` cap, 507 when no chunk is free). TTL clamped to the template's `max_ttl`. |
| `GET /envs` · `GET /envs/{group}/{env}` | Live ephemeral envs, same shape without `minter_key` (404 once released/reaped). |
| `DELETE /envs/{group}/{env}` | Release: Bearer must be the env's minter key or the master (401/403 otherwise). |
| `GET /healthz` | `{"status": "ok"}`. |
| `GET /docs` | Swagger UI; `GET /openapi.json` for codegen. |

## The credential model (registry v3)

Three key kinds, in increasing power:

- **Access token** (`services[].token`) — the Bearer credential a
  *target* service expects from callers. `register` mints it with
  `want_token`; `/credentials` returns it to authorized readers.
- **Identity key** (`credentials["g/e/r"].identity_key`) — a role's
  own credential for talking *to Port Keeper* (self-reads and granted
  reads). The launcher injects it as `PKEEPER_IDENTITY_KEY`.
- **Master key** (`master.key`) — mints identity keys and reads
  everything. Launcher-only; never enters a service process. Kept in
  `port_keeper.yaml` (`master_key:`) or `$PKEEPER_MASTER_KEY`.
- **Scoped minter** (`minters:`) — an identity key additionally
  allowed to *mint*, but only for `g/e/r` targets matching its scope
  patterns (`*` per component). Lets a per-env launcher mint its own
  stack's identities without holding the global master key; the key
  rides in the same `master_key:`/`$PKEEPER_MASTER_KEY` slot.

Reads are filtered per caller: the master reads anything; a role reads
its own entry implicitly; cross-role reads need a `grants:` entry:

```yaml
version: 3
services: [...]
credentials:
  blue-secretary/dev/blue-director:
    identity_key: "…"
    secrets:
      GITHUB_TOKEN: "…"
grants:
  blue-secretary/dev/voice-server:
    - blue-secretary/dev/blue-director          # access token
    - blue-secretary/shared/stt-server           # access token
    - blue-secretary/dev/blue-director:SOME_SECRET  # named secret
    - blue-secretary/shared/voice-server:*       # every named secret (no token)
  blue-secretary/dev/blue-director:
    # Write grant — the mapping form lists the allowed verbs; a bare
    # string is shorthand for {action: [read]}.
    - action: [create, update, delete]
      resource: "blue-secretary/dev/*:*"   # any secret of any env role
minters:
  blue-secretary/dev/launcher:
    - "blue-secretary/dev/*"      # may mint any role in that env
    - "blue-secretary/shared/stt-server"  # plus this exact role
master:
  key: "…"
```

`POST /credentials` accepts `Authorization: Bearer <identity-or-master-key>`
(plus a `?key=` fallback for environments that can't set headers).
`register`/`resolve` still hand out ports unauthenticated, but the
`token` field is redacted unless the presented key may read that role.

### Verb-scoped grants (v3)

Each `grants:` entry is either a bare resource string — normalized to
`{action: [read]}` for backwards compatibility — or a mapping:

```yaml
- action: [read, create, update, delete]   # any subset
  resource: "g/e/r[:NAME|*]"
```

The four verbs are independent scopes: `read` covers `POST
/credentials`, `create`/`update`/`delete` the write verbs of
`PUT`/`DELETE /credentials/…`. `create` fails when the secret exists
(409), `update` when it doesn't (404). A `target` resource reaches the
role's access token; `target:NAME` one named secret; `target:*` every
named secret; `*` also works in each `g`/`e`/`r` component. Write grants
never imply read — and unlike reads there is **no implicit self-write**:
a role cannot clobber even its own vault entry without an explicit
grant. The master key writes anything.

`port-keeper grant CALLER TARGET` still writes a read grant; repeat
`-a/--action` for write verbs
(`port-keeper grant g/e/director 'g/e/*:*' -a create -a update -a delete`),
and `port-keeper secret del g e r NAME` removes a secret owner-side.

Every secret mutation appends one JSONL record to
`<registry-stem>.audit.jsonl` (actor, verb, `g/e/r:name`, timestamp —
never the value); owner CLI writes are recorded as `actor: owner`.

| Status | Meaning |
|---|---|
| `401` | No/unknown Bearer key on `/credentials`, `/identity`, or a token-bearing `register`/`resolve` |
| `403` | Valid key, no grant covering the target (or `/identity` outside the caller's master/minter scope) |
| `404` | No credential entry, or the named secret doesn't exist |

Response example:

```json
{
  "group": "blue-agent",
  "env": "dev",
  "role": "agent-server",
  "port": 8010,
  "token": "d8f3..."
}
```

## Errors

| Status | Meaning | Fix |
|---|---|---|
| `404` | `resolve`/lookup on an unregistered service; `mode: "update"`/delete on a missing secret | `register` first, or check the identity triple |
| `409` | `mode: "create"` on an existing secret | Drop `mode`, or delete + recreate |
| `429` | Ephemeral env cap reached | `env release` one, or raise `ephemeral.max_envs` |
| `422` | Missing/empty or invalid `group`, `env`, or `role` | Send all three, matching `[A-Za-z0-9][A-Za-z0-9._-]*` |
| `500` | Registry file is corrupt | Fix `registry.yaml`; last good state is served meanwhile |
| `507` | Chunk full or port range exhausted | Edit `registry.yaml`, or raise `chunk_size`/`port_range` |

## Allocation model (why the port is stable)

The allocatable range (default `8000–9000`) is split into chunks of
`chunk_size` ports (default 10). Each `(group, env)` owns one chunk; each
`role` inside it takes the first unassigned port that passes a live bind
test. Since `env` is part of the chunk key, `dev` and `beta` of the same
group get different chunks and can run side by side. All assignments are
persisted in `registry.yaml` — survive daemon restarts, editable by hand.
