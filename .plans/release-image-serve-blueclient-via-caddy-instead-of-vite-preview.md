<!-- project: blue-director -->

# Release image: serve blueclient via Caddy instead of vite preview

# Release image: Caddy for the web client

## Goal

Replace `vite preview` (Node) as the release image's web-client server with **Caddy** — a single static binary that serves `blueclient/dist` and reverse-proxies `/agent` and `/voice` (including WebSocket). Removes the long-running Node process and its RAM footprint; the vite build stays at image build time only.

## Current state

- `docker/release/launch.sh` invokes `blauncher --preview`.
- `scripts/blauncher/blauncherlib/builders.py::build_cmd_client_preview` runs `npm run build && npm run preview -- --port 5177 --strictPort` inside `blueclient/`.
- `blueclient/vite.config.ts` `preview.proxy` forwards `/agent` → `127.0.0.1:$BLUEBUTTON_AGENT_PORT` (rewrite strips `/agent`, `ws: true`) and `/voice` → `127.0.0.1:$BLUEBUTTON_VOICE_PORT` (same). `BLUE_WEB_CLIENT_BIND`/`BLUE_WEB_CLIENT_ALLOW_HOST` control bind + Host check.
- The client calls same-origin `/agent/*` (incl. `/agent/events` WS) and `/voice/*`; there is **no client-side router**, so SPA fallback is a safety net only.
- Port 5177 is already `EXPOSE`d and published by `docker/release/stack.sh` (default `127.0.0.1:8080:5177`); smoke checks hit the same URL — unchanged.
- Auth is header/query-based (Authorization Bearer/Basic, WS query param) — the proxy must pass headers untouched.

## Design

One static `Caddyfile` template baked into the repo works for every env because upstream ports arrive as env vars (Caddy `{$VAR}` placeholders). The client window keeps its name/port; only its command changes.

### Caddyfile (baked, e.g. `docker/release/Caddyfile`)

```
{
    admin off
    auto_https off
}

:{$BLUE_WEB_CLIENT_PORT} {
    @agent path /agent/*
    handle @agent {
        uri strip_prefix /agent
        reverse_proxy 127.0.0.1:{$BLUEBUTTON_AGENT_PORT}
    }
    @voice path /voice/*
    handle @voice {
        uri strip_prefix /voice
        reverse_proxy 127.0.0.1:{$BLUEBUTTON_VOICE_PORT}
    }
    handle {
        root * /opt/blue/blueclient/dist
        try_files {path} /index.html
        file_server
    }
}
```

