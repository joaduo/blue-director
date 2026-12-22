<!-- project: blue-director -->

# Port docker-release installer + manager into blue-director

Project: blue-director. Source material lives in the sibling checkout `/Users/personal/projects/docker-release` (same agent_user `personal` — read it directly; it's the proven, e2e-tested implementation). Goal: give blue-director the two-script end-user install/manager flow that docker-release validated on real Ubuntu.

## What docker-release proved (reference implementation)

- `scripts/blue.sh` — tiny curl|bash entry: fetches `blue` from a raw URL base (`BLUE_BASE_URL`/`BLUE_URL` env-overridable), marker-verifies, runs it, cleans temp.
- `scripts/blue` — ONE file, installer + manager. Self-dispatch: no verb → full install (docker check with OS-specific missing-docker guidance → self-install to ~/.local/bin → write config → ensure image → `docker run` → wait /health → run `blue-setup` in container). Verbs: `up`, `down`, `stop`, `restart`, `status`, `logs`, `update`, `setup`, `--dir`. Idempotent via `blue.release.spec` container label fingerprinting normalized run args; spec drift → rm + recreate on same image; `update` is the only image-touching verb (registry pull or rebuild-from-source for local refs).
- Image distribution lanes: local → registry pull → `BLUE_IMAGE_URL` tarball → build-from-source (fetch Dockerfile/context over raw URL + docker build). For blue-director the default is the registry image `ghcr.io/joaduo/blue-director`.
- `test/e2e.sh` — 25-check harness, temp HOME, temp state dirs; portable pattern worth porting or referencing.
- `mock/blue-setup` — fake setup with real menus; decide whether blue-director needs an equivalent mock lane.

## Porting considerations — read before writing code

1. **Naming collision**: blue-director already has `scripts/blue` — the dev front door routing to bdocker/stack.sh/bsec. The end-user manager also wants to be `blue`. Decide: does the installed `~/.local/bin/blue` coexist with repo `scripts/blue`? Likely the installer/manager file should live under `docker/release/` (e.g. `docker/release/blue` + `docker/release/blue.sh`) and NOT be confused with `scripts/blue`. Document the distinction in release-image.md.
2. **Existing scripts**: `docker/release/install.sh`, `install-full.sh` (recently renamed to `blue.sh` on branch release-scripts-blue-sh-rename-real-piped-self-install-idempotent-stack-sh — check what actually landed on main first), and `stack.sh` (build/up/smoke/reload/down/clean + new `update`). The ported manager overlaps stack.sh's lifecycle verbs. Decide the boundary: `blue` (end user, pull image, no build) vs `stack.sh` (developer, build from checkout, smoke gates). Probably keep both; `blue` is the curl|bash product, stack.sh stays the dev orchestrator. `blue update` ↔ `stack.sh update` relationship must be documented.
3. **Real image contract**: the real image's entrypoint runs `blue-provision` + tailscaled + launcher — heavier than the toy. The manager's `up` must wait on `/health` (8766) like stack.sh's wait_health; `blue-setup` is the REAL setup.sh inside the image (interactive first-run). `blue setup` verb should `docker exec -it <c> blue-setup`.
4. **State layout**: docker-release used one `--dir` mounted at /data; blue-director release supports both `--dir` all-in-one and the split state/config binds (STATE_DIR/CONFIG_DIR). The ported manager should probably adopt `--dir` as the simple end-user path and keep the split mounts as advanced/env options — match whatever stack.sh does on main today.
5. **URLs**: BLUE_BASE_URL default → `https://raw.githubusercontent.com/joaduo/blue-director/main/docker/release` (adjust path to wherever the files land); BLUE_IMAGE default → `ghcr.io/joaduo/blue-director:latest`.
6. **Git state**: sync/checkout may have unmerged branches (release-scripts-*, one-dir-flag work). Base the port on current main; if dispatch hits divergent_branches, stop and report — do not pass divergence consent.
7. **Docs**: update `docs/operations/release-image.md` (install section → blue.sh/blue flow), `docs/operations/deployment-modes.md` if it references the installer, AGENTS.md §10/§11 script lists (bash -n additions), README if it mentions install.
8. **Verification**: `bash -n` all touched scripts; port/adapt the e2e harness or run docker-release's `test/e2e.sh` pointed at the ported scripts with `IMAGE`/`BLUE_*` overrides against the toy image; `scripts/e2e/release-e2e.sh fast` as the real-image gate if feasible — flag if it can't run.

## Deliverable

- `docker/release/blue.sh` + `docker/release/blue` (names TBD during implementation, keep consistent with whatever install-full.sh→blue.sh rename already landed).
- Old install.sh/install-full.sh: replaced or kept as thin wrappers? Prefer: `blue` subsumes them; keep `install.sh` only if it serves a distinct minimal purpose — decide and document.
- Docs updated per AGENTS.md §8.

## Status — done

- [x] `docker/release/blue` — the one-file installer+manager (ported from docker-release `scripts/blue`): defaults `ghcr.io/joaduo/blue-director:latest`, `blue-director` container, `8080:5177`, `~/blue-director-data`; added `--env`/`BLUE_ENV`, `--git-publish`/`GIT_PUBLISH`, `EXTRA_ENV` (all in the spec fingerprint); `wait_health` 240s; `version` reads image `BLUE_REPO_*` + the director `/version` endpoint. `BASH_SOURCE[0]:-` fix so a raw `curl …/blue | bash` also works.
- [x] `docker/release/blue.sh` — rewritten as the thin fetch+handoff entry (docker-release shape).
- [x] `install.sh` **deleted** — `blue` subsumes it (it was also non-idempotent); the auditable minimal path is `blue.sh` now.
- [x] No source-build lane: a build needs the whole checkout → local refs are used-if-present; missing local ref / `update` on one dies pointing at `stack.sh --image <ref> build`. `BLUE_IMAGE_URL` tarball lane kept.
- [x] `--dir` is the only state knob (split state/config mounts stay `stack.sh`'s advanced layout).
- [x] Mock lane: copied verbatim to `scripts/e2e/release-manager/mock/blue-setup` (fixture for the toy image, not the product).
- [x] `scripts/e2e/release-manager-e2e.sh` + `release-manager/image/` — 29 checks, all pass. Update lane proven via `BLUE_IMAGE_URL` tarball (no source build to refresh a local ref).
- [x] `tests/test_lane_env.py` — `TestInstallSh`/`TestBlueSh`/`TestBlueShSelfInstall` rewritten as `TestBlueManager` (FakeDocker argv/converge/update) + `TestBlueShEntry` (fake curl fetch/marker/handoff) + `TestBlueSelfInstall`; 49 pass.
- [x] Docs: release-image.md quickstart + boundary/`Two blue`s/upgrade/migration, README docker install, AGENTS.md §10 lane + §11 syntax list, deployment-modes.md release note + testability row, provision.sh comment.
- [x] `scripts/e2e/release-e2e.sh fast` — real-image gate: **PASS** (auth, tools, project_create, echo dispatch, ssh clone, docker restart + reload all green on `blue-director:local`).
