#!/bin/bash
# setup_secretary_project — provision the secretary's home checkout.
#
# Same contract as setup_project.sh, but the project is a *live
# workspace* (kind: secretary-home), not a coding checkout: clone the
# home repo when absent, then always re-assert the group-shared
# permission model. Runs as the orchestrator (never the agent);
# ~/projects is group-writable so no sudo is needed. Idempotent —
# re-runs on every broker restart only fix perms.
#
# Env contract (set by BlueBroker):
#   AGENT_USER, AGENT_HOME, PROJECT_NAME, PROJECT_PATH, REPO_SOURCE
#   BRANCH   env branch to check out at clone time ("dev", "beta")
# Optional: AGENT_GROUP (default: blueagents)
#
# Ownership model (main-user-owned, group-shared; sticky at the root only —
# constants live in lib_perms.sh):
#   <PROJECT_PATH>            PERM_ROOT_STICKY  caller:blueagents
#   plans/ memory/ temp/      PERM_DIR_CONTENT  agent writes freely inside
#   .devin/                   PERM_DIR_READONLY container read-only
#   .devin/{rules,skills}/    PERM_DIR_CONTENT  free inside
#   .git/                     PERM_FIX_*        group-write + setgid (agent commits)
#   scripts/                  PERM_DIR_READONLY agent can't modify its own tools
#   .storage/ .blue_agent/    PERM_DIR_SERVER   caller-owned — server/broker only
#   *.yaml AGENTS.md          PERM_FILE_CONFIG  read-only under the sticky root
set -euo pipefail

: "${AGENT_USER:?}" "${PROJECT_NAME:?}" "${PROJECT_PATH:?}" "${REPO_SOURCE:?}"
AGENT_GROUP="${AGENT_GROUP:-blueagents}"

# Canonical permission matrix (sibling file — keep the path absolute
# before any cd).
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib_perms.sh"

log() { echo "setup_secretary_project[$PROJECT_NAME]: $*"; }

# -- break-glass: caller == agent user -----------------------------------------
# Containerized secagent runs as root when the VM share maps the
# workspace to uid 0 (Colima virtiofs): euid 0 IS the agent there.
if [ "$AGENT_USER" = "$(id -un)" ] \
   || { [ "${BLUE_AGENT_DOCKER:-}" = "1" ] && [ "$(id -u)" = 0 ]; }; then
    if [ "${BLUE_AGENT_DOCKER:-}" = "1" ]; then
        # Containerized self-user (dockerized secagent): the broker IS
        # the agent user and owns the bind-mounted workspace — no
        # group-share perm matrix. Provision like the host path:
        # clone when absent/empty, then assert the skeleton.
        if [ ! -d "$PROJECT_PATH/.git" ]; then
            if [ -e "$PROJECT_PATH" ] \
               && [ -n "$(ls -A "$PROJECT_PATH" 2>/dev/null)" ]; then
                echo "setup_secretary_project: $PROJECT_PATH exists but is not a git checkout" >&2
                exit 1
            fi
            mkdir -p "$PROJECT_PATH"
            if [ -n "${BRANCH:-}" ]; then
                GIT_TERMINAL_PROMPT=0 git clone --no-hardlinks \
                    -b "$BRANCH" "$REPO_SOURCE" "$PROJECT_PATH"
            else
                GIT_TERMINAL_PROMPT=0 git clone --no-hardlinks \
                    "$REPO_SOURCE" "$PROJECT_PATH"
            fi
            # Pin origin to the source — the canonical store URL when
            # REPO_SOURCE is one (no-op for local paths).
            git -C "$PROJECT_PATH" remote set-url origin "$REPO_SOURCE"
            log "cloned $REPO_SOURCE${BRANCH:+ @ $BRANCH}"
        fi
        for d in plans memory temp .devin/rules .devin/skills; do
            mkdir -p "$PROJECT_PATH/$d"
        done
        for d in .storage .blue_agent; do
            mkdir -p "$PROJECT_PATH/$d"
            chmod "$PERM_DIR_SERVER" "$PROJECT_PATH/$d"
        done
        log "self-user container setup done"
        exit 0
    fi
    [ -d "$PROJECT_PATH" ] || { echo "setup_secretary_project: $PROJECT_PATH missing" >&2; exit 1; }
    log "self-user project — verify only"
    exit 0
