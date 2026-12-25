<!-- project: blue-director -->

# sync CI repo + wire blue-host-single secrets on xenia14

Status: completed

# Sync the CI repo and make blue-host-single functional on xenia14

# Goal

Two halves, one dispatch:

1. Push the current `main` of blue-director to the private CI repo `github.com/blue-director-ci/blue-director` so it mirrors the canonical source.
2. On xenia14, make the `blue-host-single` user fully functional: inject credentials from the xpg source of truth into its `local.env`, configure git auth for the private repo, and repoint its existing clone (currently tracking the PUBLIC `github.com/joaduo/blue-director`) to the CI repo so it pulls the latest code.

# Access

- Local repo work happens in this project's agent checkout (`/Users/xpg/projects/blue-director`).
- Remote work on xenia14: read `/Users/xpg/projects/agent-rules-and-skills/xpg/xenia14-ubuntu.md` for SSH access (`xpg@xenia14.tigon-arcturus.ts.net`, passwordless `sudo -n`) and `/Users/xpg/projects/agent-rules-and-skills/xpg/secrets.md` for the credentials procedure (if merged; otherwise `/Users/xpg/projects/xpg-admin/.devin/rules/xpg-xenia14-ubuntu.md` for access).

# Part 1 — push main to the CI repo

- The agent already has credentials for `github.com/blue-director-ci/blue-director` (used by the unit-tests dispatch — PR #1 lives there). Add/verify a remote (e.g. `ci`) pointing at `https://github.com/blue-director-ci/blue-director.git` or the SSH form that works with the available creds.
- Push `main` (the current canonical head) to the CI repo's `main`. If the CI repo's main has diverged (e.g. the unit-tests PR merged there), reconcile first — prefer making CI main match canonical source; report if a merge/rebase decision is needed rather than forcing.
- Do NOT force-push; do NOT push to any other remote (never origin/GitHub canonical — publishing to origin is the user's job).

# Part 2 — xenia14 blue-host-single

Secrets source of truth: `/home/xpg/.config/blue-director/credentials.env` on xenia14 (xpg-only, 600) — the user has already filled `GITHUB_TOKEN`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`. NEVER print or commit values.

1. As `xpg` on xenia14, read `credentials.env` (parse KEY=VALUE, do not echo).
2. Inject into `blue-host-single`: append the needed keys to `/home/blue-host-single/.config/blue-director/local.env` (create dir/file if missing, chmod 600, owner `blue-host-single`). Include at minimum `GITHUB_TOKEN`, `GROQ_API_KEY`, `OPENROUTER_API_KEY` — the launcher sources `local.env` into service envs. Do not inject keys the user doesn't need; these three are the documented set.
3. Git auth for the private repo as `blue-host-single`: configure a credential path so `git clone/pull/push https://github.com/blue-director-ci/blue-director` works non-interactively — simplest reliable: `git config --global credential.helper store` + a `~/.git-credentials` line for `github.com` using `x-access-token:$GITHUB_TOKEN` (file 600, owner blue-host-single). Alternative acceptable: a credential helper that reads the token from `local.env`. Verify with `sudo -n -u blue-host-single git ls-remote https://github.com/blue-director-ci/blue-director` (or equivalent env).
4. Repoint the clone: in `/home/blue-host-single/blue-director`, `git remote set-url origin https://github.com/blue-director-ci/blue-director.git` (or set-url to the CI URL while keeping a `public` remote for reference if useful), then `git fetch origin` and check out/pull `main` — the clone was `--depth 1` of the public repo; if shallow causes problems, re-clone fresh from the CI repo instead.
5. Functional check: with secrets in place, run a light smoke — e.g. `bdirector -dev` up, `/health` ok, then `-k` down; or at minimum verify the env's services can read the injected keys. Don't leave the stack running.

# Constraints

- Never print secret values — not in output, files committed, or reports; refer to keys by name only.
- Do NOT touch `xpg`'s own installs or the `blue-director`/`blue-docker`/`secretary`/`worker` users beyond what's needed; scope remote changes to `blue-host-single` (+ reading `credentials.env` as xpg).
- No sudo for `blue-host-single`; xpg does privileged setup via `sudo -n` only if required.
- No commits needed in the blue-director repo for this task — remote/config work only. If a repo change turns out necessary, commit on a branch and report, don't merge.
- Do NOT reboot xenia14; use nohup/tmux for long remote work.

# Done when

- CI repo `main` matches canonical blue-director `main` (or divergence reported).
- `blue-host-single` has `local.env` with the three keys (600), working git auth to the CI repo, and its clone tracks the CI repo at latest main.
- A smoke check passes (or the blocker is reported precisely).

# Report

Report: CI push result (sha), exactly which keys were injected where, git-auth mechanism chosen, clone state after repoint, smoke result, and confirmation other users/installs untouched.

