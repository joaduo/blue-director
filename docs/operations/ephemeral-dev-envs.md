# Ephemeral dev envs for workers (`blue env` / `bdocker env`)

> **Purpose/ownership** — canonical operator doc for the throwaway
> per-worktree stacks (`bdocker env`, reachable as `blue env`; the old
> `bdev` script is a deprecated alias): keeper env allocation,
> shared-secret provisioning, teardown/expiry, guardrails. Audience:
> workers and anyone changing env provisioning. Does not own: the fixed
> dev stack (`docs/operations/dev-as-secretary.md`).

The `dev` and `beta` stacks are singletons: fixed Port Keeper ports, one
secretary home, one checkout. Workers (agent users such as `worker`,
often several git worktrees each) use an ephemeral env instead.
Each worktree gets its own throwaway stack. There is no sudo, no
pre-provisioned key, and nothing is written to `~/.config/port-keeper/`.

```sh
blue env up [--ttl 24h] [--home DIR] [-br] [--echo]   # = bdocker env up
blue env status    # stack status for this worktree's env
blue env list      # keeper envs (this worktree's is marked)
blue env down      # stop the stack, release the env, drop its configs
```

`scripts/install` links both `blue` and the deprecated `bdev` alias into
`~/.local/bin`. The linked command runs the checkout it points to; to
run another worktree, call that worktree's own `scripts/blue env`
(`bdev --repo DIR` forwards the same way).

