<!-- project: blue-director -->

# Installer fine-tune: optional agents, optional Tailscale, pull-and-run UX

**Status: completed**

Follow-up to the installable Docker image plan. Assumes the fat-container image exists (director, secagent, workers, Port Keeper, gitserver, Blue Client, Groq STT). This plan polishes the first-run experience.

## Decisions already made
- **Agents are optional, one by one** — the setup script asks which agents the user wants (today: Devin, Claude; designed to grow: OpenAI Codex and any future ACP-compatible CLIs). Only chosen agents get their auth flow run.
- **Tailscale is optional** — it only makes sense for reaching Blue Director outside the local machine; the setup offers it as a yes/no step, skipped by default.
- **Secrets still land in the Port Keeper vault** — nothing in env vars, image layers, or compose files.

## UX goal
Assume the user already has Docker. The whole install should be one or two commands:

```bash
docker pull ghcr.io/<owner>/blue-director:<tag>
docker run ... blue-director            # boots the stack
docker exec -it <container> blue-director setup   # interactive setup script
```

(The exact `docker run` flags — volumes for state + gitserver repos, port publishes, `/dev/net/tun` only when Tailscale is wanted — must be documented and ideally wrapped so the run command is copy-paste simple.)

## Work items
1. **Setup script as a menu** — interactive checklist: which agents to configure (multi-select), Tailscale y/n, Groq key for STT y/n. Each selected agent runs only its own auth flow.
2. **Guided auth flows** — prefer the vendor's own login UX over blind paste: Claude already offers `claude setup-token` (prints an auth URL, user pastes back the token). For Devin use `devin auth login --force-manual-token-flow` — the headless path made for remote/SSH: it prints an auth URL, the user authorizes on the host browser and pastes the code back; then harvest `~/.local/share/devin/credentials.toml` and write the token into the vault as `DEVIN_API_KEY` (paste-token stays as fallback). Verify both flows end-to-end inside the container.
3. **Agent registry** — structure the setup so adding a new ACP agent CLI is a small, documented addition (name, install check, auth command, vault target).
4. **Tailscale gating** — tailscale installed in-image but only joined when selected; document the `--device /dev/net/tun` (or `--cap-add NET_ADMIN` + tun) requirement in the run instructions.
5. **Run-command ergonomics** — a documented one-liner `docker run` (or a tiny `install.sh` fetch-and-run wrapper *only if* it stays two commands total) with named volumes for state and git repos.
6. **Docs** — quickstart rewritten around the menu setup; agent/Tailscale optionality called out.

## Out of scope
- Bootstrapping Docker itself on a clean Linux host (a fuller installer script can come later).
- Web-wizard setup inside Blue Client.
- New agent implementations themselves — this plan only makes the setup menu extensible.
