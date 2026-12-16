# Port Keeper — Command Guide for Agents

This guide is written for AI agents and scripts. It explains how to find
the port (and token, when one exists) of any local service using the
`pkeeper` command, which is already on `PATH`.

Use this instead of reading `registry.yaml` by hand, guessing ports, or
requiring the HTTP daemon — `pkeeper` works directly on the registry
file (`flock`-protected), so **no server needs to be running**.

> **Client installs**: when `~/.config/port-keeper/port_keeper.yaml`
> sets `server_url:`, this machine is *not* the registry owner — the
> daemon on that URL is authoritative. `pkeeper` then talks HTTP only
> (the shim execs `client.py`), and the full `port-keeper` CLI routes
> `get`/`register`/`launch`/`list`/`identity`/`credential`/`env`
> through the daemon too, refusing the file-owner commands
> (`pin`, `release`, `grant`, `minter`, `secret`, `master-key`,
> `env reap`) rather than writing a parallel local `registry.yaml`.

## The identity model

Every service is identified by three strings:

```
group  — the project,        e.g. blue-secretary
env    — the environment,    e.g. dev, beta
role   — what the process is, e.g. voice-server, blue-web-client
```

To talk to a service you ask Port Keeper: "what is the port for
`group/env/role`?" The answer is stable — the same triple always maps
to the same port.

Everywhere a command takes an identity you can pass it as **one
`group/env/role` argument** — exactly how `pkeeper list` prints it, so
copy-paste works — or as three separate arguments. Names may use
`[A-Za-z0-9._-]` and must start with a letter or digit; `/` is reserved
as the separator.

## TL;DR — consumer commands

```sh
# Bare port only (best for scripts — single line on stdout):
pkeeper get GROUP/ENV/ROLE -f port

# Full record as JSON (port + token, token may be null):
pkeeper get GROUP/ENV/ROLE

# Bare token only (exit 1 if the service has no token):
pkeeper get GROUP/ENV/ROLE -f token

# Discover what exists (tokens redacted):
pkeeper list

# Free a port — paste the first column of `list` output:
pkeeper release GROUP/ENV/ROLE
```

All output for `get -f` is a single bare value on stdout — safe for
command substitution: `PORT=$(pkeeper get G E R -f port)`.

## Example: reaching Blue Secretary

Blue Secretary is registered under group `blue-secretary`, envs `dev`
and `beta`, with roles `voice-server`, `blue-director`,
`blue-web-client`, `blue-agent`.

```sh
$ pkeeper get blue-secretary dev voice-server -f port
8020

$ pkeeper get blue-secretary dev blue-director
{
  "group": "blue-secretary",
  "env": "dev",
  "role": "blue-director",
  "port": 8021,
  "token": null
}
```

So an agent that needs Blue Voice's server URL runs:

```sh
PORT=$(pkeeper get blue-secretary dev voice-server -f port)
curl "http://127.0.0.1:${PORT}/some-endpoint"
```

Change `dev` to `beta` for the beta instance — same roles, different
ports (e.g. `voice-server` is 8030 in `beta`).

## The credential vault (daemon + registry owner only)

Service `token`s are access tokens: a server expects callers to send
them as `Authorization: Bearer <token>`. Callers fetch them — and
named secrets — through the daemon's `/credentials`, authenticated
with their own identity key (`$PKEEPER_IDENTITY_KEY`, injected by the
launcher). The stdlib client exposes the read calls:

```sh
pkeeper identity GROUP ENV ROLE            # master key → identity key
pkeeper credential GROUP ENV ROLE [NAME]   # access token, or secret NAME
```

All honor `Authorization: Bearer` from `--key`, `$PKEEPER_MASTER_KEY`,
`master_key:` in `port_keeper.yaml`, then `$PKEEPER_IDENTITY_KEY`.

Registry-owner provisioning (`port-keeper`, direct file access —
the daemon owner, never service users):

```sh
port-keeper master-key                 # create/print the launcher's key
port-keeper identity g/e/r             # mint/print a role's identity key
port-keeper secret set g/e/r NAME [v]  # store a named secret (stdin if v omitted, -i prompts without echo)
port-keeper secret get g/e/r NAME      # read it back
port-keeper secret del g/e/r NAME      # remove it
port-keeper grant CALLER TARGET        # CALLER may read TARGET (g/e/r, g/e/r:NAME, or g/e/r:* = all named secrets)
port-keeper grant CALLER TARGET -a create -a update -a delete
                                       # write verbs — CALLER may PUT/DELETE secrets on TARGET
port-keeper grants                     # list every grant ([verbs] suffix when non-read)
port-keeper minter CALLER SCOPE...     # CALLER may mint within SCOPE (g/e/r, '*' per part)
port-keeper minters                    # list every mint grant
port-keeper credential g/e/r [NAME]    # master read-through for debugging
```

