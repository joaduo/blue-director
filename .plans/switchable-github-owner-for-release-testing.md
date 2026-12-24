<!-- project: blue-director -->

**Status: done** — `BLUE_GITHUB_*` env overrides in
`bsec/projects.py:_github_cfg`; `BLUE_REPO_SLUG` in
`docker/release/blue` + `blue.sh`; docs + tests updated. Root suite
passes except 10 pre-existing `test_install_docker` env failures
(git safe.directory / docker platform — fail on the clean tree too).

# Switchable GitHub owner for release-image testing

## Goal

Let the secretary and workers exercise the whole GitHub release lane
(tag push → GHCR publish → image pull) against a dedicated test GitHub
account, without touching the official `joaduo/blue-director` repo or
its GHCR packages. Default behavior stays the official repo; the test
account is opt-in via configuration.

## Context

- The release workflow already derives the image owner from
  `GITHUB_REPOSITORY_OWNER`, so a repo living under the test account
  automatically publishes to `ghcr.io/blue-director-ci/blue-director` — no
  workflow changes needed and no collision with the real package.
- `docker/release/push_to_ghcr.sh` (being renamed `push-release.sh` in
  the base-image plan) auto-detects any github.com remote — already
  account-agnostic.
- Hardcoded `joaduo/blue-director` defaults live in:
  - `docker/release/blue` — `BLUE_BASE_URL` default
    (`raw.githubusercontent.com/joaduo/blue-director/main/...`) and
    `IMAGE` default (`ghcr.io/joaduo/blue-director:latest`)
  - `docker/release/blue.sh` — same `BLUE_BASE_URL` default
  - `docker/release/entrypoint.sh` — comment only
  - `docs/operations/release-image.md`, `README.md` — docs/examples
  - `tests/test_lane_env.py` — assertions on the defaults

## Changes

### `agent.projects.github` — the real switch point (bsec/projects.py)
The secretary's GitHub identity is already a config block:
`user`, `owner`, `ssh_key`, `token_file`, `host` in
`agent_config.yaml` (`docs/agent_config.example.yaml` ~L193). PAT
resolution is `token_file` > `$GITHUB_TOKEN` keeper secret > authed
`gh`. Switching to the test account = pointing this block at it —
user/owner/token_file/ssh_key/host. Work needed:

- Decide the switching mechanism: a second named profile
  (e.g. `agent.projects.github.test` + a selector), an env override
  (`BLUE_GITHUB_*`), or per-env `agent_config.yaml` edits. Env override
  fits "workers and secretary can switch" best — pick one, document it.
- Mirror the credential slots for the test account: `token_file`
  (host), or keeper secrets `GITHUB_TOKEN` (director role) /
  `GH_TOKEN` (blue-agent-secretary, secagent only — workers never get
  it, by design).
- Workers need NO GitHub creds: they push to the gitserver and
  `bsec gitserver mirror` publishes heads+tags upstream under the
  secretary identity — repointing the block redirects worker-driven
  releases to the test repo automatically.

### `docker/release/blue` + `docker/release/blue.sh`
Introduce `BLUE_REPO_SLUG` (name TBD — match existing env naming, e.g.
`BLUE_GITHUB_REPO`): `<owner>/<repo>`, default `joaduo/blue-director`.
Derive both defaults from it:
- `BLUE_BASE_URL` default → `https://raw.githubusercontent.com/${SLUG}/main/docker/release`
- `IMAGE` default → `ghcr.io/${SLUG%%/*}/blue-director:latest`? — NO:
  image repo name may differ from git repo name; simplest correct
  mapping is `ghcr.io/<owner>/<image-repo>` where image repo defaults
  to the git repo name, overridable by existing `BLUE_IMAGE`. Document
  that `BLUE_IMAGE`/`IMAGE` still wins when set.
- Explicit env vars (`BLUE_BASE_URL`, `BLUE_IMAGE`) keep precedence —
  the slug only feeds defaults.

### `docker/release/push-release.sh`
Already remote-agnostic (first github.com remote). Optionally accept
`--remote <name>` already supported positionally — no change needed
beyond the rename planned separately. Verify it works when the checkout
has both `origin` (official) and a test remote: document that the test
remote should be passed explicitly or named so detection picks it.

### Docs
- `docs/operations/release-image.md`: new section "Testing against a
  scratch GitHub account" — env vars, PAT scopes needed
  (`repo`/`workflow` for pushes incl. workflow files, `write:packages`
  for GHCR), `docker login ghcr.io` with the test PAT, and the caveat
  that `GITHUB_TOKEN` inside the test repo's workflows is automatic.
- `README.md` quickstart stays official; maybe one-line pointer.

### Tests
- `tests/test_lane_env.py`: update default assertions; add coverage
  that `BLUE_REPO_SLUG` (or chosen name) rewrites both defaults and
  that explicit `BLUE_BASE_URL`/`BLUE_IMAGE` still override.

## Prerequisites — already done (user-side)

- Test GitHub account: **`blue-director-ci`** (machine user, created
  2026-12-24).
- Credentials already provisioned on BOTH agent OS users (`personal`,
  `secretary`) — SSH key registered on the account, `gh auth login`
  with a classic PAT (`repo` + `workflow` + `write:packages` +
  `read:packages` scopes — GHCR rejects fine-grained PATs), and
  `docker login ghcr.io`. **The worker can use `git`, `gh`, and
  `docker` against `blue-director-ci` directly** — no extra setup.
- Remote URL form: `git@github.com:blue-director-ci/<repo>.git`;
  images publish to `ghcr.io/blue-director-ci/<repo>`.
- Still user-side: the private test repo must exist and carry the
  code (push `main` from a checkout — workflows travel with it).

## Verification

- `.venv/bin/python -m unittest tests.test_lane_env` (and root suite).
- `bash -n docker/release/blue docker/release/blue.sh`.
- The worker can run the smoke itself once the test repo exists:
  push a branch + a `v*` or `base-*` tag to the `blue-director-ci`
  remote, watch Actions via `gh run list/view` (already authed), and
  `docker pull ghcr.io/blue-director-ci/blue-director(-base):<tag>`
  (already logged in).

## Notes

- Workers pushing to the self-hosted gitserver are unaffected — GitHub
  access stays secretary-side; `gitserver mirror` does the publishing.
- The `agent.projects.github` block also feeds `project_create`
  (remote creation via REST API) — the test PAT needs repo-creation
  scope too, or that path must be documented as official-only.
- If the test repo name differs from `blue-director`, the image name
  follows the *git repo name* by default; set `BLUE_IMAGE` explicitly
  when they diverge.
- Secret handling: the PAT lives in each machine's git credential
  helper / `docker login` — never in the repo; document revocation
  path.

