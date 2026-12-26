#!/bin/bash
# setup_plan — prepare a plan-driven session: resolve the target branch
# per BRANCH_MODE and drop the plan file into <PROJECT>/.plans/.
#
# Runs as the orchestrator user. Idempotent-ish: an existing branch is
# kept (agent's prior work preserved); a missing one is created.
#
# Env contract:
#   AGENT_USER, AGENT_HOME, PROJECT_NAME, PROJECT_PATH, REPO_SOURCE
#   PROJECT_KIND                   ("secretary-home" keeps its stricter
#                                   matrix — only the gitdir is fixed)
#   PLAN_PATH, PLAN_NAME, BRANCH   (BRANCH = slug of the plan file stem)
#   PLAN_CONTENT plan text — materialized when PLAN_PATH is unreachable
#   BRANCH_MODE   new|from|current         (default: new)
#   BRANCH_BASE   base ref for mode=from    ("current"/"HEAD" = HEAD)
#                 Resolved as: local branch -> origin/<base> ->
#                 origin/<AGENT_USER>/<base> (the namespaced store
#                 ref publishes write to — re-dispatching "from" a
#                 finished plan's branch finds it there).
#   BRANCH_NAME   target branch override    (default: $BRANCH)
#   BRANCH_FETCH  1|0 — git fetch before branching (default: 1); the
#                 fetch is what makes the origin/* probes (including
#                 the namespaced store heads) current.
#
# mode=new branches from the NEWEST shared default branch:
#   REPO_SOURCE = URL        -> origin/<default> (fetch origin first)
#   REPO_SOURCE = local path -> that repo's own checked-out branch tip,
#                               fetched into refs/blue-agent/source/*
#                               (origin is the source's upstream there
#                               and may lag repo_sync merges)
# For the URL case a local default branch strictly ahead of origin is
# pushed first so plan branches always start from the newest shared
# state; divergence or a rejected push ABORTS the dispatch — sync the
# branch manually.
#
# Plan branches are local-only by design: `create` uses --no-track so
# the new branch gets NO upstream. Branching from a remote-tracking
# ref would otherwise pair it with origin/<default> (git's
# branch.autoSetupMerge), and a bare `git push` could then write the
# plan branch's commits onto the default branch. `track` DOES get an
# upstream on purpose — it only fires for a branch that already exists
# on the store (plain or namespaced), and push.default=simple refuses
# any push whose upstream name differs from the branch's own, so a
# namespaced upstream can never be written by a bare `git push`.
# Publishing stays the orchestrator's job: the worker's
# `__FINISH_PLAN__` marker declares branch/status/head at turn end, and
# the director pushes the branch to the canonical store + tags its head
# `session/<blue_id>`. A manual `git push -u origin "$BRANCH_NAME"`
# remains available when a plan explicitly asks for it.
#
# The broker's clean-checkout gate has already run by the time this
# script executes — the tree is clean (or the session was warned for
# `current` mode). This script owns branch resolution only.
set -euo pipefail

: "${PROJECT_PATH:?}" "${PLAN_PATH:?}" "${PLAN_NAME:?}" "${BRANCH:?}"
# PLAN_CONTENT carries the plan text in-band for callers whose
# filesystem the broker can't read (docker runtimes) — the file then
# gets materialized below instead of copied.
[ -f "$PLAN_PATH" ] || [ -n "${PLAN_CONTENT:-}" ] \
    || { echo "setup_plan: plan not found: $PLAN_PATH" >&2; exit 1; }

BRANCH_MODE="${BRANCH_MODE:-new}"
BRANCH_BASE="${BRANCH_BASE:-}"
BRANCH_NAME="${BRANCH_NAME:-$BRANCH}"
BRANCH_FETCH="${BRANCH_FETCH:-1}"

# Canonical permission matrix (sibling file — keep the path absolute
# before cd).
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib_perms.sh"

