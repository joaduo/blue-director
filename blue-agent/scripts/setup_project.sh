#!/bin/bash
# setup_project — provision an agent user's project checkout.
#
# Runs as the orchestrator user (never as the agent). Idempotent.
#
# Env contract (set by BlueBroker):
#   AGENT_USER, AGENT_HOME, PROJECT_NAME, PROJECT_PATH, REPO_SOURCE
#   SHARED_SOURCE_PROJECT, SHARED_SOURCE_PATH  (worktree case)
#   BRANCH                                     (plan slug, may be empty)
# Optional: AGENT_GROUP (default: blueagents)
#
# REPO_SOURCE forms:
#   /abs/or/~path          local repo — cloned with --no-hardlinks,
#                          origin rewritten to the source's own origin
#   git@... / https://...  remote — cloned as-is (public https needs
#                          no token; ssh uses the ORCHESTRATOR's creds)
#
# Empty local sources (git init, no commits) are bootstrapped before
# cloning: a lone .gitignore "Initialize repository" commit — an
# unborn HEAD would clone into another unborn HEAD, so the agent's
# commits could never reach the source's checked-out branch and
# agent_to_source pushes would be refused as "checked out".
# BOOTSTRAP_EMPTY_REPO=0 opts out; remote URLs are never touched —
# an empty REMOTE (`bsec project add --empty`) clones onto an unborn
# HEAD on purpose: a planted commit would be unrelated history a
# repo_url late import can't replace. Dispatch then refuses in
# setup_plan until the canonical repo has commits.
#
# Permission model (orchestrator-owned, group-shared via AGENT_GROUP;
# constants live in lib_perms.sh — contrast with
# setup_secretary_project.sh's stricter matrix):
#   <PROJECT_PATH>/**      PERM_FIX_ALL + PERM_FIX_DIRS — agent works
#                          freely
#   .git/ + worktree gitdir  same — the agent commits
#   .plans/ .plans-history/  plan contract dirs — created (group-shared)
#                          by agent-skel inject, which also migrates a
#                          legacy root-level plans/ into .plans/;
#                          setup_plan.sh drops the plan copy there
#   .blue_agent/           broker-owned journal dir — never perm-fixed
#   agent-created files    born group-writable: agent umask is 002
#                          and its primary group is AGENT_GROUP
set -euo pipefail

: "${AGENT_USER:?}" "${PROJECT_NAME:?}" "${PROJECT_PATH:?}" "${REPO_SOURCE:?}"
AGENT_GROUP="${AGENT_GROUP:-blueagents}"

# Canonical permission matrix (sibling file — keep the path absolute
# before any cd).
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib_perms.sh"

# blue-utils delivery: the agent rules are injected into the checkout
# (never committed) so any project is dispatchable with zero repo
# footprint. teardown_plan ejects them again. BLUE_UTILS_DIR overrides
# the repo-relative default for non-standard layouts.
BLUE_UTILS_DIR="${BLUE_UTILS_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/blue-utils}"
AGENT_SKEL="$BLUE_UTILS_DIR/scripts/agent-skel"

agent_skel_inject() {
    if [ -x "$AGENT_SKEL" ]; then
        "$AGENT_SKEL" inject "$PROJECT_PATH"
    else
        log "agent-skel not found ($AGENT_SKEL) — skipping rule injection"
    fi
}

log() { echo "setup_project[$PROJECT_NAME]: $*"; }

# -- break-glass: caller == agent user -----------------------------------------
# The project is the caller's own checkout — nothing to provision,
# nothing to re-group. Verify only when it already exists; a missing
# path on a remote-registered project (canonical gitserver) falls
# through to the clone path — the first dispatch materializes the
# checkout, same as for dedicated agent users.
if [ "$AGENT_USER" = "$(id -un)" ] && [ -d "$PROJECT_PATH" ]; then
    agent_skel_inject
    log "self-user project — verify only"
    exit 0
fi

# -- already provisioned --------------------------------------------------------
if [ -e "$PROJECT_PATH/.git" ]; then
    fix_perms "$PROJECT_PATH"
    agent_skel_inject
    log "exists — perms fixed"
    exit 0
fi

[ ! -e "$PROJECT_PATH" ] || {
    echo "setup_project: $PROJECT_PATH exists but is not a git checkout" >&2
    exit 1
}

mkdir -p "$(dirname "$PROJECT_PATH")"

