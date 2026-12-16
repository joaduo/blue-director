#!/bin/bash
# setup_project_managed — worker-side project provision under
# `docker_git: secagent`: the checkout is cloned/fetched by the
# secagent repo manager over the core network before the dispatch
# reaches this sidecar. The worker has no gitserver route, so this
# script only asserts the checkout exists and refreshes the
# blue-utils agent rules.
#
# Env contract (same keys as setup_project.sh):
#   AGENT_USER, AGENT_HOME, PROJECT_NAME, PROJECT_PATH, REPO_SOURCE
#   BLUE_UTILS_DIR  (default: <repo>/blue-utils)
set -euo pipefail

: "${PROJECT_NAME:?}" "${PROJECT_PATH:?}"

BLUE_UTILS_DIR="${BLUE_UTILS_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/blue-utils}"
AGENT_SKEL="$BLUE_UTILS_DIR/scripts/agent-skel"

log() { echo "setup_project_managed[$PROJECT_NAME]: $*"; }

if [ ! -e "$PROJECT_PATH/.git" ]; then
    echo "setup_project_managed: $PROJECT_PATH is not provisioned —" >&2
    echo "  checkouts are prepared by the secagent repo manager" >&2
    exit 1
fi

if [ -x "$AGENT_SKEL" ]; then
    "$AGENT_SKEL" inject "$PROJECT_PATH"
else
    log "agent-skel not found ($AGENT_SKEL) — rules not injected"
fi
log "managed checkout — rules injected"
