# blue absorbs bsec — one front door for the whole deployment

# `blue` absorbs `bsec` — one front door for the whole deployment

**Status: done** — fallthrough + `blue bsec` hatch landed; see
"Verification" below.

## Goal

Extend the `blue` shim (unified-launcher plan, dispatched
2026-12-20) so `bsec` — the provisioning/admin CLI — is reachable
through it too. Everything a user or agent needs to operate a
Blue Director deployment references ONE command: `blue`.

## Why it fits the shim philosophy

The unified-launcher decision was "thin shim, no logic mixing" —
and `bsec` slots in perfectly: it stays the engine
(`python -m bsec`), `blue` only routes to it. Same pattern as
bdocker (lifecycle) and the e2e scripts (testing): each scope keeps
its own code, `blue` is the front door.

## Current state

- `bsec` subcommands (`python -m bsec --help`):
  `config`, `env-services`, `env-mode`, `init`, `user`, `project`,
  `docker`, `gitserver`, `smsclient`, `telegram`, `android`.
- `blue`'s planned verbs: `up`, `status`, `doctor`, `logs`,
  `restart`, `down`, `shell`, `exec`, `sync`, `test`, `env`.
- **No top-level collisions**: every bsec noun is distinct from the
  blue verbs. The only near-overlap is `env` — blue's `env` means
  ephemeral envs (`bdocker env`); bsec's `env-services`/`env-mode`
  are config queries, which route fine as `blue env-services` /
  `blue env-mode` (or stay documented under `blue bsec`).
- Internal callers keep working untouched: provision scripts,
  `bdocker`/`blauncher` internals, container entrypoints and configs
  invoke `bsec`/`python -m bsec` directly — the shim is a front door
  for humans/agents, not a replacement inside automation.

## Design

### Routing rule

`blue` resolves its verb table first (up/status/down/sync/test/env/
logs/doctor/restart/shell/exec/...). **Any unrecognized top-level
token falls through to `python -m bsec` verbatim** — so
`blue user add devin-x`, `blue gitserver up`, `blue android`,
`blue project list` all work with zero per-command mapping code.
`blue bsec ...` remains as an explicit escape hatch for the rare
case a future blue verb would shadow a bsec noun.

### Boundary rules (documented in --help)

- `blue` verbs = lifecycle + tests + sync (the unified-launcher
  surface).
- Everything else = bsec provisioning/admin, passed through.
- bsec keeps its own `--help`; `blue --help` prints the boundary
  ("unrecognized commands are forwarded to bsec").

### Docs

- `docs/operations/deployment-modes.md` or a new "blue command"
  section — the full verb → engine map.
- `AGENTS.md`/home rules — agents learn `blue` as the single entry;
  `bsec`/`bdocker` documented as engines, not front doors.
- `bsec --help` epilogue can point at `blue` (optional, cheap).

## Sequencing

Depends on the unified-launcher plan (the `blue` shim must exist).
This is a small follow-up — one routing branch + docs — sized to be
a single dispatch, chained after the shim lands on main.

## Files

- `scripts/blue` (or `bluelib/`) — fallthrough routing branch.
- `scripts/bdev` — already an alias from the shim plan; unchanged.
- `docs/operations/deployment-modes.md`, `AGENTS.md` — boundary docs.
- Optionally `bsec/cli.py` help epilogue.

## Verification

- `blue user --help`, `blue gitserver --help` etc. reach bsec.
  Verified live — typer renders each group's help; `--help` forwards
  instead of printing the shim doc.
- `blue up/status/down` still route to bdocker; no verb regressions.
  Verified via `-n` dry-run; `blue init` stays a blue verb →
  `bdocker init`, `blue bsec init` reaches `bsec init`.
- `python -m bsec` direct calls unchanged (provision scripts,
  containers). The only `bsec/` diff is a `--help` epilog pointing at
  `blue`; delegation goes through `scripts/bsec` itself.
- `blue --help` documents the boundary.
- `-e` maps onto `$BLUEDIRECTOR_ENV` instead of joining argv — a
  positional tail (`bsec user runas <name> CMD…`) would swallow it.
  Other selection flags on a bsec noun error cleanly
  (`blue --mode release user list` → rc 2).
- `tests/test_blue.py` +6 tests (43 total, green); `py_compile` +
  `ruff check` clean; root suite green except 10 pre-existing
  environmental `test_install_docker` failures (git safe.directory —
  identical on the base tree).

