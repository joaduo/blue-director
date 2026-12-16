#!/bin/bash
# setup_project_docker — provision a project checkout for a
# `runtime: docker` agent user: clone the configured REPO_SOURCE (the
# local git server, ssh://git@gitserver/<p>.git) into PROJECT_PATH and
# inject the blue-utils agent rules.
#
# Runs as the container's only OS user — the broker IS the agent user
# (self-user): no group-share perm matrix, no safe.directory fixup,
# no shared-source worktree model. Plain clone + rules, idempotent.
#
# Env contract (same keys as setup_project.sh):
#   AGENT_USER, AGENT_HOME, PROJECT_NAME, PROJECT_PATH, REPO_SOURCE
#   BLUE_UTILS_DIR  (default: <repo>/blue-utils)
set -euo pipefail

: "${PROJECT_NAME:?}" "${PROJECT_PATH:?}" "${REPO_SOURCE:?}"

BLUE_UTILS_DIR="${BLUE_UTILS_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/blue-utils}"
AGENT_SKEL="$BLUE_UTILS_DIR/scripts/agent-skel"

log() { echo "setup_project_docker[$PROJECT_NAME]: $*"; }

inject_rules() {
    if [ -x "$AGENT_SKEL" ]; then
        "$AGENT_SKEL" inject "$PROJECT_PATH"
    else
        log "agent-skel not found ($AGENT_SKEL) — rules not injected"
    fi
}

if [ -e "$PROJECT_PATH/.git" ]; then
    inject_rules
    log "exists — rules injected"
    exit 0
fi
[ ! -e "$PROJECT_PATH" ] \
    || { echo "setup_project_docker: $PROJECT_PATH exists but is not a git checkout" >&2; exit 1; }

mkdir -p "$(dirname "$PROJECT_PATH")"
# GIT_TERMINAL_PROMPT=0 — a credential prompt would hang the
# lifecycle step; a missing gitserver key fails loudly instead.
GIT_TERMINAL_PROMPT=0 git clone "$REPO_SOURCE" "$PROJECT_PATH"
# Clone already sets origin to the source; pin it explicitly so
# origin is guaranteed to be the canonical store URL.
git -C "$PROJECT_PATH" remote set-url origin "$REPO_SOURCE"
inject_rules
log "cloned from $REPO_SOURCE"
