#!/bin/bash
# setup_home_secretary — home provisioning for a secretary agent user.
#
# Runs as ROOT under `bsec user add --is-secretary` / `bsec user setup`
# — the only path allowed to write inside the agent's private home.
# Everything setup_home_agent.sh does, plus: the home repo clone under
# ~/projects, the group-shared permission model, the port-keeper seed
# config and the agent-side pkeeper shim.
#
# Env contract (set by bsec):
#   AGENT_USER, AGENT_HOME, USER_TYPE=secretary, SETUP_PHASE, CALLER
#   PROJECT_PATH, PROJECT_NAME, REPO_SOURCE, BRANCH
#   AGENT_GROUP (default: blueagents), PKEEPER_PORT (default: 3000)
set -euo pipefail

: "${AGENT_USER:?}" "${AGENT_HOME:?}" "${CALLER:?}"
: "${PROJECT_PATH:?}" "${PROJECT_NAME:?}" "${REPO_SOURCE:?}"
AGENT_GROUP="${AGENT_GROUP:-blueagents}"
PKEEPER_PORT="${PKEEPER_PORT:-3000}"
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Anchor in a neutral dir: the inherited cwd can be a private dir the
# sudo -u "$CALLER" commands below can't getcwd from — git calls
# getcwd unconditionally and dies before doing any work.
cd /tmp

# -- 1. shared agent-home provisioning -----------------------------------------
AGENT_USER="$AGENT_USER" AGENT_HOME="$AGENT_HOME" USER_TYPE=agent \
    SETUP_PHASE="${SETUP_PHASE:-create}" CALLER="$CALLER" \
    AGENT_GROUP="$AGENT_GROUP" \
    bash "$SELF_DIR/setup_home_agent.sh"

# -- 2. home clone — caller-owned, group-shared ---------------------------------
# The agent must never push into the caller's tree, so the live
# workspace is a clone of the caller-side origin repo (REPO_SOURCE).
if [ ! -d "$PROJECT_PATH/.git" ]; then
    [ ! -e "$PROJECT_PATH" ] || {
        echo "setup_home_secretary: $PROJECT_PATH exists but is not a git checkout" >&2
        exit 1
    }
    if [ -n "${BRANCH:-}" ]; then
        sudo -u "$CALLER" git clone --no-hardlinks -b "$BRANCH" \
            "$REPO_SOURCE" "$PROJECT_PATH"
    else
        sudo -u "$CALLER" git clone --no-hardlinks \
            "$REPO_SOURCE" "$PROJECT_PATH"
    fi
else
    # Update phase: refresh remotes, never re-clone (live workspace).
    sudo -u "$CALLER" git -C "$PROJECT_PATH" fetch --quiet 2>/dev/null || true
fi

# -- 3. permission model (mirrors setup_secretary_project.sh) -------------------
# Group-ify the whole tree FIRST: chgrp(2) silently clears the
# setuid/setgid bits, so every chmod below must come after this pass.
find "$PROJECT_PATH" -path "$PROJECT_PATH/.git" -prune -o \
    ! -type l -user "$CALLER" -exec chgrp "$AGENT_GROUP" {} +

# Root: setgid+sticky — the agent can't rename/replace skeleton entries.
chown "$CALLER":"$AGENT_GROUP" "$PROJECT_PATH"
chmod 3775 "$PROJECT_PATH"

# Group-writable content dirs (full agent freedom inside).
for d in plans memory temp .devin/rules .devin/skills; do
    if [ ! -d "$PROJECT_PATH/$d" ]; then
        sudo -u "$CALLER" mkdir -p "$PROJECT_PATH/$d"
        chgrp "$AGENT_GROUP" "$PROJECT_PATH/$d"
    fi
    find "$PROJECT_PATH/$d" -type d -user "$CALLER" -exec chmod 2775 {} +
done

# Read-only containers.
for d in .devin scripts; do
    [ -d "$PROJECT_PATH/$d" ] && chmod 2755 "$PROJECT_PATH/$d" || true
done
find "$PROJECT_PATH/.devin" -mindepth 1 -type d -user "$CALLER" \
    ! -path "$PROJECT_PATH/.devin/rules*" ! -path "$PROJECT_PATH/.devin/skills*" \
    -exec chmod 2755 {} + 2>/dev/null || true

# Root config files: readable, replaceable only by the caller.
find "$PROJECT_PATH" -maxdepth 1 -type f -user "$CALLER" \
    \( -name '*.yaml' -o -name 'AGENTS.md' \) \
    -exec chown "$CALLER":"$AGENT_GROUP" {} + -exec chmod 644 {} +

# .git: agent commits — group-write + setgid on caller-owned entries.
GITDIR="$(sudo -u "$CALLER" git -C "$PROJECT_PATH" rev-parse --absolute-git-dir 2>/dev/null || true)"
if [ -n "$GITDIR" ] && [ -d "$GITDIR" ]; then
    find "$GITDIR" ! -type l -user "$CALLER" -exec chgrp "$AGENT_GROUP" {} +
    find "$GITDIR" ! -type l -user "$CALLER" -exec chmod g+rwX {} +
    find "$GITDIR" -type d -user "$CALLER" -exec chmod g+s {} +
fi

# Server/broker-only partitions: caller-owned 700.
for d in .storage .blue_agent; do
    mkdir -p "$PROJECT_PATH/$d"
    chown -R "$CALLER" "$PROJECT_PATH/$d"
    chmod 700 "$PROJECT_PATH/$d"
done

# -- 4. port-keeper seed config + agent-side shim -------------------------------
# The agent can't read the caller's registry.yaml — resolution goes
# over the daemon. server_url in its own port_keeper.yaml documents it;
# the shim defaults to the same URL anyway.
install -d -o "$AGENT_USER" -g "$AGENT_GROUP" -m 755 \
    "$AGENT_HOME/.config/port-keeper"
cat > "$AGENT_HOME/.config/port-keeper/port_keeper.yaml" <<EOF
# Seeded by bsec setup_home_secretary — the agent resolves ports over
# the Port Keeper daemon (registry.yaml is caller-private).
server_url: http://127.0.0.1:$PKEEPER_PORT
EOF
chown "$AGENT_USER":"$AGENT_GROUP" \
    "$AGENT_HOME/.config/port-keeper/port_keeper.yaml"
chmod 644 "$AGENT_HOME/.config/port-keeper/port_keeper.yaml"

# The shim IS the vendorable stdlib client (get/register/launch/list
# over HTTP) — one source of truth with the package.
install -m 755 "$SELF_DIR/../../port-keeper/src/port_keeper/client.py" \
    "$AGENT_HOME/.local/bin/pkeeper"
chown "$AGENT_USER":"$AGENT_GROUP" "$AGENT_HOME/.local/bin/pkeeper"
chmod 755 "$AGENT_HOME/.local/bin/pkeeper"

echo "setup_home_secretary[$AGENT_USER]: OK (phase=${SETUP_PHASE:-create}, project=$PROJECT_PATH)"
