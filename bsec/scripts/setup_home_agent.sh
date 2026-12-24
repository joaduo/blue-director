#!/bin/bash
# setup_home_agent — home provisioning for a regular agent user.
#
# Runs as ROOT under `bsec user add` / `bsec user setup` (interactive
# sudo) — the only path allowed to write inside the agent's private
# home. Idempotent; SETUP_PHASE=create|update is informational.
#
# Env contract (set by bsec):
#   AGENT_USER, AGENT_HOME, USER_TYPE=agent, SETUP_PHASE, CALLER
#   AGENT_GROUP (default: blueagents)
set -euo pipefail

: "${AGENT_USER:?}" "${AGENT_HOME:?}" "${CALLER:?}"
AGENT_GROUP="${AGENT_GROUP:-blueagents}"

# ~/projects — orchestrator clones/dispatches land here; owner=agent,
# group=blueagents, setgid so children inherit the group.
install -d -o "$AGENT_USER" -g "$AGENT_GROUP" -m 2770 "$AGENT_HOME/projects"

# ~/.gitconfig — the agent commits as itself.
if [ ! -f "$AGENT_HOME/.gitconfig" ]; then
    cat > "$AGENT_HOME/.gitconfig" <<EOF
[user]
	name = $AGENT_USER
	email = $AGENT_USER@local
[init]
	defaultBranch = main
EOF
    chown "$AGENT_USER":"$AGENT_GROUP" "$AGENT_HOME/.gitconfig"
    chmod 644 "$AGENT_HOME/.gitconfig"
fi

# ~/.config + ~/.local/bin — private tooling space (dotfiles, the
# pkeeper shim for secretary users, the git-branch-* tools below).
install -d -o "$AGENT_USER" -g "$AGENT_GROUP" -m 755 \
    "$AGENT_HOME/.config" "$AGENT_HOME/.local" "$AGENT_HOME/.local/bin"

# ~/.zshenv + ~/.bashrc — PATH backstops for shells that don't inherit
# the libexec wrapper env. zsh reads .zshenv for EVERY invocation
# (login, interactive, `zsh -c`); bash reads .bashrc for interactive
# non-login shells. Non-interactive shells get the wrapper's exported
# PATH instead. Created only when absent — agent-owned files.
for rc in .zshenv .bashrc; do
    if [ ! -f "$AGENT_HOME/$rc" ]; then
        cat > "$AGENT_HOME/$rc" <<'EOF'
# Seeded by bsec setup_home_agent — ~/.local/bin + Homebrew toolchain
# on PATH (non-login shells never see /etc/paths.d).
for d in /usr/local/bin /opt/homebrew/sbin /opt/homebrew/bin "$HOME/.local/bin"; do
    [ -d "$d" ] && case ":$PATH:" in *":$d:"*) ;; *) PATH="$d:$PATH" ;; esac
done
export PATH
EOF
        chown "$AGENT_USER":"$AGENT_GROUP" "$AGENT_HOME/$rc"
        chmod 644 "$AGENT_HOME/$rc"
    fi
done

# Shared pnpm store — one copy of every package on the machine,
# hard-linked into each project's node_modules (same-volume
# requirement: /Users + /usr/local share the system APFS volume).
# root:blueagents 2775 — agent users write via the group, setgid keeps
# new dirs grouped, and store files land read-only after write so
# sharing across users is safe.
PNPM_STORE_DIR="${PNPM_STORE_DIR:-/usr/local/share/blue-agent/pnpm-store}"
install -d -o root -g "$AGENT_GROUP" -m 2775 "$PNPM_STORE_DIR"

# ~/.config/pnpm/rc — point the agent's pnpm at the shared store.
install -d -o "$AGENT_USER" -g "$AGENT_GROUP" -m 755 \
    "$AGENT_HOME/.config/pnpm"
PNPM_RC="$AGENT_HOME/.config/pnpm/rc"
if [ ! -f "$PNPM_RC" ]; then
    printf 'store-dir=%s\n' "$PNPM_STORE_DIR" > "$PNPM_RC"
elif ! grep -q '^store-dir=' "$PNPM_RC"; then
    printf 'store-dir=%s\n' "$PNPM_STORE_DIR" >> "$PNPM_RC"
fi
chown "$AGENT_USER":"$AGENT_GROUP" "$PNPM_RC"
chmod 644 "$PNPM_RC"

# blue-utils git subcommands → ~/.local/bin. Copies, not links (they
# must survive checkout moves) — mirrors scripts/install
# step_git_tools. BLUE_UTILS_DIR overrides the repo-relative blue-utils
# root; an absent dir means a non-monorepo bsec / custom
# user_setup_scripts deployment — warn + skip. Copy errors hard-fail
# under set -e.
BLUE_UTILS_DIR="${BLUE_UTILS_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/blue-utils}"
GIT_TOOLS_DIR="$BLUE_UTILS_DIR/scripts"
if [ -d "$GIT_TOOLS_DIR" ]; then
    shopt -s nullglob
    git_tools=0
    for f in "$GIT_TOOLS_DIR"/git-*; do
        [ -f "$f" ] && [ -x "$f" ] || continue
        install -m 755 -o "$AGENT_USER" -g "$AGENT_GROUP" \
            "$f" "$AGENT_HOME/.local/bin/$(basename "$f")"
        git_tools=$((git_tools + 1))
    done
    [ "$git_tools" -gt 0 ] \
        || echo "setup_home_agent[$AGENT_USER]: WARN no executable git-* in $GIT_TOOLS_DIR" >&2
else
    echo "setup_home_agent[$AGENT_USER]: WARN $GIT_TOOLS_DIR missing — skipping git-* install" >&2
fi

echo "setup_home_agent[$AGENT_USER]: OK (phase=${SETUP_PHASE:-create})"