Notes for implementation:
- Verify `handle`/`@matcher` ordering gives `/agent`+`/voice` precedence over the static `handle` (use `route` if Caddy's default ordering is ambiguous).
- `:port` binds all interfaces — correct inside the container (equivalent of `BLUE_WEB_CLIENT_BIND=0.0.0.0`). If the proxy is ever used on a host dev env, add a `{$BLUE_WEB_CLIENT_BIND}`-style site address variant.
- `reverse_proxy` handles WS Upgrade natively — covers `/agent/events` and the voice socket.
- Vite's `changeOrigin` rewrote the Host header; verify the director/voice servers don't depend on it (auth is header-based). If they do, set `header_up Host` accordingly.
- Vite's `allowedHosts` check disappears — remote access via Tailscale Serve keeps working unchanged.

## Changes

1. **`docker/release/Dockerfile`** — add `ARG CADDLY_VERSION=<pinned>` (official static build, ≥7 days old); download the per-arch tarball/zip from caddyserver.com into `/usr/local/bin/caddy` with sha256 verification (same pattern as the Tailscale/Devin installs). Keep `cd blueclient && npm run build` — dist stays baked.
2. **`docker/release/Caddyfile`** (new) — the template above; env placeholders resolved at `caddy run` time.
3. **`scripts/blauncher/blauncherlib/builders.py`** — new client-server variant: `build_cmd_client_caddy()` emitting `caddy run --config <Caddyfile> --adapter caddyfile` with the env exports the window already gets (`BLUEBUTTON_AGENT_PORT`, `BLUEBUTTON_VOICE_PORT`, plus `BLUE_WEB_CLIENT_PORT`). No `npm run build` — dist is baked in the image; revisit if the variant is ever used where dist isn't prebuilt.
4. **CLI/state plumbing** — a flag/env selecting the client server (e.g. `--web-proxy caddy` or `client_web=caddy`), threaded through `cli.py` → `ops.py` the same way `client_preview` flows today, including the `-b web` override path (`ops.py` ~line 514-547). `--preview`/vite dev stays the default everywhere else.
5. **`docker/release/launch.sh`** — pass the new flag instead of `--preview`.
6. Keep `EXPOSE 5177`, `stack.sh` publish defaults, and smoke checks untouched.

## Docs

- `docs/operations/release-image.md` — services list (caddy replaces vite preview), RAM note, Caddyfile location.
- `docs/operations/deployment-modes.md` — if the new flag surfaces in the `blue`/`bdocker` vocabulary.
- No config-example changes expected (env vars reuse existing names).

## Verification

- `scripts/e2e/release-e2e.sh fast` — boots the release container; web client must load, auth must work.
- Manual: `docker run` the image, `curl /`, `curl /agent/...` health path, open a WS to `/agent/events`, exercise a voice WS path.
- `docker stats` before/after — record the Node-vs-Caddy RSS delta in the plan's report.
- Rollback: the vite preview path remains one flag away.

## Out of scope

- Dev/docker-single envs keep `vite dev`/`vite preview` unchanged.
- The separate non-root hardening plan (next draft) — Caddy just needs to run as whatever user services end up on; bind port >1024 so no privilege needed.

## Status — done

Implemented as planned, with these decisions/corrections:

- **Flag**: `--web-server dev|preview|caddy` on blauncher
  (`scripts/blauncher/blauncherlib/cli.py`); `--preview` is kept as
  shorthand for `preview` and conflicts die. State is a single
  `client_web` string (replaces `client_preview` int) in
  `state.py`; dispatch in `builders.py::build_cmd("client")`; the
  `-b web` override in `ops.py::svc_build` picks the caddy command
  when selected (still rebuilds dist/ via npm first).
- **Caddyfile bind fix**: `{$ADDR}` as the site address made Caddy a
  *Host matcher*, not a bind — `0.0.0.0:5177` would have rejected
  every published request (caddy itself warns). The site stays
  `:{$BLUE_WEB_CLIENT_PORT}` and `bind {$BLUE_WEB_CLIENT_BIND}`
  carries the interface (loopback default in the builder's window
  env, `0.0.0.0` via launch.sh inside the container).
- **Matcher superset**: `@agent path /agent /agent/*` (and `/voice`)
  — the bare path also hits the proxy, matching vite's prefix
  semantics closely enough.
- **Caddy pin**: `CADDY_VERSION=2.11.9` (2026-11-05, >7 days old) —
  official GitHub tarball, per-arch sha256 args verified in the
  Dockerfile (`CADDY_SHA256_AMD64/ARM64`); sums verified locally
  against the published sha512 list.
- Verified locally with real caddy 2.11.9 (macOS build): `adapt`
  clean; `/` serves dist/index.html; `/agent` + `/voice` proxy with
  Authorization/query intact and path-prefix stripped; WS Upgrade
  round-trips 101; SPA fallback serves index.html; Host-agnostic.
- **E2E fix found by the lane**: `restart_cmd_port`
  (`blauncherlib/sessions.py`) only scraped `--port N` from the
  recorded .hist — caddy carries `BLUE_WEB_CLIENT_PORT=` instead, so
  `blue-launch -r web` couldn't locate the window. Now falls back to
  the env-var form (test added).
- Docs: `release-image.md` (services row, RAM note, env vars,
  honest-limits bundle bullet), `blueclient.md` plumbing note,
  entrypoint/launch/stack/sync comment touch-ups.

### Verification results

- `scripts/e2e/release-e2e.sh fast` — PASS end-to-end on the rebuilt
  image (auth, tool surface, project_create, echo dispatch, ssh
  clone, `docker restart` + `blue-launch -r env` resilience —
  `client → up on :5177`).
- RAM delta (`ps rss` inside the release container): caddy
  `caddy run` ≈ **43 MB** vs `node vite preview` ≈ **154 MB** — about
  **110 MB** (~72%) less, plus no `npm run build` on client restarts.
- `tests.test_blauncher` (102) + `test_bdocker` + `test_blue` — 271
  tests green; `bash -n` on touched scripts clean.
- Rollback: `--preview` / `--web-server preview` unchanged.
