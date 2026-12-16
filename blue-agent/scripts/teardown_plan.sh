#!/bin/bash
# teardown_plan — post-turn cleanup/report for a plan-driven session.
#
# Runs as the orchestrator user after EVERY terminal turn event
# (turn_result / interrupted / error), committed or dirty. Always
# exits 0 — a dirty or weird repo state is reported, not fatal; the
# agent surfaces problems to the user.
#
# v1 reports, then ejects the blue-utils agent rules agent-skel
# injected at setup — the project returns to a pristine, agent-free
# state. Customize further via agent_user_setup_scripts override
# (e.g. auto-commit the plan file, archive the branch, fetch the
# source repo) — the output lands in the session journal as a
# `lifecycle` event either way.
#
# Env contract:
#   AGENT_USER, AGENT_HOME, PROJECT_NAME, PROJECT_PATH, REPO_SOURCE
#   PROJECT_KIND, PLAN_PATH, PLAN_NAME, BRANCH, BLUE_ID
set -uo pipefail

: "${PROJECT_PATH:?}" "${BLUE_ID:?}"

cd "$PROJECT_PATH" 2>/dev/null || { echo "teardown_plan: $PROJECT_PATH gone"; exit 0; }

BRANCH_NOW="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo '?')"
HEAD="$(git rev-parse --short HEAD 2>/dev/null || echo '?')"
DIRTY="$(git status --porcelain 2>/dev/null | wc -l | tr -d ' ')"

echo "teardown_plan[$PROJECT_NAME]: blue_id=$BLUE_ID branch=$BRANCH_NOW head=$HEAD dirty=$DIRTY"
if [ "$DIRTY" != "0" ]; then
    git status --porcelain | head -20
fi

# blue-utils delivery: eject the injected rules (.devin/rules/*,
# .blue-utils.manifest, exclude block; .plans/ only when left empty).
BLUE_UTILS_DIR="${BLUE_UTILS_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/blue-utils}"
AGENT_SKEL="$BLUE_UTILS_DIR/scripts/agent-skel"
if [ -x "$AGENT_SKEL" ]; then
    "$AGENT_SKEL" eject "$PROJECT_PATH" \
        || echo "teardown_plan[$PROJECT_NAME]: WARN agent-skel eject failed"
fi

# The eject rewrites .git/info/exclude with the orchestrator's umask —
# re-assert the group-shared model so the next dispatch's git ops
# don't hit Permission denied. Best-effort: teardown always exits 0.
# secretary-home keeps its stricter worktree matrix — gitdir only.
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib_perms.sh"
if [ -n "${AGENT_USER:-}" ] && [ "$AGENT_USER" != "$(id -un)" ]; then
    if [ "${PROJECT_KIND:-}" = "secretary-home" ]; then
        GITDIR="$(git rev-parse --absolute-git-dir 2>/dev/null || true)"
        if [ -n "$GITDIR" ]; then
            fix_perms "$GITDIR" \
                || echo "teardown_plan[$PROJECT_NAME]: WARN perm fixup failed"
        fi
    else
        fix_repo_perms "$PROJECT_PATH" \
            || echo "teardown_plan[$PROJECT_NAME]: WARN perm fixup failed"
    fi
fi
exit 0
