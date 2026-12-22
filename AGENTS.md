# Project Directives & Guidelines

## 1. Zero Modal Dialogs (`window.alert`, `window.confirm`, `window.prompt`)
- **STRICT DIRECTIVE**: Never use `window.alert()`, `window.confirm()`, or `window.prompt()` anywhere in the project.
- **Reason**: The application runs inside sandboxed iframe containers where browser modal dialogs are blocked, silenced, or throw security errors.
- **Alternative**: Always use in-app, non-blocking UI patterns:
  - Two-step inline button confirmations (e.g. click to ask "Confirm?", second click to execute).
  - Toast banners, inline warning labels, or custom HTML/Tailwind modals.
  - Non-destructive actions backed by Undo/Redo mechanisms.

## 2. Icon-First Design Philosophy
- **Iconography Priority**: In toolbars, headers, quick-action buttons, and dense controls, use pure icons (`lucide-react`) with proportional dimensions (`w-3.5 h-3.5` to `w-4 h-4`) without attached static text that consumes unnecessary horizontal width.
- **Subtle Micro-Indicators**: To display numeric or boolean states (e.g. element count, radii), prefer microscopic badges or status dots (`dot indicator`) visually integrated into the icon, or delegate them to a tooltip/floating menu.
- **Consistency and Readability**: Every icon must have high optical contrast against the background, a microinteraction on hover (`hover:text-... hover:bg-...`), and a crisp active state (for example, amber, indigo, or sky tones depending on the editing context).

## 3. Clean UI, No Intrusive Banners ("Anti-Clutter")
- **Zero Permanent Banner Clutter**: Do not include static instruction banners, fixed yellow/blue warning boxes, or long explanatory texts embedded within the active workflow.
- **Intuitive Affordance**: The interface should be self-explanatory through interactive states (dynamic cursors, selection highlights, drag outlines, and smooth transition animations).
- **Non-Intrusive Notifications**: Any warning or temporary feedback should be delivered via ephemeral toasts in a corner or transient micro-labels that disappear automatically.

## 4. Context on Demand: Hover Tooltips
- **On-Demand Information**: Every button or icon control must include its full description, keyboard shortcut, and functionality via the native `title` attribute or accessible floating tooltips on hover.
- **Tooltip Format**: Keep the structure concise: `Action Name (Shortcut) - Brief functional purpose` (e.g. `Undo (Ctrl+Z) - Reverts the last adjustment to the skeleton`).

## 5. Immersive Workspace ("Viewport-First / DCC Workflow")
- **Viewport Maximization**: The visual canvas / working stage should occupy as much screen space as possible, emulating professional animation and design tools (Blender, Spine, After Effects, Figma).
- **Floating and Collapsible Controls**:
  - Toolbars should be peripheral, thin, and compact.
  - Heavy inspectors should live in collapsible side drawers (flyouts/drawers) or dropdown menus that open only when the user requests them.
- **Contextual Interaction and Right-Click Menus (`ContextMenu`)**:
  - Favor context menus on right-click over the canvas or selected elements for direct operations (re-parenting, duplicate, pin bone, add inverse kinematics, delete).
  - Reduce dependence on fixed on-screen buttons for actions that can be performed naturally at the cursor's focal point.



