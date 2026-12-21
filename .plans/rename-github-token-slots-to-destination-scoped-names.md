<!-- project: blue-director -->

# Rename GitHub token entry-point variables to destination-scoped names

**Status: completed** — see Verification for what ran.

## Goal

`GITHUB_TOKEN` and `GH_TOKEN` look like duplicates but are two different PATs bound to different consumers. Introduce destination-scoped names **at the operator-facing entry points only** — `GITHUB_TOKEN_DIRECTOR` and `GH_TOKEN_SECRETARY` — and map them onto the existing internal names. Nothing internal changes, so backward compatibility is preserved.

## New names

| Entry-point name (what the operator types) | Maps to (unchanged internals) | Consumer | Purpose |
|---|---|---|---|
| `GITHUB_TOKEN_DIRECTOR` | keeper slot `GITHUB_TOKEN` on role `blue-director` → process env `GITHUB_TOKEN` | the director | project_create remote minting, gitserver mirrors |
| `GH_TOKEN_SECRETARY` | keeper slot `GH_TOKEN` on role `blue-agent-secretary` → process env `GH_TOKEN` | the secagent only (workers never see it) | the secretary's own `gh` pushes |

## Scope — entry points and mapping only

Internal layers stay exactly as they are: keeper slot names, `DIRECTOR_SECRETS`/`SECAGENT_ONLY_SECRETS`/`KEEPER_ONLY_SECRETS` in `bsec/docker.py`, `netaccess.SECRETARY_SECRETS`, `server.py keeper.export_secrets`, `bsec/projects.py` env resolution, and the `gh`-native `GH_TOKEN` injection. No vault migration, no process-env rename.

1. **`docker/release/setup.sh` `step_github`** — prompts show only the new names ("GITHUB_TOKEN_DIRECTOR", "GH_TOKEN_SECRETARY"); `vault_write` still targets the existing slots (`blue-director/GITHUB_TOKEN`, `blue-agent-secretary/GH_TOKEN`). `--check`/`slot_state`/`is_set` output rows print the new names. Old names keep working silently: an env file or habit that still says `GITHUB_TOKEN`/`GH_TOKEN` is accepted where the code reads env, but the old names are **not documented anywhere** — docs, prompts and examples show only the new ones.
2. **`scripts/e2e/release-e2e.sh` live lane** — `.env.release-e2e` contract accepts `GITHUB_TOKEN_DIRECTOR` and `GH_TOKEN_SECRETARY`; fall back to `GITHUB_TOKEN`/`GH_TOKEN` when the new keys are absent so existing env files keep working. Update the header comment documenting the keys.
3. **Operator docs** — `docs/agent_config.example.yaml` secret comments (~lines 85, 198-206) and `docs/operations/release-image.md` credential table: show the new entry-point names and note they map to the keeper slots. Other docs (`docker-director.md`, `docker-secagent.md`, `ephemeral-dev-envs.md`, `gitserver.md`, `port-keeper` docs) only where they document the operator-facing names.
4. **Tests** — `tests/test_bsec_projects.py`, `tests/test_keeper_secrets.py`, `tests/test_secagent_docker.py`: extend fixtures to cover the new-name → old-slot mapping where the entry-point parsing is unit-testable (setup.sh prompt flow may be covered by `test_linux_install`-style tests — check for existing setup.sh coverage first).
   - *Done as:* no prior `docker/release/setup.sh` coverage existed, so new `tests/test_release_setup.py` (test_linux_install-style: stub `port-keeper` + `blue-launch`, provisioned-shape home) pins the new-name → old-slot mapping, the set-state notes, `--check` rows, the checklist label, and the TTY prompt labels via a pty. The three named files only exercise the unchanged internals — nothing to extend there.
   - *Deviation:* `step_github` gained no env-var read — `KEEPER_ONLY_SECRETS` deliberately keeps GitHub tokens out of inherited env (the host's `GITHUB_TOKEN` is usually the operator's own), so "accepted where the code reads env" applies to `release-e2e.sh`'s `.env.release-e2e` contract only.

## Explicitly out of scope

- Renaming keeper slots, secret registries, or process env vars (the earlier deeper-rename draft superseded this).
- `pkeeper secret set` CLI syntax — it already takes the slot name explicitly; docs may mention the mapping but the command stays generic.

## Docs impact

`docs/agent_config.example.yaml` (secret names are contractual), `docs/operations/release-image.md` credential section; light touch elsewhere.

## Verification

- `.venv/bin/python -m unittest discover -s tests` (root suite) + `bash -n docker/release/setup.sh scripts/e2e/release-e2e.sh`.
- Manual: `blue-setup --only github` prompts show new names and write the right slots; `.env.release-e2e` with new keys drives `release-e2e.sh live` credential seeding; an env file with only old keys still works.
