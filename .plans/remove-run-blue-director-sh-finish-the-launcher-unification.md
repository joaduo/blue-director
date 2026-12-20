<!-- project: blue-director -->

# Remove run_blue_director.sh — finish the launcher unification

Status: completed (2026-12-20)

## Goal

Finish what the blauncher/bdocker unification started: delete the
frozen bash launcher `scripts/run_blue_director.sh` (3115 lines) and
its dedicated test suite, and remove every remaining fallback path
that can still exec it. After this, the ONLY launch paths are the
Python ones: `bdocker`/`bdockerlib` (env lifecycle + mode routing),
`blauncher`/`blauncherlib` (host window engine), `bsec` (provisioning).

## Current state (verified)

- `bdirector` is already a pure compat alias → `bdocker`
  (`scripts/bdirector` forwards legacy spellings). There is no
  `vdirector`/`vdocker` — the Python pieces are `bdocker` and
  `blauncher`. The "one Python version" half of the unification IS
  done.
- `run_blue_director.sh` is marked FROZEN but still load-bearing in
  a few places:
  - **Real fallbacks**: `scripts/bdev:151-153` and
    `scripts/e2e/e2e-env-reset.sh:119-121` do
    `LAUNCHER=blauncher; [[ -x $LAUNCHER ]] || LAUNCHER=run_blue_director.sh`.
    If blauncher is missing they silently downgrade to bash.
  - **Tests that exercise it directly**:
    `tests/test_run_blue_director.py` (1334 lines, dedicated suite),
    `tests/test_secagent_docker.py:887+` literally sources the script
    and tests its docker plumbing functions, `tests/test_bdocker.py`
    and `tests/test_linux_install.py` have assertions naming it.
  - **~40 comment/doc references** across bsec, blue-agent/bagent,
    port-keeper, blueclient configs, docs/, AGENTS.md §11's `bash -n`
    list.
- RISK: `test_secagent_docker.py` sourcing the bash script suggests
  some docker-plumbing helpers may still live ONLY in
  run_blue_director.sh. Before deleting, audit which functions it
  sources and confirm `bdockerlib`/`blauncherlib` cover them — port
  anything missing first.

## Work

1. [x] **Audit** — every bash-exercised function has a blauncherlib
   equivalent (`docker.py` detect/bringup, `ops.py` svc_restart/
   svc_start/restart_service, `builders.py` build_cmd*). No gaps to port.
2. [x] **Remove fallbacks** — `bdev` and `e2e-env-reset.sh` now
   `die "launcher missing"` instead of downgrading to bash;
   `bdockerlib/paths.py::host_launcher` returns blauncher
   unconditionally; `hostenv.py` profile check drops the bash probe.
3. [x] **Delete** `scripts/run_blue_director.sh`.
   `tests/test_run_blue_director.py` renamed → `test_blauncher.py`
   (its ~1100 lines were the *blauncher* unit suite — deleting them
   would have dropped all launcher coverage): parity harness removed,
   `LauncherMappingTest` deleted from `test_secagent_docker.py`, its
   coverage ported into `TestDockerPlumbing` (9 tests). Dead
   assertions updated in `test_bdocker.py` (`is_legacy`→`is_launcher`,
   fake execs) and `test_linux_install.py` (usage + flag-rejection
   tests now exec the real `blauncher`).
4. [x] **Comment/doc sweep** — all references updated (bsec cli/
   telegramclient/smsclient, bagent, port-keeper shim + settings,
   blueclient e2e configs, install, setup scripts, e2e scripts,
   blauncher README/shim/lib, bdockerlib, docs, AGENTS.md §6+§11).
   Two intentional historical notes kept (marked "retired").
5. [x] **Verify** — unittest suite green (2068 tests; 10 pre-existing
   env failures in test_install_docker — git safe.directory + docker
   platform, same on clean tree); `bash -n` list updated;
   `bdocker -e dev -S` works; `bdev status` → "no env for this
   worktree"; e2e-env-reset usage path OK; `install --check` clean;
   grep gate: 0 unmarked references.

## Out of scope

- `bdirector` alias stays (it is the compat surface, not dead code).
- `blauncher`/`bdocker`/`bsec` stay — they ARE the unified Python
  layer.
- The unified `blue` command plan (separate draft) builds on this
  cleanup; order doesn't matter much but doing this first shrinks the
  surface the shim has to reason about.

## Files

- DELETE `scripts/run_blue_director.sh`, `tests/test_run_blue_director.py`
- `scripts/bdev`, `scripts/e2e/e2e-env-reset.sh` — drop fallbacks
- `tests/test_secagent_docker.py`, `tests/test_bdocker.py`,
  `tests/test_linux_install.py`, `tests/docker/run-installer-tests.sh`
- comments: `bsec/{cli,telegramclient,smsclient}.py`,
  `blue-agent/scripts/bagent`, `port-keeper/scripts/run_port_keeper_server.sh`,
  `port-keeper/src/port_keeper/settings.py`, `bluedirector/version.py`,
  `blueclient/{vite.config.ts,playwright.live.config.ts,e2e/agent.sh,e2e-live/stack.ts}`
- docs sweep + `AGENTS.md`

## Verification

- `.venv/bin/python -m unittest discover -s tests` green.
- No `run_blue_director` references remain except intentional
  historical notes (grep gate).
- `bdocker -e dev -S`, `bdev status`, e2e reset path exercised once.

