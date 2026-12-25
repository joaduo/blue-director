# Testing and development

Test architecture and environment conventions. The mandatory commands
live only in `AGENTS.md` §10–§13 — this document explains what the
layers are and how they fit together.

## CI: `unit_tests` workflow

`.github/workflows/unit_tests.yml` runs the unit-test lanes on GitHub
Actions for every `pull_request` and `push` to `main` (plus
`workflow_dispatch` for a manual full run). A `dorny/paths-filter`
`changes` job maps touched paths to lanes so a PR only pays for what it
touched:

- `python-root` — `uv sync --locked` + `.venv/bin/python -m unittest
  discover -s tests` on `ubuntu-latest` (`tests/docker/` excluded — it
  needs a Docker daemon); installs `libportaudio2`/`libopus0` for the
  voice modules' `sounddevice`/`opuslib` imports.
- `python-subprojects` — matrix over `blue-agent`, `port-keeper`,
  `devin-acp`, `claude-acp`, `echo-acp`, `opencode-acp`: per-package
  `uv sync --locked` + `uv run pytest` (blue-agent adds
  `--extra server` for the fastapi-dependent API tests).
- `python-clients` — `blue-sms/client` + `blue-telegram/client`: plain
  `python -m unittest discover -s tests` (stdlib + PyYAML, no uv
  project).
- `web-unit` — `blueclient`: `npm ci`, `npm run test:unit` (vitest),
  `npm run build` (`vue-tsc -b && vite build`, doubles as the
  typecheck gate).
- `android-unit` — `blue-smart`: temurin 21 + Gradle, `./gradlew
  testDevDebugUnitTest`.
- `lint` — `ruff check` over `bluedirector/`, `bsec/`, `tests/`
  (dev group only, no project install).

Not covered on CI (heavier infra): Playwright e2e, Android instrumented
tests, `tests/docker/`, live envs — run those locally per `AGENTS.md`
§10–§13.

## Python unit tests

- `tests/` — `unittest` suite run with `.venv/bin/python` after
  `uv sync`. Fakes and helpers in `tests/blue_fakes.py`,
  `tests/fixtures/`; Docker-oriented suites are opt-in
  (`BLUE_GUARD_DOCKER_TEST=1` for `docker/worker-guard`).
- `tests/test_linux_install.py` — installer regression coverage: reruns,
  single-user (`--single-user`, host-single) config/export validation,
  persona preservation, portable
  launcher defaults, x86_64/aarch64 bootstrap acceptance,
  Android-on-aarch64 rejection — all with disposable homes and fake
  external commands (no OS packages installed).
- Shell syntax gates: `bash -n` over the install/launcher/setup scripts
  (list in `AGENTS.md` §11).
- Lint: `ruff` is a dev dependency (`uv sync` installs it) —
  `.venv/bin/ruff check` covers `bluedirector/`, `bsec/` and `tests/`
  with a deliberately minimal rule set (unused imports only; see
  `[tool.ruff]` in `pyproject.toml`).

## Playwright e2e (`blueclient/e2e/`)

- `scripts/e2e/e2e.sh` — idempotent setup + run against the real agent
  server + a `blue-agent serve` secagent sidecar hosting the
  deterministic **echo** ACP agent (verbatim replies, `!sleep N` holds
  a turn) and real vite dev server, all spawned as Playwright
  `webServer`s. No voice server; `/voice/*` is faked per test via
  `page.route`.
- Ports: Port Keeper `blue-director/test/*` roles via `e2e/stack.ts` —
  never hardcoded.