# blue-utils delivery: re-inject the agent rules (idempotent — a
# checkout whose prompts were ejected by a previous teardown gets them
# back for this dispatch). BLUE_UTILS_DIR overrides the default.
BLUE_UTILS_DIR="${BLUE_UTILS_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/blue-utils}"
AGENT_SKEL="$BLUE_UTILS_DIR/scripts/agent-skel"

# Source kind: a local-path REPO_SOURCE is itself the canonical repo
# (setup_project.sh rewrote origin to the source's own upstream, which
# can lag repo_sync merges) — mode=new syncs its base from it, never
# from origin. Same shape test as setup_project.sh; relative forms are
# absolutized against the caller cwd BEFORE the cd below.
CALLER_PWD="$PWD"
SRC_LOCAL=""
case "${REPO_SOURCE:-}" in
    /*|./*|../*|~/*) SRC_LOCAL="$REPO_SOURCE" ;;
esac
case "$SRC_LOCAL" in
    "~/"*) SRC_LOCAL="$HOME/${SRC_LOCAL#"~/"}" ;;
    ""|/*) ;;
    *) SRC_LOCAL="$CALLER_PWD/$SRC_LOCAL" ;;
esac

cd "$PROJECT_PATH"

# `.git` is a FILE in linked worktrees — probe via git, not -d.
git rev-parse --git-dir >/dev/null 2>&1 || {
    echo "setup_plan: $PROJECT_PATH is not a git checkout" >&2; exit 1;
}

log() { echo "setup_plan[$PROJECT_NAME]: $*"; }

# Current branch name ("" when detached HEAD).
CUR="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
[ "$CUR" = "HEAD" ] && CUR=""

# Unborn HEAD — the clone of an EMPTY canonical repo (project_create
# empty=true / `project add --empty`): no mode has a base to offer
# and `checkout -b` below would die on git's own "not a commit".
# Refuse plainly: the way back is real history (a repo_url late
# import — allowed while the store repo is empty — or a manual push).
if ! git rev-parse --verify --quiet HEAD >/dev/null 2>&1; then
    echo "setup_plan: $PROJECT_PATH has no commits — the canonical repo is empty (unborn HEAD);" >&2
    echo "setup_plan: import a remote (repo_url) or push an initial commit before dispatching" >&2
    exit 1
fi

# -- same-branch guard ---------------------------------------------------------
# Never two workers on one branch: refuse when the target branch is
# checked out in a sibling worktree (shared-source projects share the
# same .git, so `git checkout` alone can't see the conflict until it
# fails). rc 0 = conflict found.
branch_in_other_worktree() {
    local target="$1" self wt="" hit=""
    self="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
    while IFS= read -r line; do
        case "$line" in
            "worktree "*) wt="${line#worktree }" ;;
            "branch "*)
                if [ "${line#branch }" = "refs/heads/$target" ] && [ "$wt" != "$self" ]; then
                    hit=1
                fi
                ;;
        esac
    done < <(git worktree list --porcelain 2>/dev/null)
    [ -n "$hit" ]
}

# -- branch resolution ---------------------------------------------------------
TARGET=""
if [ "$BRANCH_MODE" = "current" ]; then
    [ -n "$CUR" ] || {
        echo "setup_plan: checkout is on detached HEAD — 'current' mode needs a branch" >&2
        exit 1
    }
    TARGET="$CUR"
else
    case "$BRANCH_MODE" in
        from|new) ;;
        *) log "unknown BRANCH_MODE='$BRANCH_MODE' — using 'new'"; BRANCH_MODE="new" ;;
    esac

    # Fresh refs for base resolution. Remote sources fetch origin
    # (best-effort — local refs are the fallback, never a hard
    # failure). Local-path sources mirror their branch tips into
    # refs/blue-agent/source/* instead — for mode=new that mirror IS
    # the base so it fetches inside the resolution below, where a
    # failure aborts the dispatch; for `from` it is a best-effort
    # bookkeeping refresh only.
    if [ "$BRANCH_FETCH" = "1" ]; then
        if [ -z "$SRC_LOCAL" ]; then
            git fetch --quiet origin 2>/dev/null \
                || log "fetch failed — using local refs"
        elif [ "$BRANCH_MODE" != "new" ]; then
            git fetch --quiet "$SRC_LOCAL" \
                "+refs/heads/*:refs/blue-agent/source/*" 2>/dev/null \
                || log "local source fetch failed — continuing"
        fi
    fi

    # Base ref for branch creation.
    if [ "$BRANCH_MODE" = "from" ]; then
        case "$BRANCH_BASE" in
            ""|current|HEAD)
                BASE="HEAD" ;;
            *)
                BASE=""
                # Exact local/remote-tracking names first, then the
                # namespaced store form <AGENT_USER>/<base> — that is
                # where publishes write, so "continue this finished
                # branch" resolves.
                TRIED="refs/heads/$BRANCH_BASE refs/remotes/origin/$BRANCH_BASE"
                [ -n "${AGENT_USER:-}" ] \
                    && TRIED="$TRIED refs/remotes/origin/$AGENT_USER/$BRANCH_BASE"
                for cand in $TRIED; do
                    if git rev-parse --verify --quiet "$cand" >/dev/null 2>&1; then
                        case $cand in
                            refs/heads/*)    BASE="${cand#refs/heads/}" ;;
                            refs/remotes/*)  BASE="${cand#refs/remotes/}" ;;
                        esac
                        break
                    fi
                done
                [ -n "$BASE" ] || {
                    echo "setup_plan: unknown base ref '$BRANCH_BASE' (tried: $TRIED)" >&2
                    exit 1
                }
                ;;
        esac
    elif [ -n "$SRC_LOCAL" ]; then
        # new (local-path source) — the source's own checked-out
        # default branch tip IS the newest shared state; origin is
        # not consulted (it's the source's upstream and may lag
        # repo_sync merges). The mirror ref doubles as the
        # repo_status/repo_sync bookkeeping namespace.
        [ -d "$SRC_LOCAL" ] || {
            echo "setup_plan: local repo source '$REPO_SOURCE' does not exist" >&2
            exit 1
        }
        git -C "$SRC_LOCAL" rev-parse --git-dir >/dev/null 2>&1 || {
            echo "setup_plan: local repo source '$REPO_SOURCE' is not a git repo" >&2
            exit 1
        }
        if [ "$BRANCH_FETCH" = "1" ]; then
            git fetch --quiet "$SRC_LOCAL" \
                "+refs/heads/*:refs/blue-agent/source/*" 2>/dev/null \
            || {
                echo "setup_plan: fetch from local source '$SRC_LOCAL' failed — refusing to base the dispatch on stale refs" >&2
                exit 1
            }
        fi
        DEF="$(git -C "$SRC_LOCAL" symbolic-ref --quiet --short \
            HEAD 2>/dev/null || true)"
        # symbolic-ref names the checked-out branch even when it has
        # no commits yet — an unborn source has no base to offer.
        if [ -n "$DEF" ] && ! git -C "$SRC_LOCAL" rev-parse \
            --verify --quiet HEAD >/dev/null 2>&1; then
            echo "setup_plan: local source '$SRC_LOCAL' has no commits yet (unborn HEAD)" >&2
            exit 1
        fi
        BASE=""
        if [ -n "$DEF" ]; then
            if git rev-parse --verify --quiet \
                "refs/blue-agent/source/$DEF" >/dev/null 2>&1; then
                BASE="refs/blue-agent/source/$DEF"
            elif git rev-parse --verify --quiet \
                "refs/heads/$DEF" >/dev/null 2>&1; then
                BASE="$DEF"
                log "no source mirror for '$DEF' — basing on local '$DEF'"
            elif [ "$BRANCH_FETCH" = "1" ]; then
                echo "setup_plan: local source '$SRC_LOCAL' ref '$DEF' did not mirror into refs/blue-agent/source/" >&2
                exit 1
            fi
        elif [ "$BRANCH_FETCH" = "1" ]; then
            # Detached (or unborn) source HEAD — fetch the tip itself.
            if git fetch --quiet "$SRC_LOCAL" HEAD 2>/dev/null; then
                BASE="FETCH_HEAD"
            else
                echo "setup_plan: cannot resolve the default ref of local source '$SRC_LOCAL' (unborn HEAD?)" >&2
                exit 1
            fi
        fi
        [ -n "$BASE" ] || BASE="HEAD"
    else
        # new (remote/URL source) — the repo default branch AS SEEN ON
        # THE REMOTE (origin/HEAD → origin/main → origin/master). A
        # local default branch strictly ahead of the remote is pushed
        # first so the plan branch always starts from the newest
        # shared state; a rejected push or a divergence aborts the
        # dispatch — silently picking one side hides the conflict.
        DEF="$(git symbolic-ref --quiet --short refs/remotes/origin/HEAD 2>/dev/null \
            | sed 's|^[^/]*/||' || true)"
        if [ -z "$DEF" ]; then
            for b in main master; do
                if git rev-parse --verify --quiet "refs/remotes/origin/$b" >/dev/null 2>&1 \
                || git rev-parse --verify --quiet "refs/heads/$b" >/dev/null 2>&1; then
                    DEF="$b"; break
                fi
            done
        fi

        BASE=""; PUSH_LOCAL=""
        if [ -n "$DEF" ]; then
            HAVE_LOCAL=""; HAVE_REMOTE=""
            git rev-parse --verify --quiet "refs/heads/$DEF" >/dev/null 2>&1 && HAVE_LOCAL=1
            git rev-parse --verify --quiet "refs/remotes/origin/$DEF" >/dev/null 2>&1 && HAVE_REMOTE=1

            if [ -n "$HAVE_LOCAL" ] && [ -n "$HAVE_REMOTE" ]; then
                AHEAD="$(git rev-list --count "origin/$DEF..$DEF" 2>/dev/null || echo 0)"
                BEHIND="$(git rev-list --count "$DEF..origin/$DEF" 2>/dev/null || echo 0)"
                if [ "$AHEAD" -gt 0 ] && [ "$BEHIND" -gt 0 ]; then
                    echo "setup_plan: '$DEF' and origin/$DEF have diverged ($AHEAD ahead, $BEHIND behind) — merge or rebase '$DEF' with origin before dispatching" >&2
                    exit 1
                elif [ "$AHEAD" -gt 0 ]; then
                    PUSH_LOCAL=1
                elif [ "$BEHIND" -gt 0 ]; then
                    log "local '$DEF' is $BEHIND commit(s) behind origin/$DEF — branching from origin/$DEF"
                fi
            elif [ -n "$HAVE_LOCAL" ]; then
                # Default branch never reached the remote — publish it.
                PUSH_LOCAL=1
            fi

            if [ "$PUSH_LOCAL" = "1" ] && git remote get-url origin >/dev/null 2>&1; then
                # GIT_TERMINAL_PROMPT=0 — a credential prompt would
                # hang the lifecycle step; fail loudly instead.
                if GIT_TERMINAL_PROMPT=0 git push --quiet origin "refs/heads/$DEF:refs/heads/$DEF" 2>/dev/null; then
                    HAVE_REMOTE=1
                    log "pushed local '$DEF' -> origin/$DEF"
                else
                    echo "setup_plan: local '$DEF' is ahead of the remote but push failed — sync '$DEF' with origin before dispatching" >&2
                    exit 1
                fi
            fi

            if [ -n "$HAVE_REMOTE" ]; then
                BASE="origin/$DEF"
            elif [ -n "$HAVE_LOCAL" ]; then
                BASE="$DEF"
            fi
        fi
        [ -n "$BASE" ] || BASE="HEAD"
    fi

    # Target resolution: existing local branch wins (re-dispatch resume),
    # then remote tracking — same-branch origin/<name>, then the
    # namespaced store form origin/<AGENT_USER>/<name> (a branch that was
    # finished and published elsewhere; the new local branch tracks it so
    # `git pull`/status see the store tip), else create from BASE.
    # Never overwrite.
    ACTION=""; TRACK_SRC=""
    if git rev-parse --verify --quiet "refs/heads/$BRANCH_NAME" >/dev/null 2>&1; then
        ACTION="checkout"
    elif git rev-parse --verify --quiet "refs/remotes/origin/$BRANCH_NAME" >/dev/null 2>&1; then
        ACTION="track"; TRACK_SRC="origin/$BRANCH_NAME"
    elif [ -n "${AGENT_USER:-}" ] && git rev-parse --verify --quiet \
        "refs/remotes/origin/$AGENT_USER/$BRANCH_NAME" >/dev/null 2>&1; then
        ACTION="track"; TRACK_SRC="origin/$AGENT_USER/$BRANCH_NAME"
    else
        ACTION="create"
    fi

    if branch_in_other_worktree "$BRANCH_NAME"; then
        echo "setup_plan: branch '$BRANCH_NAME' is checked out in another worktree" >&2
        exit 1
    fi

    case "$ACTION" in
        checkout) git checkout "$BRANCH_NAME" ;;
        track)    git checkout -b "$BRANCH_NAME" "$TRACK_SRC" ;;
        create)   git checkout --no-track -b "$BRANCH_NAME" "$BASE" ;;
    esac
    TARGET="$BRANCH_NAME"
