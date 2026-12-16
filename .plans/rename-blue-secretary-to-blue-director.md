<!-- project: blue-director -->

# Rename Blue Secretary to Blue Director

**Status: completed** — `Blue Secretary`/`blue-secretary` renamed to `Blue Director`/`blue-director` across prose, docstrings, help text, version output and STT vocabulary; machine identifiers (config/cache paths, Port Keeper group `blue-secretary`, `blue-secretary:1` auth context, `BLUE_SECRETARY_*` env vars, git/bot identities, test fixtures) intentionally left unchanged.

# Rename Blue Secretary → Blue Director

## Goal
Apply the official product name **Blue Director** (`blue-director`) across the repo's user-facing surface now that the codebase lives in its own public repository. The internal rebrand is already partially done (`bluedirector/` package, `bdocker`/`bdirector` launchers); this plan finishes the visible naming.

## Rename (user-facing)
- Prose in `README.md`, `AGENTS.md`, `docs/**` (all `.md` files): "Blue Secretary" → "Blue Director", `blue-secretary` → `blue-director` where it names the product/repo rather than a machine identifier.
- User-facing strings: UI labels/tooltips/placeholders in `blueclient/src`, CLI `--help`/docstrings in `bsec`, `scripts/`, `bluedirector/`, `port-keeper/` entry points.
- STT default vocabulary (`bluedirector/voice/stt.py` `DEFAULT_VOCABULARY`) and the prompt-corpus strings that name the product; update the matching tests (`tests/test_stt_corpus.py`, `tests/test_stt_service.py`, `tests/test_take_store.py`).
- `home-skel/` template files that greet/name the product.
- Comments that refer to the product by name (not identifiers).

## Keep unchanged (machine identifiers)
- Filesystem paths and directory names that must stay stable: `~/.config/blue-secretary`, `~/src/blue-secretary-dev`, per-env home dirs, `.storage/`.
- Port Keeper group/role/env names (`blue-secretary` keeper group, `blue-director` role already exists — do NOT churn role names; the keeper still registers legacy names).
- Environment variables, config keys in `agent_config.yaml` / `config.yaml`, package/module/directory names (`blue-agent`, `blue-smart`, `port-keeper`, `bsec`, etc.), docker container/volume names, git remote URLs.
- The internal domain term "secretary" as the assistant persona in code identifiers, store names, prompt rules, and UI copy that refers to the secretary *role* (e.g. `useSecretaryFramesStore`, "back to the secretary") — renaming the persona is a separate behavioral change, out of scope.
- Plan slugs, archived plans, `.devin/rules` path references that name real dirs.

## Judgment calls
- `blue-sms`, `blue-telegram` client docstrings/READMEs say "leg of Blue Secretary" → "leg of Blue Director".
- `port-keeper` settings comment/template mentioning the stack name → update prose, keep the actual keeper group strings.
- When a string mixes product name and identifier (e.g. `ssh://git@…/blue-secretary.git` examples), update only if it is documentation of the *new* repo; leave operational examples pointing at real infra alone or annotate.

## Verification
- `git grep -n "Blue Secretary\|blue-secretary"` — every remaining hit must be justifiable as a machine identifier (path, keeper name, env var, config key, package name) or the secretary persona.
- `.venv/bin/python -m unittest discover -s tests` (or the repo's standard test gate) plus `blueclient` lint/typecheck if touched.
- `bash -n` on edited shell scripts; update `docs/README.md` index if doc titles change (AGENTS.md §8).

## Deliverable
One branch on `blue-director` with the rename commit(s), English artifacts, conventional commit message. No GitHub push — publishing stays manual.
