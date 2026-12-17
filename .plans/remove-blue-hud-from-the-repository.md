<!-- project: blue-director -->

# Remove blue-hud from the repository

Status: done

# Remove blue-hud

`blue-hud/` is a testing-only HUD app and must not ship in the release. Remove it and every reference to it.

## Scope

- Delete the `blue-hud/` directory entirely (Vite/TS app: `index.html`, `src/`, `package.json`, `pnpm-lock.yaml`, `vite.config.ts`, `tsconfig.json`, `public/`).
- Strip mentions in `README.md` (intro diagram client list and "Where things live").
- Docs: `docs/README.md` index rows, `docs/project-features/blue-hud.md` (delete the file), `docs/project-features-desc.md`, `docs/project-features/voice-and-stt.md`, `docs/operations/bdocker.md`, `docs/operations/dev-as-secretary.md`, `docs/config.example.yaml`, `docs/agent_config.example.yaml`.
- Launchers/scripts: `scripts/bdocker/bdockerlib/{config,envs,hostenv,lifecycle,services}.py`, `scripts/blauncher/blauncherlib/{builders,ops}.py`, `scripts/blauncher/README.md`, `scripts/run_blue_director.sh`, `docker/docker-single/provision.sh`, `docker/release/provision.sh`.
- Voice code references: `bluedirector/voice/stt_app.py`, `bluedirector/voice/stt_settings.py`.
- Housekeeping: `.gitignore`, `.dockerignore`, `tests/test_bdocker.py`, `tests/test_run_blue_director.py`.
- Check for any `bluehud` (no hyphen) references and any pnpm/npm workspace or lockfile entries that include blue-hud.

## Verification

- `grep -riI "blue-hud\|bluehud"` returns nothing outside `.blue_agent/` session logs and git history.
- `bash -n` on touched shell scripts; `.venv/bin/python -m unittest discover -s tests` passes.
- bdocker/blauncher smoke paths that listed hud as a service no longer reference it.