## 6. Deployment Modes
- **Canonical vocabulary** (`docs/operations/deployment-modes.md`): `host-single` (host processes, one uid — `--single-user`, the Linux default), `host-multi` (host processes, isolated OS accounts + sudoers), `docker-multi` (per-service containers — `runtime: docker`), `docker-single` (fat-container testbed — `docs/operations/docker-single-testbed.md`).
- `blue` (`scripts/blue`) is the user-facing front door — one flag surface (`--mode`, `--users`, `--dev`, `-e`) that routes to `bdocker`, `docker/release/stack.sh` (`--mode release`), the `scripts/e2e/` lanes (`blue test`) and `bdocker env` (`blue env`); any unrecognized command forwards verbatim to `bsec` (`blue user add`, `blue gitserver up`; `blue bsec …` is the explicit hatch — `init` is a blue verb). The routing matrix lives in `docs/operations/deployment-modes.md`.
- `bdocker -e <env>` is the single env launcher — `bdockerlib/modes.py` resolves the mode from `env_mode` + `runtime:` keys once; `bdirector` is a compat alias, `bdev` a deprecated alias for `blue env`, `blauncher` the delegated host engine.
- When touching blauncher / bdocker / `bsec` / the config schema, name the modes the change affects and the smoke lanes run (the doc's testability matrix maps modes to lanes).
- Flags and config keys are not renamed for the vocabulary (`--single-user`, `runtime: docker` stay) — mode names live in prose, comments and help text. Where an internal term persists (broker "legacy mode" = no `agent_users`), a comment maps it to `host-single` once.

## 8. Keep the Documentation Hierarchy in Sync
- `docs/README.md` is the canonical documentation index and ownership guide — it maps every subsystem to its feature doc and its reference/operations doc.
- When a change affects a subsystem, update that subsystem's file under `docs/project-features/` (e.g. voice work → `voice-and-stt.md`, dispatch work → `agent-orchestration.md`).
- Update `docs/project-features-desc.md` only when adding/removing a major capability or changing the high-level architecture — it stays a concise index.
- Update the owning `docs/reference/` or `docs/operations/` document when protocol, format or operational behavior changes.
- Update `docs/config.example.yaml` / `docs/agent_config.example.yaml` when config keys change (§12).
- Every plan states its documentation impact before implementation; plans with no documentation impact say so explicitly.
- Never duplicate detailed content between feature docs and deep-dive docs: summarize in the feature doc and link to the canonical detail.

## 9. `docs/plans/` Is Ephemeral — Never Reference It
- `docs/plans/` holds temporary working plans that may be deleted at any time.
- Do NOT reference files under `docs/plans/` from permanent artifacts: source code, docstrings, `AGENTS.md`, `README.md`, `docs/*.md`, or config comments — such links go stale.
- If a plan's content needs to be referenced long-term, graduate it into a proper doc under `docs/` (e.g. `docs/<topic>.md`) and point references there.
- Files that must persist as examples/templates belong directly in `docs/` (e.g. `docs/agent_config.example.yaml`).

## 10. E2E Tests (Playwright)
- **Unified entry**: `blue test fast|live|leg|live-env|reset` routes to the right lane by `--mode` (`scripts/e2e/*` stay the owners — see the matrix in `docs/operations/deployment-modes.md`).
- **Runner**: `scripts/e2e/e2e.sh` — idempotent setup (`npm install`, `playwright install chromium`) + run. `./scripts/e2e/e2e.sh --fast` runs only `@fast`-tagged specs; `./scripts/e2e/e2e.sh chat` filters spec files by name; `./scripts/e2e/e2e.sh -- <args>` passes raw `playwright test` args (`--ui`, `-g`, `--debug`…). From `blueclient/`, `npm run test:e2e` / `test:e2e:fast` do the same minus the setup.
- **Stack under test**: the real agent server + a `blue-agent serve` secagent sidecar hosting the deterministic **echo** ACP agent (`echo-acp` — verbatim replies, `!sleep N` holds a turn) + the real vite dev server, spawned by Playwright `webServer` (`e2e/agent.sh` seeds `agent.secretary.{agent:echo,url}` in the throwaway home). No voice server needed; `/voice/*` is faked per-test via `page.route` when a spec needs it.
- **Ports**: Port Keeper `blue-director/test/*` roles (`blue-director` agent, `blue-web-client` vite, `voice-server` reserved) — stable, never colliding with the dev/beta screen stacks. `e2e/stack.ts` resolves them; anything test-side needing a port imports it, never hardcodes.
- **State**: per-run throwaway secretary home under `$TMPDIR` (server gets `--home` + `HOME` redirected, so user-level `~/.config/blue-director` can't leak in); wiped by `e2e/agent.sh` before the server boots (Playwright starts `webServer` before `globalSetup`), removed by `global-teardown.ts`. Tests run serially (`workers: 1`) against the shared conversation.
- **Bus injection**: the `bus` fixture (`e2e/bus.ts`) is a WS client hello'd as `client: "voice"` — it can `emit` arbitrary bus events and `prompt` with a declared `source` (the forwarded-take path). Prefer it over a second backend for streaming/control/timing cases.
- **Selectors**: use the app's `title`/`placeholder` hooks (helpers in `e2e/helpers.ts`) — add `data-testid` only where no stable hook exists.
- New specs go in `e2e/specs/*.spec.ts`; tag cheap smoke tests `@fast` so `--fast` stays a quick gate.
- **docker-single lane** (not Playwright): `docker/docker-single/stack.sh` boots the host-single stack inside one fat ubuntu:24.04 container (`up` → `smoke` → `down`) — driven by `bdocker -e <env>` on `agent.env_mode: docker-single` envs, or by `scripts/e2e/e2e-docker-single.sh`, the pinned `leg` lane. The smoke gate is director `/health` + the published web client + one echo turn (+ the gitserver-lane ssh banner). Needs a host-side docker daemon (`--context` selects one) — dockerized workers can't run it. Details: `docs/operations/docker-single-testbed.md`.
- **Release image lane** (manual, never CI): `scripts/e2e/release-e2e.sh fast|live` boots a throwaway `docker/release` container on mktemp state dirs and proves the deployment end-to-end (auth → `__cmd:` tool calls → project_create → echo-worker dispatch → ssh clone → `docker restart` resilience). Run `fast` when touching release/deploy code; `live` needs real keys (`.env.release-e2e`, gitignored). Details: `docs/operations/release-image.md` §E2E testing. **Dev loop** (no image rebuilds): `docker/release/stack.sh dev` mounts the checkout at `/opt/blue` (toolchain cache volumes, throwaway state); iterate with `dev-sync <deps|web|tools|provision|all>` + `blue-launch -r <svc>` and gate with `release-e2e.sh --dev fast` — real `build && up && smoke` only as final validation (`docs/operations/release-image.md` §Dev mode).
- **Release manager lane** (not Playwright): `scripts/e2e/release-manager-e2e.sh` — `curl | bash`s `docker/release/blue.sh`→`blue` from a local HTTP server into a temp HOME and asserts the whole manager lifecycle (install → self-install on PATH → converge/`--dir`/`--env` recreate → `BLUE_IMAGE_URL` tarball update → down → `space`/`freespace`/`uninstall`) against the toy image in `scripts/e2e/release-manager/` (`blue-setup` there is a mock). Needs a host-side docker daemon + python3.
- **Live envs**: `blueclient/e2e-live/` + `scripts/e2e/e2e-live.sh <env>` (dev default) run a separate Playwright config (`playwright.live.config.ts`) against an *already-running* env — real client/director/auth gate, resolved via `pkeeper get` (never `register`), no `webServer`/`globalSetup`. The runner pre-flights the ports and errors when the env is down. Human auth seeds `localStorage['blueclient.auth']` from `~/.config/blue-director/e2e-auth.json` (`{"user","h1","password"}` — `E2E_AUTH_FILE` overrides; contract in `docs/operations/dev-as-secretary.md`). Specs are read-only-ish: the only write is one prompt. `dev_e2e` (`bdirector -dev_e2e`) is the resettable disposable twin — `scripts/e2e/e2e-env-reset.sh dev_e2e` kills it, wipes home + docker volumes (keeping keeper ports and the `e2e` gitserver repo), and relaunches; `@reset`-tagged specs (`fresh-boot`, `fixture-boot`) pair with its `fresh`/`fixture` reset profiles and are not `@fast`.

## 11. Python and Installer Verification
- After `uv sync`, run root Python tests with `.venv/bin/python -m unittest discover -s tests`.
- `.venv/bin/python -m unittest tests.test_linux_install` exercises installer reruns, single-user configuration, prerequisite consent and Android setup using disposable homes and fake external commands; it does not install OS packages or SDKs.
- Cross-platform dependency planning: `uv sync --dry-run --locked --python-platform x86_64-unknown-linux-gnu`. This is not a substitute for running the application on Linux.
- Check shell syntax with `bash -n scripts/install scripts/bdirector scripts/bdev scripts/setup/setup_linux_dev_env.sh scripts/setup/setup_wake_schedule.sh scripts/e2e/e2e-env-reset.sh scripts/e2e/release-e2e.sh scripts/e2e/release-manager-e2e.sh scripts/e2e/release-manager/image/entrypoint.sh scripts/e2e/release-manager/mock/blue-setup scripts/e2e/setup-e2e-env-keeper.sh blue-smart/scripts/setup_linux_dev_env.sh blue-smart/scripts/setup_macos_dev_env.sh blue-smart/scripts/e2e_android.sh docker/lane-env.sh docker/release/entrypoint.sh docker/release/blue docker/release/blue.sh docker/release/provision.sh docker/release/launch.sh docker/release/setup.sh docker/release/stack.sh` (and `python3 -m py_compile scripts/blue`).

## 12. Keep `docs/*config.example.yaml` in Sync
- `docs/config.example.yaml` (voice server / shared `config.yaml`) and `docs/agent_config.example.yaml` (secretary `agent_config.yaml`, merged on top) are the canonical config references — new or changed config keys must be reflected there in the same change.
- `bsec init` seeds `agent_config.yaml` from the example, so a stale example ships straight to real installs; `config.example.yaml` is copied by hand.

## 13. Blue Smart (Android) — Test Before Done, Deploy Only the Dev App
- For changes in `blue-smart/`, run `cd blue-smart && ./gradlew testDevDebugUnitTest` before calling the work done.
- UI/service changes: also run `blue-smart/scripts/e2e_android.sh --fast` (instrumented tests on the local `blue-smart-test` emulator against an echo secretary; set up once with `blue-smart/scripts/setup_macos_dev_env.sh --with-emulator`).
- To install on the user's phone, use `blue-smart/scripts/deploy_remote.sh` (it runs the tests and only installs if they pass). It installs only the dev variant (`com.bluesmart.recorder.dev`) — never install the stable `com.bluesmart.recorder` app.
- If the ADB connect fails (no target, unreachable, unauthorized — phone not set up), report it to the user once instead of retrying in a loop. `--skip-install` still validates tests + build.
- Emulator boot timing out? The AVD's saved snapshot can break — wipe `~/.android/avd/blue-smart-test.avd/snapshots/` and retry. `./gradlew` needs `JAVA_HOME` set (e.g. `/opt/homebrew/opt/openjdk@21`) when no JDK is OS-registered. Details: `docs/project-features/testing-and-development.md` §Android troubleshooting.
