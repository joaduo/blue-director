# Port Keeper

Local port & token registry. FastAPI + Typer + uv, YAML persistence.
Design decisions and rationale live in `plans/port-keeper.md`.

## Commands

- `uv sync --dev` — install deps
- `uv run pytest` — run tests
- `uv run ruff check src tests` — lint
- `uv run port-keeper register g/e/r` — primary interface; works on
  `registry.yaml` directly (flock), no daemon needed. Separate
  `g e r` args are also accepted. **Client mode**: when
  `port_keeper.yaml` sets `server_url:`, the daemon is authoritative —
  `get`/`register`/`launch`/`list`/`identity`/`credential`/`env`
  (list/create/release) go over HTTP and the file-owner commands
  (`pin`, `release`, `grant`, `minter`, `secret`, `master-key`,
  `client set|del|list`, `env reap`) refuse with a clear error instead
  of touching a non-authoritative local `registry.yaml`.
- `uv run port-keeper serve` — optional HTTP daemon (127.0.0.1:3000)
- `uv run port-keeper serve --config PATH` — custom config file
- `scripts/pkeeper` — PATH-safe shim for bash launchers: execs the
  stdlib `client.py` (HTTP-only) when `server_url:` is configured,
  else `port-keeper` on PATH, else `uv run --project <repo>`
- `scripts/run_port_keeper_server.sh` — optional HTTP server inside a
  `screen` session; `-x` attach, `-s` status, `-k` stop+sweep,
  `-p`/`-d`/`--config` overrides
- `scripts/screen_stack.sh` — shared screen-session lifecycle library
  (`screen_stack_*` functions: session/port probes, `new_window`, and
  the TERM→grace→KILL `kill` teardown + `selftest`). Canonical here;
  consumers source it via the `~/.local/lib/screen_stack.sh` symlink
- `uv run port-keeper master-key|identity|credential|secret|grant|grants|minter|minters`
  — credential-vault provisioning (registry v3): role identity keys,
  named secrets (`secret set|get|del`), grants, scoped mint grants
  (`minter`), the launcher master key. `grant -a VERB` adds write
  verbs (create/update/delete) to a grant. Registry-owner only.
- `pkeeper identity|credential` — the same reads over the daemon's
  `/identity` + `/credentials` (Bearer-authenticated); secret writes
  go through `PUT|DELETE /credentials/{g}/{e}/{r}/{name}` under the
  write-grant ACL (see docs/port-keeper-api.md)

## Layout

- `src/port_keeper/settings.py` — loads `port_keeper.yaml` config
- `src/port_keeper/models.py` — pydantic request/response/record schemas
- `src/port_keeper/storage.py` — atomic YAML writes + mtime hot-reload
- `src/port_keeper/registry.py` — chunked port allocation + bind test
- `src/port_keeper/app.py` — FastAPI app factory (`create_app(settings)`)
- `src/port_keeper/cli.py` — Typer commands
- `src/port_keeper/client.py` — stdlib-only client; vendorable single
  file. HTTP-only; honors `server_url:` in port_keeper.yaml
- `docs/port-keeper-api.md` — service integration guide (Python-focused)

## Conventions

- All artifacts in English (see `.devin/rules/language.md`).
- Tests use real ports in the 38000/39000 ranges — keep test port ranges
  outside the default allocatable range 8000–9000.
- `registry.yaml` is user-editable by design; never break its schema
  without a `version` bump.
