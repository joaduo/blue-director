<!-- project: blue-director -->

# Installer offers self-install into ~/.local/bin

## Status: done

- `docker/release/install-full.sh` — `offer_blue_command` runs last
  (after `blue-setup`) and can never fail the install. Name picked:
  `blue` — an existing different `blue` on PATH shows a collision
  note in the prompt.
- stdin TTY → y/N prompt; `~/.local/bin` on PATH → "installed: blue";
  not on PATH → still installed + `export PATH` hint; unwritable →
  first writable PATH dir suggested as a copy-paste recipe.
- stdin non-TTY (`curl | bash`, pipes, CI) → no prompt, just the
  `curl -fsSL <raw>/install-full.sh -o ~/.local/bin/blue` one-liner —
  which also answers the $0 problem: a piped script can't copy itself
  (`$0` is `bash`), so the recipe always re-downloads the canonical
  raw URL. TTY + pipe (rare) falls back to a `mktemp` + curl fetch.
- Docs — `docs/operations/release-image.md` quickstart + Upgrade
  bullet; `README.md` Docker install section.
- Tests — `TestInstallFullSelfInstall` in `tests/test_lane_env.py`:
  real pty via `script(1)` (yes/no/collision, PATH-hint variants) +
  piped-mode coverage. Verified: `bash -n` clean, `test_lane_env`
  26/26, `release-e2e.sh fast` PASS (colima docker daemon).

## Goal

When a user runs the downloaded bootstrap (`install-full.sh` via curl|bash or `bash install-full.sh`), it should offer to install itself as a `blue` command on PATH — so future upgrades/re-runs are just `blue` or `blue --dir …`.

## Behavior

- At the end of a successful run (or start — decide; end is friendlier since install already proven), check whether `~/.local/bin` is on PATH:
  - **On PATH**: copy the script there as `blue` (or `blue-director`? pick one, document — `blue` is short and matches the product name; check for collisions), `chmod +x`, print "installed: blue — rerun anytime with `blue`".
  - **Not on PATH but `~/.local/bin` exists**: still copy it there and print the one-line PATH hint (`export PATH="$HOME/.local/bin:$PATH"` — and mention adding to shell rc if they want it permanent).
  - **Neither**: print a copy-paste suggestion for a dir that IS on PATH (detect first writable PATH dir) — keep it a suggestion, never fail the install over this.
- Must work when piped via `curl | bash` — `$0` is `bash` then, so the script can't rely on its own path; it should embed/copy from a temp file it writes itself at start (curl|bash pattern: `tmp=$(mktemp); cat > $tmp <<'SCRIPT' …` is NOT how it works — actually when piped, the script IS stdin; simplest: have the script detect `curl|bash` mode and re-download itself via the known raw URL, or write a small launcher that calls the raw URL. Pick the simplest robust approach and document it).
- Non-interactive safety: the offer must not block — if stdin isn't a TTY, skip the prompt and just print the suggestion. If TTY, a simple y/N prompt is fine.
- Keep it legible — this is the "full" bootstrap, not the 3-line audit script; a small helper function is acceptable here.

## Scope

- `docker/release/install-full.sh` only — `install.sh` (minimal) and `stack.sh` untouched.
- Docs: `docs/operations/release-image.md` + README — document the `blue` command after install.
- Tests: fake-docker/fake-PATH coverage if the repo's test pattern allows; at minimum `bash -n` and a manual matrix (PATH contains ~/.local/bin / doesn't / non-TTY).

## Constraints

- Never fail the install because self-install failed — warn and continue.
- `scripts/e2e/release-e2e.sh fast` unaffected.
