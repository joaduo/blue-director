# Port Keeper — ports, identity, credentials

`port-keeper/` is the machine's local port & token registry — a FastAPI
daemon (`127.0.0.1:3000`, `port_keeper.yaml` `server_url:`) plus Typer
CLI and a stdlib-only `scripts/pkeeper` shim for launchers. It is shared
infrastructure: one registry serves every env and every launcher.
Canonical integration guide: `port-keeper/docs/port-keeper-api.md`;
command guide: `port-keeper/docs/port-keeper-commands-guide.md`.

## What Blue Director uses it for

- Port ownership: every service port is a `blue-director/<env>/<role>`
  record (`dev`: voice 8765, director 8766, worker sidecar 8767, secagent
  8771, vite 5177; `beta` and `test` get their own chunks; shared roles
  live under `blue-director/shared/`). Launchers resolve ports via
  `pkeeper get` — there is no fallback table; a keeper outage aborts the
  launch.
- Launch profiles: a role record can carry `home_dir`, checkout dirs and
  command args the launchers consume.
- Ephemeral envs: `POST/GET/DELETE /envs` (`pkeeper env create|get|list|
  release`, `port-keeper env *`) mints a throwaway env (name, port chunk,
  env-scoped minter, grants, `expires_at` TTL + `max_envs` cap) — the
  basis of `bdocker env` / `blue env` (and the deprecated `bdev` alias;
  see `docs/operations/ephemeral-dev-envs.md`).

## Identity and credential vault (registry v3)

- The registry is the credential vault: `credentials`/`grants`/`minters`/
  `clients`/`master` sections in `~/.config/port-keeper/registry.yaml`
  (flock-protected; daemon-authoritative when `server_url:` is set).
- `scripts/blauncher` mints each service's identity key via
  the launcher's mint key (master or a scoped minter — `minters:` maps a
  caller to `g/e/r` scope patterns) and seeds the grants
  (`voice-server`→`blue-director`+`stt-server`, `blue-director`→
  `blue-agent*` sidecars, each role→`blue-director/shared/<role>:*`);
  `PKEEPER_IDENTITY`/`PKEEPER_IDENTITY_KEY` go per window — the mint key
  itself never enters a service process.
- Services read peer access tokens and named secrets (`GROQ_API_KEY`,
  `GITHUB_TOKEN`, `DEVIN_API_KEY`, `ANTHROPIC_API_KEY`,
  `CLAUDE_CODE_OAUTH_TOKEN`) from `POST /credentials` — `export_secrets`
  in `bluedirector/keeper.py` + `blue-agent/blue_agent/netaccess.py` (kept aligned
  by `tests/test_keeper_secrets.py`): `local.env` wins, then the
  service's own role, then `blue-director/shared/<role>`; a `g/e/r:*`
  wildcard grant serves every named secret of the target, never its
  access token.
- Incoming requests pass `bluedirector/net_access.py` `AuthGate` (ASGI,
  HTTP+WS) with exactly two credential kinds: services send
  `Authorization: Bearer <target's access token>`; human clients send
  `user:H1` (Basic or `?user=&password=` on the WS) where
  `H1 = sha256("blue-director:1:" + user + ":" + password)` — servers
  forward H1 to `POST /clients/verify` (registry `clients:` stores
  `scrypt(H1)`; keys may be env-namespaced). `/health*`/`/docs`/
  `/openapi.json`/`/version` stay public; `GET /auth/check` is the
  protected probe. Without a keeper identity or explicit
  `BLUEDIRECTOR_NO_AUTH=1`/`--no-auth` the server refuses to boot;
  `blue-agent` runs its own Bearer-only gate (`BLUE_AGENT_NO_AUTH=1`).
- Local tools read each server's dropped token (`<home>/.service-token`,
  `<home>/.voice-token`, 0640 group-readable) or
  `$SECRETARY_TOKEN`/`$VOICE_TOKEN`; the web SPA keeps `user`+H1 in
  localStorage through the vite proxy; blue-smart stores per-env
  username + H1 (`ClientAuth.h1`).
- Provisioning CLIs: `port-keeper master-key|identity|credential|secret|
  grant|minter|client hash|set|del` (registry-owner); `pkeeper
  identity|credential` are the Bearer-authenticated reads over the
  daemon.
- Secret **writes** (registry v3): grant entries are either the legacy
  bare `g/e/r[:NAME|*]` string — read-only — or a mapping
  `{action: [read|create|update|delete], resource}`; `PUT`/`DELETE
  /credentials/{g}/{e}/{r}/{name}` apply create/update/delete under that
  ACL (create fails on an existing secret, update on a missing one;
  there is no implicit self-write, the master bypasses), and
  `GET .../secrets` returns names for status UIs. Every mutation lands
  in `<registry-stem>.audit.jsonl`. `port-keeper grant -a VERB` and
  `secret del` are the owner-side equivalents.
- The human write path: Blue Client's Credentials settings section →
  the director's `/secrets` routes (`bluedirector/routes/secrets.py`)
  → the keeper write endpoints with the director's identity. Humans
  authenticate via the normal client path (the AuthGate stamps
  `scope["auth"] = {"kind": "client", "user"}`); which secrets are
  writable is the `agent.secrets` config allowlist (`{name, target?}`,
  bare role = this env); the keeper sees only the director — its write
  grant on `<group>/<env>/*:*` is seeded by `env create` and
  `seed_grants`. The human is audited to `<home>/secrets-audit.jsonl`;
  values never leave the vault in a response or a log.