fi

ME="$(id -un)"

# -- clone ----------------------------------------------------------------------
if [ ! -e "$PROJECT_PATH/.git" ]; then
    [ ! -e "$PROJECT_PATH" ] || {
        echo "setup_secretary_project: $PROJECT_PATH exists but is not a git checkout" >&2
        exit 1
    }
    mkdir -p "$(dirname "$PROJECT_PATH")"
    if [ -n "${BRANCH:-}" ]; then
        git clone --no-hardlinks -b "$BRANCH" "$REPO_SOURCE" "$PROJECT_PATH"
    else
        git clone --no-hardlinks "$REPO_SOURCE" "$PROJECT_PATH"
    fi
    # Pin origin to the source — the canonical store URL when
    # REPO_SOURCE is one (no-op for local paths).
    git -C "$PROJECT_PATH" remote set-url origin "$REPO_SOURCE"
    log "cloned $REPO_SOURCE${BRANCH:+ @ $BRANCH}"
fi

# -- permission model -------------------------------------------------------------
# Group-ify the whole tree FIRST: chgrp(2) silently clears the
# setuid/setgid bits, so every chmod below must come after this pass.
find "$PROJECT_PATH" -path "$PROJECT_PATH/.git" -prune -o \
    ! -type l -user "$ME" -exec chgrp "$AGENT_GROUP" {} +

# Root: setgid + sticky so the agent can't rename/delete the skeleton
# (sticky governs root-level entries only — contents inside a 2775 dir
# are the agent's to manage).
chgrp "$AGENT_GROUP" "$PROJECT_PATH"
chmod "$PERM_ROOT_STICKY" "$PROJECT_PATH"

# Group-writable content dirs (no sticky — full freedom inside).
for d in plans memory temp .devin/rules .devin/skills; do
    if [ ! -d "$PROJECT_PATH/$d" ]; then
        mkdir -p "$PROJECT_PATH/$d"
        chgrp "$AGENT_GROUP" "$PROJECT_PATH/$d"
    fi
    find "$PROJECT_PATH/$d" -type d -user "$ME" -exec chmod "$PERM_DIR_CONTENT" {} +
done

# Read-only containers: the agent reads/executes but can't rename,
# replace, or add entries (tool scripts, config roots).
for d in .devin scripts; do
    [ -d "$PROJECT_PATH/$d" ] && chmod "$PERM_DIR_READONLY" "$PROJECT_PATH/$d" || true
done
# .devin subdirs other than the free ones stay read-only too.
find "$PROJECT_PATH/.devin" -mindepth 1 -type d -user "$ME" \
    ! -path "$PROJECT_PATH/.devin/rules*" ! -path "$PROJECT_PATH/.devin/skills*" \
    -exec chmod "$PERM_DIR_READONLY" {} + 2>/dev/null || true

# Config files: readable by the agent, replaceable only by the caller
# (the sticky root already blocks rename/delete).
find "$PROJECT_PATH" -maxdepth 1 -type f -user "$ME" \
    \( -name '*.yaml' -o -name 'AGENTS.md' \) -exec chmod "$PERM_FILE_CONFIG" {} +

# .git: the agent commits — group-write + setgid on orchestrator-owned
# entries (agent-owned objects already carry group-write via umask).
GITDIR="$(git -C "$PROJECT_PATH" rev-parse --absolute-git-dir 2>/dev/null || true)"
if [ -n "$GITDIR" ] && [ -d "$GITDIR" ]; then
    fix_perms "$GITDIR"
fi

# Server/broker-only partitions: caller-owned — the agent gets
# nothing here regardless of the group sharing above.
for d in .storage .blue_agent; do
    if [ ! -d "$PROJECT_PATH/$d" ]; then
        mkdir -p "$PROJECT_PATH/$d"
    fi
    chmod "$PERM_DIR_SERVER" "$PROJECT_PATH/$d"
done

log "perms fixed (root 3775 sticky, content 2775, server dirs 700)"