- Per-run throwaway secretary home under `$TMPDIR` (`--home` + `HOME`
  redirected — user config can't leak in); serial workers against the
  shared conversation.
- `e2e/bus.ts` fixture — WS client hello'd as `client: "voice"` for
  arbitrary `emit`/`prompt` injection.
- Selectors use the app's `title`/`placeholder` hooks (`e2e/helpers.ts`);
  `@fast` tags the quick subset (`e2e.sh --fast`); spec-name filters
  (`e2e.sh chat`) and raw playwright args (`e2e.sh -- --ui`).
- Replies are deterministic through the echo ACP agent; specs that need
  timing/queueing control use `!sleep N` or the `e2e/bus.ts` fixture.

## Live e2e (`blueclient/e2e-live/`)

- `scripts/e2e/e2e-live.sh <env>` runs `playwright.live.config.ts`
  against an *already-running* env (dev default): real client/director/
  auth gate, ports resolved via `pkeeper get`, no `webServer`.
- Human auth seeds `localStorage['blueclient.auth']` from
  `~/.config/blue-director/e2e-auth.json` (`{"user","h1","password"}`,
  `E2E_AUTH_FILE` overrides) — contract in
  `docs/operations/dev-as-secretary.md`.
- `dev_e2e` (`bdocker -e dev_e2e`; the `bdirector -dev_e2e` alias) is the resettable disposable twin:
  `scripts/e2e/e2e-env-reset.sh dev_e2e` kills the stack, wipes home +
  docker volumes (keeping keeper ports and the `e2e` gitserver repo) and
  relaunches; `--profile fixture` restores a canned home;
  `@reset`-tagged specs pair with the `fresh`/`fixture` profiles.

## Docker installer testing

- `scripts/e2e/test_install_docker.sh` + `tests/docker/` — real
  installer in a disposable Ubuntu 26.04 container (Colima/Docker on
  macOS): committed-HEAD `git archive` snapshot by default,
  `--include-uncommitted` allowlist, selectable stages
  (`install,repeat,unit,build,lifecycle,e2e,android,android-build`),
  ARM64 native default and `linux/amd64` native-or-emulated, per-run
  reports under `temp/installer-docker/`; regression-mocked by
  `tests/test_install_docker.py`.
- Validation matrix: ARM64 Docker, AMD64 Docker and a real Ubuntu AMD64
  machine are separate required results — a test environment, not a
  deployment image.

## Android testing

- `cd blue-smart && ./gradlew testDevDebugUnitTest` — JVM unit tests for
  the dev variant.
- `blue-smart/scripts/e2e_android.sh` — instrumented tests on the
  `blue-smart-test` emulator (created once by
  `setup_macos_dev_env.sh --with-emulator`): headless AVD, muted audio
  streams, `e2e_agent.py` spawning the real agent server plus a
  `blue-agent serve` secagent sidecar hosting the deterministic
  **echo** ACP agent (same setup as `blueclient/e2e/agent.sh`) on the
  `blue-director/test/blue-smart-agent` keeper port behind
  `adb reverse`, `connectedDevDebugAndroidTest` pinned via
  `ANDROID_SERIAL`; `@Fast` filtered by `--fast`.
  `androidTest/.../EchoDirectivesTest.kt` exercises the echo agent's
  turn directives (`!reply`, `!sleep`, `!fail`) through the service's
  take/bus path.
- `deploy_remote.sh` runs the unit tests and only installs the dev APK
  if they pass (`docs/project-features/blue-smart.md`).
- `blue-sms/` has its own client tests + Android instrumented suite
  (`blue-sms/README.md`).

### Android troubleshooting

- **Emulator boot hangs until the 300s timeout**: the `blue-smart-test`
  AVD's saved `default_boot` snapshot can go stale — restoring it hangs
  the guest before adb comes up. Wipe
  `~/.android/avd/blue-smart-test.avd/snapshots/` and rerun; the next
  boot is cold (~75s) and saves a fresh snapshot.
- **`./gradlew` cannot find Java**: `e2e_android.sh` auto-detects
  `JAVA_HOME` (`java_home`, then Homebrew openjdk), but direct Gradle
  invocations do not. On machines where no JDK is registered with the
  OS, export `JAVA_HOME=/opt/homebrew/opt/openjdk@21` (or any JDK 17/21
  home) before running `./gradlew`.

## Conventions

- Test port ranges stay outside the allocatable keeper range
  (port-keeper tests use 38000/39000).
- Disposable Docker tests are opt-in via env flags, never on by default.
- E2E specs assert behavior through the real UI — selectors are stable
  app hooks, not presentation classes.