Grants are cross-role only — a role always reads its own token and
secrets. Example stack wiring:

```sh
port-keeper grant g/dev/voice-server g/dev/blue-director
port-keeper grant g/dev/voice-server g/shared/stt-server
port-keeper grant g/dev/blue-director g/dev/blue-agent
port-keeper grant g/dev/blue-agent 'g/shared/blue-agent:*'   # shared API keys
# the director brokers human secret writes — env roles only:
port-keeper grant g/dev/blue-director 'g/dev/*:*' -a create -a update -a delete
```

Service-side writes go through the daemon's
`PUT|DELETE /credentials/{g}/{e}/{r}/{name}` with the caller's own
identity key — verb-scoped grants apply (a bare grant is read-only;
there is no implicit self-write). Every write lands in
`<registry-stem>.audit.jsonl`. See `docs/port-keeper-api.md` for the
full verb semantics.

Scoped minters delegate minting to a per-env launcher: the launcher
presents the minter's identity key where a master key would go
(`master_key:` in its own `port_keeper.yaml`) and may mint only
inside its scope:

```sh
port-keeper identity g/dev/launcher                    # mint the minter itself
port-keeper minter g/dev/launcher "g/dev/*"            # any role in g/dev
```

### Tokens

`token` is `null` for services that never requested one — currently all
`blue-secretary` entries. In that case send no `Authorization` header.
When a token exists, `get` returns it and `-f token` prints it bare:

```sh
$ pkeeper get smoke dev api -f token
487yyzATqHSJeuC8Ej2Jw7sKH-p5tz_yWGCnC0elijo
```

`pkeeper list` shows `token -` for services without a token.

## Errors and exit codes

Always check the exit status — do not parse stderr text.

| Exit | Stdout | Stderr | Meaning |
|---|---|---|---|
| 0 | value/JSON | — | success |
| 1 | — | `G/E/R: not found` | the identity triple is not registered |
| 1 | — | `no token issued` | `-f token` on a service with no token |
| 2 | — | usage error | bad arguments (Typer) |

```sh
$ pkeeper get blue-secretary dev nope
blue-secretary/dev/nope: not found     # stderr, exit 1
```

Treat "not found" as: the service is not registered (yet) — either it
was never set up, or you have the wrong `group`/`env`/`role`. Check
`pkeeper list` before assuming a typo.

## For agents that launch services

If your task is to *start* a service (not just call one), the flow is:

```sh
# 1. Get the launch profile (folders, role lists) — eval-able KEY=value:
pkeeper launch GROUP/ENV                 # all keys
pkeeper launch GROUP/ENV folder          # one bare value

# 2. Claim a port BEFORE binding (idempotent — re-registering returns
#    the existing record):
pkeeper register GROUP/ENV/ROLE -f port
#    add --token if the service authenticates callers
```

```sh
$ pkeeper launch blue-secretary dev
FOLDER=/Users/myuser/src/blue-secretary
SIDECAR_DIR=/Users/myuser/src/blue-secretary/blue-agent
PKEEPER_DIR=/Users/myuser/src/blue-secretary/port-keeper
ROLES='voice-server blue-director blue-agent blue-web-client'
```

`launch` exits 1 with `no launch profile for G/E` if the group has no
`groups:` block in `port_keeper.yaml`.

## Notes

- `pkeeper` resolves to `~/.local/bin/pkeeper`, a shim that execs
  `port-keeper` if installed, else `uv run` inside the port-keeper repo.
  Either way the interface above is identical.
- The CLI reads the default config `~/.config/port-keeper/port_keeper.yaml`;
  `--config PATH` overrides it (rarely needed).
- An optional HTTP daemon exists (`port-keeper serve`,
  `http://127.0.0.1:3000`) for programmatic clients — see
  `port-keeper-api.md` — but agents should prefer the CLI.
- `pkeeper list` redacts tokens; `get` reveals them. Tokens are shared
  secrets: use them for the service's `Authorization: Bearer` header,
  and do not echo them into logs or commits.