# -- shared source -> git worktree ------------------------------------------------
if [ -n "${SHARED_SOURCE_PROJECT:-}" ] && [ -e "$SHARED_SOURCE_PATH/.git" ]; then
    # Base = remote default branch, else local main/master, else HEAD.
    BASE="$(git -C "$SHARED_SOURCE_PATH" symbolic-ref --quiet --short \
        refs/remotes/origin/HEAD 2>/dev/null | sed 's|^[^/]*/||' || true)"
    if [ -z "$BASE" ]; then
        for b in main master; do
            if git -C "$SHARED_SOURCE_PATH" rev-parse --verify --quiet \
                "refs/heads/$b" >/dev/null 2>&1; then
                BASE="$b"; break
            fi
        done
    fi
    [ -n "$BASE" ] || BASE="$(git -C "$SHARED_SOURCE_PATH" rev-parse --abbrev-ref HEAD)"
    git -C "$SHARED_SOURCE_PATH" worktree add --detach "$PROJECT_PATH" "$BASE"
    # The worktree's admin dir lives under the shared clone's .git —
    # the agent writes its index there. fix_repo_perms covers it via
    # the common dir.
    fix_repo_perms "$PROJECT_PATH"
    agent_skel_inject
    log "worktree of $SHARED_SOURCE_PROJECT @ $BASE"
    exit 0
fi

# -- clone -----------------------------------------------------------------------
case "$REPO_SOURCE" in
    /*|./*|../*|~/*)
        # Bootstrap a local source whose HEAD is unborn: commit a lone
        # .gitignore so the clone is born on the branch. Pathspec
        # commit keeps unrelated staged/untracked files out; the git
        # identity is command-scoped (config is never written).
        if [ "${BOOTSTRAP_EMPTY_REPO:-1}" != "0" ] \
            && [ "$(git -C "$REPO_SOURCE" rev-parse \
                --is-inside-work-tree 2>/dev/null)" = "true" ] \
            && [ -z "$(git -C "$REPO_SOURCE" rev-parse \
                --show-prefix 2>/dev/null)" ] \
            && ! git -C "$REPO_SOURCE" rev-parse --verify --quiet \
                HEAD >/dev/null 2>&1; then
            [ -e "$REPO_SOURCE/.gitignore" ] || : > "$REPO_SOURCE/.gitignore"
            git -C "$REPO_SOURCE" add -- .gitignore
            GIT_ID=()
            git -C "$REPO_SOURCE" config user.name >/dev/null 2>&1 \
                || GIT_ID+=(-c "user.name=${USER:-blue-agent}")
            git -C "$REPO_SOURCE" config user.email >/dev/null 2>&1 \
                || GIT_ID+=(-c "user.email=${USER:-blue-agent}@localhost")
            git -C "$REPO_SOURCE" ${GIT_ID[@]+"${GIT_ID[@]}"} \
                commit -qm "Initialize repository" -- .gitignore
            log "bootstrapped empty source $REPO_SOURCE"
        fi
        git clone --no-hardlinks "$REPO_SOURCE" "$PROJECT_PATH"
        # Local-path origin is unreadable for the agent — point it at
        # the source repo's own upstream when it has one.
        UPSTREAM="$(git -C "$REPO_SOURCE" remote get-url origin 2>/dev/null || true)"
        if [ -n "$UPSTREAM" ]; then
            git -C "$PROJECT_PATH" remote set-url origin "$UPSTREAM"
        fi
        ;;
    *)
        git clone "$REPO_SOURCE" "$PROJECT_PATH"
        # Clone already sets origin to the source; pin it explicitly so
        # origin is guaranteed to be the canonical store URL.
        git -C "$PROJECT_PATH" remote set-url origin "$REPO_SOURCE"
        # An EMPTY remote (--empty project) clones onto an unborn
        # HEAD. Remote sources are NEVER bootstrapped here — a planted
        # commit would become unrelated history a later repo_url
        # import can't replace. The checkout is provisioned, but
        # dispatch refuses (setup_plan) until the repo has commits.
        git -C "$PROJECT_PATH" rev-parse --verify --quiet HEAD \
            >/dev/null 2>&1 || log "empty source — unborn checkout; dispatch refuses until the canonical repo has commits"
        ;;
esac

fix_perms "$PROJECT_PATH"
agent_skel_inject
log "cloned from $REPO_SOURCE"