fi

# Inject the agent rules first: agent-skel creates the contract dirs
# (.plans/ + .plans-history/, group-shared) and migrates a legacy
# root-level plans/ into .plans/ before the fresh copy lands.
if [ -x "$AGENT_SKEL" ]; then
    "$AGENT_SKEL" inject "$PROJECT_PATH"
else
    log "agent-skel not found ($AGENT_SKEL) — skipping rule injection"
fi

# Caller-side mutations so far (fetch/push/checkout, rule injection,
# .git/info/exclude) recreated worktree + gitdir files with the
# orchestrator's umask — re-assert the group-shared model before the
# agent lands, or its reads/writes hit Permission denied. Covers the
# real gitdir + common dir of linked worktrees (their `.git` is a
# file). Skipped on self-user checkouts.
# secretary-home keeps its stricter worktree matrix (644 configs,
# 700 .storage/.blue_agent — setup_secretary_project.sh): only the
# gitdir gets the shared model so the agent can still commit.
if [ -n "${AGENT_USER:-}" ] && [ "$AGENT_USER" != "$(id -un)" ]; then
    if [ "${PROJECT_KIND:-}" = "secretary-home" ]; then
        GITDIR="$(git rev-parse --absolute-git-dir 2>/dev/null || true)"
        [ -n "$GITDIR" ] && fix_perms "$GITDIR"
    else
        fix_repo_perms "$PROJECT_PATH"
    fi
fi

# Drop the plan where the agent can read it. .plans/ is NOT ignored
# (git branch-close commits it as the archive) but git branch-commit
# never stages it mid-branch; the broker's dirty gate skips it.
mkdir -p .plans
if [ -f "$PLAN_PATH" ]; then
    cp -f "$PLAN_PATH" ".plans/$PLAN_NAME"
else
    printf '%s' "${PLAN_CONTENT:-}" > ".plans/$PLAN_NAME"
fi

# The copy is born with the caller's umask (typically 022 -> group
# can't write: the agent can read the plan but can't annotate it or
# drop reports). Re-assert the group-shared model here; skipped on
# self-user checkouts where the caller already owns everything.
if [ -n "${AGENT_USER:-}" ] && [ "$AGENT_USER" != "$(id -un)" ]; then
    fix_perms .plans
fi

echo "setup_plan[$PROJECT_NAME]: branch=$TARGET plan=.plans/$PLAN_NAME mode=$BRANCH_MODE"
