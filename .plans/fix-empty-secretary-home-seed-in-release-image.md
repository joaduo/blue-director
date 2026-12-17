<!-- project: blue-director -->

**Status: completed** — `git add -A` fix + append-only repair paths in
`docker/release/provision.sh`; host bind mounts (state under
`~/.local/share/blue-director`, config/identity under
`~/.config/blue-director` 0700) in `docker/release/stack.sh` +
`docs/operations/release-image.md`. Git mechanics verified locally;
docker build/up/smoke NOT run (no daemon on this host).

# Fix empty secretary-home seed in the release image

Found while testing the release image: the secretary inside the container doesn't know its role — no `AGENTS.md`, no `.devin/rules`, no tool-surface contract. Root cause confirmed.

## Root cause
`docker/release/provision.sh` seeds the secretary home from `home-skel/` but every seed path does `git init` + `git commit --allow-empty` **without `git add -A`** — so all seed commits are empty trees:

- `seed_home_repo()` gitserver lane (~line 182-188): copies `home-skel` into a tmp repo, commits `--allow-empty`, pushes → `secretary-home.git` on the store has zero files.
- `seed_home_repo()` local lane (~line 196-199): same bug.
- HOME_DIR fallback paths (~lines 255-258, 262-265): `cp -an home-skel` then init + empty commit — the files ARE copied to the worktree but never committed, so `git status` is dirty and a later clone/reset loses them; also the working copy may be fine but the repo is wrong.

Verified in the running container: `/root/.local/share/blue-secretary/prod` has `git ls-files` = 0, no `AGENTS.md`, no `.devin/` (only `scripts/secretary-tools`, which the secagent spawn drops in separately).

`home-skel/` itself is correct: `AGENTS.md`, `.devin/rules/{language,secretary}.md`, `scripts/secretary-tools`, `.gitignore`.

## Fix
1. In `seed_home_repo` (both lanes): `git add -A` before the seed commit so the home-skel content actually lands in `secretary-home.git` / the local repo.
2. In the HOME_DIR init paths: `git add -A` before commit as well (the `cp -an` already places the files).
3. **Existing volumes**: provision is idempotent and skips reseeding when `refs/heads/<env>` exists — an empty seed stays empty forever. Add a repair path: if the seeded branch's tree is empty (`git ls-tree -r HEAD` empty) or the env-home repo has zero tracked files, re-seed with the real content as a NEW commit (the store is append-only — no force-push/amend). For `secretary-home.git` on the store: push a follow-up commit adding the files. Keep it simple and idempotent.
4. The docker-single `--allow-empty` seeds are intentional (HEAD placeholders for the sandbox) — do NOT touch `docker/docker-single/provision-*.sh`.

## Additional requirement — ALL user data lives on host mounts
**Goal: deleting the image (`docker rmi`) and re-running it loses nothing.** Every piece of "net user information" must live on host bind mounts, not inside the `/data` named volume. Defaults (single-user release lane):

- `~/.local/share/blue-director/home/` → mounted at `/data/home` — secretary env home(s): plans, memory, `.devin/rules`, `scripts/secretary-tools`, the env `.git`.
- `~/.local/share/blue-director/git/` → mounted at `/data/git` — the in-container gitserver's bare repos (`/srv/git`).
- `~/.config/blue-director/` → mounted at `/data/config` — env configs + the Port Keeper vault (`registry.yaml`). NOTE: this includes secrets — file perms must stay tight (0700/0600) and docs must warn.

`stack.sh` gets the mounts with those defaults (overridable via flags/env, e.g. `--data-dir`/`--config-dir` or per-mount flags — agent picks the cleanest UX; the `docker run` one-liner in docs must show them). What remains on the named `/data` volume (or becomes container-local): only truly disposable/runtime state — logs, pidfiles, tailscale node key? (decide: tailscale node key is arguably user data → prefer keeping it under the config or home mount so re-login isn't needed; agent decides and documents).

Rules:
- Provision must treat mounted dirs correctly: existing `.git`/content → never reseed or clobber; empty dir → seed as today (with the `git add -A` fix). The repair path (item 3) must work through the mounts.
- Multi lane (`BLUE_INNER_USERS=multi`): account homes live under `/data/homes` — extend the scheme (e.g. `~/.local/share/blue-director/homes/`) or document the limitation; the secretary env home + git + config must be mountable in both lanes.
- First boot must create the host dirs with sane perms if missing.
- Docs: `docs/operations/release-image.md` — volumes section rewritten around the host-mount layout + quickstart updated; backup story becomes "copy these three dirs".

## Verification
- Fresh path: remove image + container + named volume, keep host dirs → `build` → `up` → everything works and host dirs contain the state.
- Fresh-volume path: `stack.sh clean` → `build` → `up` → inside the container, `git -C <env home> ls-files` lists `AGENTS.md`, `.devin/rules/*`, `scripts/secretary-tools`; the secretary's first turn shows it knows the secretary-tools surface (or at minimum the files are present and tracked).
- Existing-volume path: on the current `blue-director-data` volume, re-run provision/boot and confirm the env home gains the files (repair commit path).
- Mounted path: host dirs editable from outside; container restart keeps working; provision doesn't clobber host edits; `docker rmi` + re-`up` loses nothing.
- `stack.sh smoke` still passes.

## Context
- `scripts/install`'s host path already copies home-skel correctly (line ~167) — this bug is release-provision only.
- Docs: `docs/operations/release-image.md` if the seed behavior is described there.
