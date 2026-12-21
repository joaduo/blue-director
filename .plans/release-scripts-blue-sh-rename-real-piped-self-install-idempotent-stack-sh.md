<!-- project: blue-director -->

Status: completed — all sections done; verified via unit tests + a real docker lifecycle run (see Verification).

# Release scripts: blue.sh rename, real piped self-install, idempotent stack.sh

Project: blue-director. Scope: `docker/release/install-full.sh` (→ `blue.sh`), `docker/release/stack.sh`, docs + references.

## 1. Rename install-full.sh → blue.sh

- `git mv docker/release/install-full.sh docker/release/blue.sh`; update its header comment and every reference.
- Update `docker/release/install.sh` header comment (it names install-full.sh as its twin).
- Update `docs/operations/release-image.md` — install section, curl one-liner, `blue` self-install notes.
- `BLUE_RAW_URL` inside the script points at the old raw path — must become `.../docker/release/blue.sh`.
- The PATH-installed command stays `blue` (`~/.local/bin/blue`) — unchanged UX.
- Grep repo-wide for `install-full` (CI workflows, AGENTS.md, README) and update all hits.

## 2. Piped `curl | bash` actually installs

Today `self_install_blue()` only prints the download recipe when the script can't copy itself (piped run). Change:

- When `$0` is `bash` (no copyable source), download `BLUE_RAW_URL` to `~/.local/bin/blue` (or first writable PATH dir) with `curl -fsSL`, `chmod +x`; keep the backup of a different existing `blue`; verify the downloaded file is really the script (marker grep).
- Download failure → fall back to printing the recipe; never fail the install.
- File-mode run keeps copying itself as today.
- Update header comment + release-image.md.

## 3. stack.sh: idempotent `up` + `down`, separate `update`

User's words: `up` should bring the env up if it's down, honor a changed runtime dir (`--dir`) on the fly by just mounting that other dir, `down` stops it, and `update` is a separate command. Changing the runtime data dir NEVER rebuilds or replaces the image — it only recreates the container (docker rm + run) with the new mount. All durable state lives on the mounted dir / host binds, never inside the container, so recreate is cheap and safe.

- `stack.sh [opts] up` — always converge to the requested spec:
  - No container → create + boot (current path).
  - Container exists (running or stopped) but spec differs (image, publish, mounts incl. --dir/--volume/--state-dir/--config-dir, env flags) → recreate: `down` + create path. The image is reused as-is; nothing is rebuilt.
  - Container running with identical spec → no-op, print status.
  - "Same spec" via a fingerprint stored as a container label at create time (e.g. `--label blue.release.spec=<sha256 of normalized args>`), compared on `up`.
- `stack.sh [opts] down` — unchanged (removes container, keeps image/volume/state).
- `stack.sh [opts] update` — NEW, the ONLY command that touches the image:
  - Registry image ref (e.g. `ghcr.io/joaduo/blue-director:latest`) → `docker pull`, then recreate the container with the same spec (down + up path). Local `blue-director:local` → run `build` instead of pull.
  - Then `wait_health`. Smoke stays manual.
- `reload` unchanged (in-env restart). `clean` unchanged (nuclear).
- `dev`/`dev-sync` untouched.

### Note
Another agent session just landed `--dir`/persistence work on main — rebase the plan work on top of it; the spec-fingerprint approach must include whatever mount layout that change introduced. Sync the checkout before implementing.

## 4. Docs

- `docs/operations/release-image.md`: blue.sh rename, piped self-install behavior, `up` idempotency (recreate-on-spec-change, image untouched), new `update` command.
- AGENTS.md references to install-full.sh / stack.sh — update if found.
- `bash -n` syntax check on edited scripts (AGENTS.md §11).

## Verification

- `bash -n` on blue.sh + stack.sh.
- `blue.sh --help`, `stack.sh --help` smoke.
- Simulate piped self-install in a temp HOME (local HTTP server or file:// for BLUE_RAW_URL).
- Exercise `up`/`down`/`update` against a local image if docker is available; otherwise flag `release-e2e.sh fast` for the dispatcher (AGENTS.md §10 — release/deploy code changed).
- Documentation impact: yes — release-image.md (AGENTS.md §8).
