<!-- project: blue-director -->

# Release: update installer subcommand + Tailscale origin injection

**Status: done** — `blue update installer` + tailnet Origin merge in;
unit tests + `release-e2e.sh --dev fast` green (a live tailnet check
still needs a logged-in machine).

# Release: `blue update installer` + Tailscale origin injection

Two small changes to the docker-release lane, both in `blue-director`.

## 1. `blue update installer` — refresh the on-PATH `blue` script

Today `update` only refreshes the image (`docker/release/blue`, `cmd_update`). The installed manager script itself can only be refreshed by re-running install. Add a subcommand that re-downloads the latest `blue` from `BLUE_URL` and overwrites the installed copy.

- `docker/release/blue`: parse `update installer` (CMDARGS on the `update` verb — currently ignored). New `cmd_update_installer` that force-downloads `$BLUE_URL` to a temp file, verifies the `blue.release.spec` marker (same check `self_install` uses), backs up a differing existing target to `.bak`, installs + chmods — i.e. `self_install`'s download lane extracted so it always fetches (the installed `blue` re-run sees `src == target` and would no-op otherwise).
- Update the header help block (`update` line) and the `docs/operations/release-image.md` command reference.
- Tests: extend the lane-env / script tests covering arg parsing and the download-overwrite path (marker check, .bak backup).

## 2. Tailscale origin injection — director/voice accept the tailnet host

Problem: after `blue setup` → tailscale (`tailscale up` + `blue-launch -s tail`), the stack is published on `https://<machine>.<tailnet>.ts.net`, but browsers get 403 `origin not allowed` — `BLUE_DIRECTOR_ALLOW_ORIGIN` / `VOICE_SERVER_ALLOW_ORIGIN` are never set to the tailnet name, and `blue restart` can't help because nothing derives it.

Root cause: in the release container `bdockerlib.tailscale.allow_env()` returns `{}` on Linux, and the launcher only injects `BLUE_DIRECTOR_ALLOW_ORIGIN`/`VOICE_SERVER_ALLOW_ORIGIN` verbatim from its own environ (`scripts/blauncher/blauncherlib/builders.py` `build_cmd_agent`/`build_cmd_voice`). The client window already solves this — `web_allow_hosts()` merges `ts_client_host()` live from tailscaled.

Fix — mirror the client's approach for the gated services:

- `scripts/blauncher/blauncherlib/builders.py`: when building the agent (director) and voice windows, merge `ts_client_host()` into `BLUE_DIRECTOR_ALLOW_ORIGIN` / `VOICE_SERVER_ALLOW_ORIGIN` (comma-join with any operator-set value, dedupe — same pattern as `web_allow_hosts`). `ts_client_host()` already falls back to `status --json` Self.DNSName before mounts exist, and returns '' without `--ts-port`/login, so non-tailnet boots are unaffected.
- `docker/release/setup.sh` `step_tailscale`: after `blue-launch -s tail`, also restart the director and voice windows (`blue-launch -r` on the agent/voice services — check exact service keys; today only `-r web` runs) so the new Origin env takes effect without a container restart. Verify the watchdog (`pk dr wk sec web` in `entrypoint.sh`) doesn't fight the restarts.
- Confirm Caddy needs nothing (docs already state it does no Host check).

## Docs

- `docs/operations/release-image.md`: document `blue update installer`; update the tailscale row/section — origin allow-lists now auto-derive from tailscaled, `BLUE_WEB_CLIENT_ALLOW_HOST` manual `-e` note may need adjusting.
- `docs/project-features/agent-runtime-and-deployment.md` or the deployment-modes doc if the Origin-gate behavior description changes.

## Verification

- `bash -n` on edited shell files; `python3 -m py_compile` on blauncher files.
- `.venv/bin/python -m unittest discover -s tests` (blauncher/bdocker/lane-env suites).
- Manual/dev lane: `docker/release/stack.sh dev` + `scripts/e2e/release-e2e.sh --dev fast` if the release path is touched; a real tailscale check needs a logged-in tailnet — at minimum verify `ts_client_host()` derivation and that `-r` on the director window rebuilds env.

