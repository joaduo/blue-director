<!-- project: blue-director -->

# Release setup: whiptail TUI (default) + `--legacy` line mode

**Status: completed**

`blue-setup` inside the release image is today a linear bash checklist (`docker/release/setup.sh`). Give it a Debian-installer-style text UI as the default, keeping the current flow behind `--legacy`.

## Approach

- New TUI built on **whiptail** (the newt/dialog toolkit Debian's installer uses) — add `whiptail` to the apt list in `docker/release/Dockerfile`. Fallback to `--legacy` behavior automatically when whiptail is missing or there's no TTY (keeps `--dry-run`, `--only`, `--check`, piped runs and the e2e mock working).
- `blue-setup` flag surface: default = TUI; `--legacy` = current checklist verbatim; existing `--only`/`--dry-run`/`--check` keep working in both modes.

## TUI design

- Main menu mirroring the current step list (vault/secrets, gitserver ssh, tailscale, agent pick, sudo, plus the existing check/report entries), each row showing its current state like `check_row` does today.
- Selecting a step runs that step's existing logic — refactor `step_*` functions so both UIs share them (no duplicated logic).
- Steps that need a real CLI drop out of the TUI to a shell moment and return: **Devin/agent auth** (`devin auth login`-style flows) and **Tailscale** (`tailscale up` prints an auth URL — run it, show instructions, resume the menu after).
- **Per-step results**: after a step completes, show its outcome in the menu/status (e.g. "Devin: done", "Tailscale: published", "client password: set") so the user can see what they configured — today steps print once and scroll away.
- **Exit summary + restart warning**: on quit, show what changed this run and which services will be restarted because of it (e.g. the client window for allow-host changes, director/voice for origin changes — coordinate with the in-flight tailscale-origin plan), warn before restarting, then restart the affected windows (`blue-launch -r`) and print the final URLs (see below).
- Final screen prints the access URLs: the Tailscale URL when published (name + `https://<host>:<ts-port>`), plus the localhost publish URL — both, so the user can pick. With no Tailscale, localhost only.

## Tailscale machine name

- Suggest `blue-director` as the default hostname, editable in a whiptail input before joining — `tailscale up --hostname=<name>` (one flag; the name must be unique in the tailnet).
- The name field is offered **only before join**: when `tailscale status` already shows a logged-in node, display the current name read-only — no rename flow (renaming a joined node is `tailscale set --hostname`, out of scope; a note can mention it).

## New `blue` manager commands (`docker/release/blue`)

- `blue url` — print **both** access URLs whenever they exist: the Tailscale one (`https://<host>:<ts-port>`) when published, plus `http://localhost:<publish>/`; localhost only when there's no tailnet publish.
- `blue open` — open the browser at the **localhost** URL by default; `blue open tailscale` (alias `--tailscale`) opens the tailnet URL instead (error clearly when no tailnet publish exists). Host-side `open` (macOS) / `xdg-open` (Linux), no-op with a clear message when neither exists. Both `url` and `open` **always print both URLs first** so the user sees every endpoint regardless of which one opens.
- Resolving the Tailscale URL from the host: the `blue` script already drives `docker exec $NAME …` — derive it inside the container via `tailscale serve status` (or `status --json` Self.DNSName + the persisted `RELEASE_TS_PORT` lane value), same derivation `blauncher`'s `ts_client_host()`/`ts_url()` use. Missing tailscale/serve config → fall back to localhost.
- Update the header help block and the `docs/operations/release-image.md` command reference.

## Files

- `docker/release/setup.sh` — arg parsing (`--legacy`), TUI menu loop, shared step dispatch, per-step results, exit summary/restart warning; keep `cmd_check`/`--check` untouched.
- `docker/release/blue` — `url` and `open` commands + help text.
- `docker/release/Dockerfile` — add `whiptail` to the apt install line.
- `scripts/e2e/release-manager/mock/blue-setup` — mirror the flag surface if the mock emulates setup (check what it stubs).
- Docs: `docs/operations/release-image.md` (setup section + new commands), `docs/operations/deployment-modes.md` if it mentions the setup flow.

## Verification

- `bash -n` on `setup.sh`/`blue`; extend the lane-env/setup tests for `--legacy` parsing, the no-TTY/whiptail-missing fallback, and `blue url`/`blue open` URL selection (mock `docker exec` output for the tailscale cases).
- Manual: `docker/release/stack.sh dev` boot → `docker exec -it <c> blue-setup` walks the TUI; `--legacy` reproduces today's checklist; `--check` unchanged; `blue url`/`blue open` against the dev container with and without a tailnet.
- `scripts/e2e/release-e2e.sh --dev fast` as the release-lane gate.
