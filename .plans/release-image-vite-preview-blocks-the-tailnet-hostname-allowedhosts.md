<!-- project: blue-director -->

# Release image: vite preview blocks the tailnet hostname (allowedHosts)

# Release image: vite preview blocks the tailnet hostname

## Symptom

On a fresh machine running the release image, opening `https://<machine>.<tailnet>.ts.net/` returns vite preview's Host-check error: `Blocked request. This host (...) is not allowed. To allow this host, add it to preview.allowedHosts`. Host-multi (bdocker on macOS) does NOT hit this.

## Root cause (verified)

- `blueclient/vite.config.ts` reads `BLUE_WEB_CLIENT_ALLOW_HOST` (comma-separated) into `server.allowedHosts`/`preview.allowedHosts`; empty by default.
- On macOS, `scripts/bdocker/bdockerlib/tailscale.py::allow_env()` exports `BLUE_WEB_CLIENT_ALLOW_HOST=$TAILNET_NAME` into the stack env — that's why host-multi works.
- Inside the Linux release container `allow_env()` returns `{}` (disabled on Linux), and nothing else sets the var, so `vite preview` rejects the Tailscale Serve hostname. `launch.sh` runs `blauncher --preview --ts-port …`; `web_client_env()` in `builders.py` only forwards `BLUE_WEB_CLIENT_ALLOW_HOST` if it's already in the process env.
- Note: the pending Caddy plan replaces vite preview in the release image, which would mask this — but the fix belongs at the source so `vite preview`/`--preview` mode and any proxy hostname work everywhere, and current released images get a documented workaround.

## Desired behavior

When the stack is published via Tailscale Serve (`--ts-port`), the web client's Host check must accept the published `https://<host>` name automatically — no manual env needed. Any operator-set `BLUE_WEB_CLIENT_ALLOW_HOST` still wins/appends.

## Implementation sketch (agent may adjust)

- The published hostname is knowable: `scripts/blauncher/blauncherlib/tailscale.py::ts_url()` already parses `tailscale serve status` for the `https://<host>` bound to `ts_port`.
- Best seam: when building the client command env (`builders.py::web_client_env`), if `self.ts_port` is set, resolve the serve host (serve status first; fall back to the machine's MagicDNS name via `tailscale status --self` + tailnet) and merge it into `BLUE_WEB_CLIENT_ALLOW_HOST` — unless the operator already listed it. Mind launch ordering: the client may start before `svc_tail_op apply` populates serve status on first boot, so the fallback matters; alternatively persist the resolved name into `release.env`/env at `setup.sh step_tailscale` time (it already runs `tailscale up` and knows the tailnet).
- Also export/forward the var through `docker/release/stack.sh`/`install.sh` run args if the chosen seam needs container env (`-e BLUE_WEB_CLIENT_ALLOW_HOST=…`) — document the manual `docker run -e` workaround for already-deployed images in `docs/operations/release-image.md`.

## Tests

- Unit tests around the env-building/host-resolution seam (mock `tailscale serve status` output; cover: host extracted and merged, operator value preserved, no ts_port → unchanged env, serve-status unavailable → fallback path).
- `scripts/e2e/release-e2e.sh fast` should still pass.

## Docs

- `docs/operations/release-image.md` env table already lists `BLUE_WEB_CLIENT_ALLOW_HOST` — update wording: auto-derived from Tailscale Serve when `--ts-port` is used; manual `-e` override for existing deployments.
- `docs/operations/bdocker.md` / `docs/project-features/agent-runtime-and-deployment.md` if the allow-host behavior is described there.

## Status — done

- `blauncherlib/tailscale.py`: `ts_serve_host()` parses the `serve status`
  block bound to `:TS_PORT`; `ts_client_host()` resolves the published
  hostname (serve status → `status --json` Self.DNSName fallback) or ''.
- `blauncherlib/builders.py`: `web_allow_hosts()` merges that host into
  `BLUE_WEB_CLIENT_ALLOW_HOST` (operator list preserved, deduped) for
  every client window server (dev/preview/caddy).
- `docker/release/setup.sh` `step_tailscale`: `blue-launch -r web` after
  publish so a vite-preview client picks the name up without a manual
  restart.
- Tests: `TestWebAllowHosts` in `tests/test_blauncher.py` (6 cases).
- Docs: `docs/operations/release-image.md` env table (auto-derive +
  `-e` workaround for older images), `docs/operations/bdocker.md`,
  `docs/project-features/agent-runtime-and-deployment.md`.
- Verified: `test_blauncher` 108 tests green; `release-e2e.sh --dev
  fast` PASS. No container run-arg changes needed — the resolution
  happens inside the launcher's own environment.
