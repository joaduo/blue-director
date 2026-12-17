<!-- project: blue-director -->

# Hard cut to blue-director — remove compat, standalone migration script

The migration to `blue-director` landed with a compat layer (legacy dir fallbacks, dual keeper-group registration, `BLUE_SECRETARY_*` env aliases, `bsec migrate`). User decision: **drop all of it** — the product is pre-release, there is no legacy install worth preserving. Everything assumes `blue-director`; migration of existing dev configs is a dumb search-replace script, not machinery.

## Work items

1. **Remove the compat layer** added by the migration (commit `f1d9d32` on `migrate-blue-secretary-identifiers-to-bl`):
   - Dir resolvers: delete the "prefer blue-director, fall back to blue-secretary" fallback — resolve `blue-director` only.
   - Port Keeper: remove dual-group registration/templates — register `blue-director` group only.
   - Env vars: remove `BLUE_SECRETARY_*` aliases — only the `BLUE_DIRECTOR_*`/current names.
   - e2e-live / tests: remove dual-group queries and legacy-role lookups.
   - `bsec migrate` command and any migration machinery inside common tools (bsec, blauncher, bdocker, provision/launch scripts, release `provision.sh` migrate-on-boot) — delete it all.

2. **Finish the sweep** — whatever `blue-secretary`/`BLUE_SECRETARY`/`blue_secretary` still remains in code, configs, docs, tests → `blue-director`. Judgement calls:
   - `CREDENTIAL_CONTEXT = "blue-secretary:1"` (port-keeper H1 domain separator): rename to `"blue-director:1"` — stored client H1s invalidate, humans re-enter passwords once. Document it.
   - Android `BluePrefs` keys (`blue_secretary_agent/model`): rename — pre-release, stale prefs are acceptable.
   - `secretary` persona terms stay (secagent, `agent.secretary.*` config keys, secretary conversations, `secretary-home.git`, `secretary-tools`).

3. **New standalone script** `scripts/migrate-to-blue-director` — NOT wired into bsec/launcher/provision machinery:
   - Dry-run by default: prints every file it would touch and every replacement.
   - `--yes` applies for real.
   - Scope: user config/state on the host — `~/.config/blue-secretary/` and `~/.local/share/blue-secretary/` (rename dirs to `blue-director`), plus content search-replace inside: Port Keeper `registry.yaml` (identities/secrets/clients/grants keyed `blue-secretary/…` → `blue-director/…`), `agent_config.yaml`, `config.yaml`, `secretary_url`, keeper `port_keeper.yaml`, docker state files, `local.env`.
   - Replace `blue-secretary` → `blue-director` and `BLUE_SECRETARY` → `BLUE_DIRECTOR` in file contents; report anything ambiguous instead of guessing.
   - Idempotent: running twice is a no-op.

## Verification
- `git grep -n "blue-secretary\|BLUE_SECRETARY\|blue_secretary"` → zero hits outside persona terms, historical docs/plans, and the migration script itself.
- `scripts/migrate-to-blue-director` dry-run against this machine's real `~/.config/blue-secretary` + `~/.local/share/blue-secretary` shows a sane diff; `--yes` then produces working `blue-director` dirs (verify `bsec`/`pkeeper` still resolve afterwards — or document that this machine's envs get re-provisioned).
- Fresh install path still works; port-keeper pytest + root unittest + blueclient checks as before.
- Docs updated (`docs/README.md` index if needed; remove `bsec migrate` docs added earlier).

## Context
- Base: chain on `migrate-blue-secretary-identifiers-to-bl` tip (contains the compat to remove).
- The mounts plan (`fix-empty-secretary-home-seed-in-release-image.md`) dispatches after this — it should see the final clean tree.

## Status

- [x] Compat layer removed — never existed on this branch; the sweep landed
  hard-cut (single keeper group, no dir fallbacks, no env aliases, no
  `bsec migrate`).
- [x] Sweep finished — zero `blue-secretary|BLUE_SECRETARY|blue_secretary`
  hits outside persona terms, `.plans`/`docs/plans`, the migration
  script + its test, and the documented old realm string.
- [x] `CREDENTIAL_CONTEXT` → `blue-director:1` (commented);
  `BluePrefs` keys → `blue_director_{agent,model}`; e2e-live
  legacy-role fallback deleted.
- [x] `scripts/migrate-to-blue-director` — dry-run default, `--yes`
  applies, idempotent, `.pre-blue-director.bak` backups, path-valued
  yaml keys + minted h1s reported for review. Dry-run against this
  machine's real install: 4 dir moves, 23 files, 63 registry tokens.
- [x] Verified: port-keeper pytest 159 pass; root unittest 2029 tests —
  only the 10 pre-existing `test_install_docker` env failures
  (`safe.directory` under the harness's fake HOME, repo owned by
  another account — same as the previous branch); blueclient vue-tsc +
  61 vitest pass; `bash -n` clean.

Commits: `870edd8` hard-cut rename · `641b433` migrate script + test + docs