The old `bdev` ran the same allocation but booted the stack host-single
through `blauncher` directly; `bdocker env` boots it through the Docker-
first lifecycle (state in `<repo>/.bdocker-env/state.json`, home default
`<repo>/.bdocker-home` — versus bdev's `.dev-env/` and `.dev-home`).

## What `up` does

1. **`env create blue-director`** on the shared Port Keeper daemon
   (`POST /envs`). The keeper:
   - names the env `dev-<6 hex>`, so callers can't take `dev`, `beta`
     or another worker's env;
   - gives a port in a fresh chunk to each of `voice-server`,
     `blue-director`, `blue-agent`, `blue-agent-secretary` and
     `blue-web-client`;
   - creates the launcher identity `blue-director/<env>/launcher`, with
     mint scope `blue-director/<env>/*` only;
   - seeds the stack's grants (the same pairs as the launcher's
     `seed_grants`) plus `<env>/voice-server → shared/stt-server`,
     `<env>/blue-director → shared/stt-server` (the director owns the
     uploaded-take intake and calls the STT service itself) and
     the [shared secrets](#shared-secrets) grants;
   - records `expires_at` (`--ttl`, default 24h, clamped by the keeper to
     the template's `max_ttl`).
2. **Keeps the minter key for this launch only.** It reaches
   the launcher as `PKEEPER_MASTER_KEY`. It mints the
   service identities and then unsets the variable, so the key never
   enters a service process or an agent session. The key and env name
   are kept in `<repo>/.bdocker-env/state.json` (mode 0600, gitignored)
   so that `down` can release the env.
3. **Uses the stdlib client for every keeper call.** A `pkeeper` shim in
   `.bdocker-env/bin` runs `port_keeper/client.py` over HTTP. It shadows a
   full `port-keeper` CLI on `PATH`, which would otherwise act on this
   user's own `registry.yaml`.
4. **Seeds a per-worktree home.** The default is `<repo>/.bdocker-home`
   (gitignored). It is kept
   across `up`/`down`, so memory persists. It also seeds per-env
   configs (in
   `~/.config/blue-director/<env>.{config,agent_config}.yaml`). These
   names are unique per env, so they never collide across worktrees.
   API keys come from the keeper's [shared secrets](#shared-secrets)
   (values already set in `~/.config/blue-director/local.env` win).
5. **Boots the env through `bdocker`'s lifecycle** with the env's ports,
   `--stt-reuse-only` and `--no-seed-grants` (grant seeding already
   happened keeper-side). It publishes nothing on the tailnet and opens
   no browser unless you pass `-br`/`--browser`.

### Shared STT: reuse only

An ephemeral env never starts the shared `blue-stt` service, because of
its RAM cost. If `blue-director/shared/stt-server` answers, the
director's take intake (and the voice satellite, when present) uses it.
If it is registered but down, the launch warns and continues
transcription-degraded: uploads and mic takes fail until the service is
started from the dev or beta stack. If it was never registered, the
stack runs without the voice server — uploads still reach the
director's `/transcribe`.

## Shared secrets

API keys and CLI tokens are stored once, on the `shared` mirror of the
role that consumes them, and every env — fixed and ephemeral — is
granted read access to that copy:

| Canonical role                      | Secrets                                                          | Read by                                  |
|-------------------------------------|------------------------------------------------------------------|------------------------------------------|
| `blue-director/shared/blue-agent`     | `DEVIN_API_KEY`, `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` | `<env>/blue-agent`, `<env>/blue-agent-secretary` |
| `blue-director/shared/blue-director`  | `GITHUB_TOKEN`, `GROQ_API_KEY`                                 | `<env>/blue-director`                    |
| `blue-director/shared/voice-server`   | `GROQ_API_KEY`                                                 | `<env>/voice-server`                     |

Lookup, per secret name, at service boot (`export_secrets` in
`bluedirector/keeper.py` and `blue-agent/blue_agent/netaccess.py`):

1. a value already in the process env (`local.env`) wins;
2. then the service's **own role** — set `NAME` on `<env>/<role>` to
   override the shared value for one env;
3. then `blue-director/shared/<role>` (the sidecars use
   `shared/blue-agent` for both instances). The keeper serves it only
   if the caller holds the grant, so services need no config.

The grants use a wildcard target, `g/shared/<role>:*`. It covers every
named secret of that role, so new names need no new grants. It does
not cover the role's access token. `env create` seeds them from the
built-in template. the launcher's `seed_grants` seeds the same
grants for the fixed stacks on each launch, unless `--no-seed-grants`
is passed. If your `port_keeper.yaml` defines its own
`ephemeral.templates`, which replace the built-ins, add the `:*` grants
there yourself.

`env release` and the TTL reaper drop the env's grants together with
its other state. The canonical copies are left untouched.

### One-time provisioning (registry owner)

Store each secret once. The value is read from stdin, so it stays out
of `ps`. To copy an existing per-env value instead, pipe `secret get`
into `secret set`:

```sh
pk=port-keeper   # or: uv run --project port-keeper port-keeper
G=blue-director
for n in DEVIN_API_KEY ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN; do
  $pk secret get $G/dev/blue-agent $n | $pk secret set $G/shared/blue-agent $n
done
$pk secret get $G/dev/blue-director GITHUB_TOKEN \
  | $pk secret set $G/shared/blue-director GITHUB_TOKEN
# or a fresh value: $pk secret set $G/shared/blue-director GROQ_API_KEY  (paste, then Ctrl-D)
#   (the voice satellite reads its own mirror for local-mic fallback:
#    $pk secret set $G/shared/voice-server GROQ_API_KEY)

# Fixed envs: the launcher seeds these on launch. To seed them by hand:
for e in dev beta; do
  $pk grant $G/$e/blue-agent            "$G/shared/blue-agent:*"
  $pk grant $G/$e/blue-agent-secretary  "$G/shared/blue-agent:*"
  $pk grant $G/$e/blue-director         "$G/shared/blue-director:*"
  $pk grant $G/$e/voice-server          "$G/shared/voice-server:*"
done
```

Once the shared copy works, delete the per-env copies so they don't
shadow it. To do that, remove them from `credentials:` in
`registry.yaml`, which you can edit by hand.

## Teardown and expiry

`blue env down` stops the env (`-k env` semantics) and releases the
env (`DELETE /envs/...` with the minter key). It then removes the
per-env configs and `.bdocker-env/`. Once the env is released or reaped,
its minter and service keys stop authenticating.

A stack left running past its TTL is reaped by the keeper. The daemon
sweeps every `ephemeral.sweep_interval` (default 60s): it frees the
ports and deletes the env's identities, grants and minter. A later
`blue env up` notices the env is gone and creates a new one.

## Guardrails

- A leaked minter key controls only its own disposable env. Its scope
  is exactly `blue-director/<env>/*`, so it can't mint `shared/*`,
  `dev`, `beta` or other workers' identities.
- `env create` is unauthenticated, but the daemon is loopback-only and
  browser origins are gated. Two limits bound abuse: a concurrent-env
  cap (`ephemeral.max_envs`, default 8, otherwise HTTP 429) and the TTL
  sweeper.
- The env's roles, prefix and grants come from the keeper owner's
  `ephemeral.templates`, or the built-in `blue-director` template.
  The caller picks only the group and the TTL, so a worker can't grant
  itself access to anything else.

## Known gaps

- There is no TTL renewal. A stack that must outlive its TTL needs
  `blue env down && blue env up --ttl …`, which gives it a new env and
  new ports.
- The shared keeper daemon must be restarted on the new code before
  `/envs` exists and before `:*` grants are honoured.

Keeper-side reference: `port-keeper/README.md` (Ephemeral envs) and
`port-keeper/docs/port-keeper-api.md`.
