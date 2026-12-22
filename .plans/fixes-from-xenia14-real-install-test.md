<!-- project: blue-director -->

# Fixes from the xenia14 real-install test (blue-director)

Project: blue-director. Three findings from the first real `curl | bash` install of the ported `docker/release/blue` + `blue.sh` on Ubuntu. Source checkout also has the docker-release toy testbed at `/Users/personal/projects/docker-release` for reference.

## Fix 1 — blue-setup hangs under non-interactive stdin (the real bug)

Observed on xenia14: `blue` install execs `blue-setup` inside the container; with stdin at EOF (curl|bash, no tty) setup does NOT abort — it walks the checklist, marks credentialed steps skipped, but AUTO-EXECUTES the optional tailscale step: ran `tailscale up`, printed a login URL, blocked on auth until killed (timeout 124). Under `curl | bash` this hangs real users.

Changes:
- In the real `blue-setup` implementation (find it — likely `docker/release/setup.sh` or wherever the `blue-setup` binary comes from): detect non-interactive stdin UP FRONT (`[ -t 0 ]` false AND/OR first `read` hits EOF) and either abort with a clear "run `blue setup` from a terminal" message or mark ALL steps skipped — it must NEVER run an interactive step unprompted. Prefer abort-with-guidance; a silent all-skip could confuse.
- In `docker/release/blue` install path: do NOT auto-exec `blue-setup` when stdin is not a tty — print "first-run setup: run \`blue setup\` when you're at a terminal" instead. Keep the interactive exec when a tty IS present.
- Mirror the same guard in docker-release's `mock/blue-setup` if the same flaw exists there (it ran its EOF path cleanly on xpg, but check the tailscale-equivalent step).

## Fix 2 — `blue down` reports wrong state dir after --dir recreate

Observed: after `blue --dir ~/blue-alt-data up` recreated the container, `blue down` printed "state kept in /home/xpg/blue-director-data" (the config default) though the container was actually mounted on `~/blue-alt-data`.

Fix in `docker/release/blue`: when reporting preserved state, use the container's ACTUAL mount (from `docker inspect` mounts or the `blue.release.spec` label/config snapshot taken at `up`), not the config-file default. Both dirs were in fact kept — message only.

## Fix 3 — PATH warning clarity (cosmetic)

Install warns `~/.local/bin` isn't on PATH in the current shell. Verified it self-resolves on next login via `.profile`. Adjust the message to say it resolves on next login (keep the warning — it's still useful in the same session).

## Testing — FAST lanes only, no real-image machinery

The previous dispatches felt slow because agents reached for the full release-e2e/real-image gates. For these fixes:

- Unit level: `tests/test_lane_env.py` FakeDocker harness — add cases for the non-tty install path (no auto-setup exec), the down-message mount source, and the PATH message. `python -m unittest tests.test_lane_env` must pass.
- Script level: `bash -n` on touched scripts.
- Manager e2e: `scripts/e2e/release-manager-e2e.sh` (toy image, local) for the install→setup-skip→down flow if it covers these paths; extend if cheap.
- DO NOT run `scripts/e2e/release-e2e.sh` (real image) or rebuild the release image for these fixes — note in the plan/report that the real-image gate is deferred to the next release build.
- If a fix touches blue-director's `setup.sh` internals beyond the non-tty guard, check `tests/test_linux_install`-style coverage and keep it fast too.

## Docs

- `docs/operations/release-image.md`: document that install is fully non-interactive-safe (setup is opt-in via `blue setup`), and the `blue` vs `scripts/blue` boundary stays as documented.
- AGENTS.md §11 `bash -n` list already covers the files; no new entries needed unless new scripts appear.

## Status — DONE

- **Fix 1**: `setup.sh` `menu_pick` aborts with guidance on a non-tty
  stdin carrying no selection (`--dry-run` still walks all steps);
  `blue` install only execs `blue-setup` when `/dev/tty` opens, else
  prints the `blue setup` pointer. Also fixed a pipefail/`set -e`
  crash in `secretary_agent` when `agent_config.yaml` is absent.
  Mock mirrored in both `scripts/e2e/release-manager/mock/blue-setup`
  and the docker-release testbed (kept byte-identical).
- **Fix 2**: `down` reports the container's real `/data` mount via a
  new `container_data_dir` helper (also used by `adopt_container_dir`
  and `status`).
- **Fix 3**: PATH warning now says it resolves on next login.
- **Testbed port**: the same three fixes applied to
  `/Users/personal/projects/docker-release` (`scripts/blue`,
  `mock/blue-setup`, `test/e2e.sh` — committed `9535890`) so its own
  e2e stays green (28/28).
- **Verified**: `bash -n` on all touched scripts (+ the AGENTS.md §11
  list), `python -m unittest tests.test_lane_env` 56/56,
  `scripts/e2e/release-manager-e2e.sh` 32/32 (new assertions for the
  no-tty install skip, the mock abort, and the down-mount message).
- **Deferred**: the real-image gate (`scripts/e2e/release-e2e.sh`,
  release image rebuild) is deferred to the next release build per
  the plan — not run in this dispatch.
