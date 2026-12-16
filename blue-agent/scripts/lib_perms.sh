# lib_perms.sh — canonical permission matrix for the lifecycle scripts.
#
# Sourced by setup_project.sh, setup_plan.sh and
# setup_secretary_project.sh (sibling file — resolved via BASH_SOURCE).
# Single source of truth for the group-shared model; broker.py's
# _worktree_perms mirrors the PERM_FIX_* literals in Python.
#
# Notation: symbolic chmod. Absolute clauses (u=/g=/o=) for known
# targets; additive clauses (g+...) for recursive passes over mixed
# trees where exec bits must be preserved.
#
# NOTE: sticky needs a `+t` clause — BSD chmod silently ignores `t`
# inside `o=`.

# -- exact modes -----------------------------------------------------------------
PERM_ROOT_STICKY='u=rwx,g=rwxs,o=rx,+t'  # 3775 secretary-home root
PERM_DIR_CONTENT='u=rwx,g=rwxs,o=rx'     # 2775 free content dirs
PERM_DIR_READONLY='u=rwx,g=rxs,o=rx'     # 2755 read-only containers
PERM_FILE_CONTENT='u=rw,g=rw,o=r'        # 664 writable docs
PERM_FILE_CONFIG='u=rw,g=r,o=r'          # 644 read-only configs
PERM_DIR_SERVER='u=rwx,go='              # 700 broker-only dirs

# -- additive fixups ---------------------------------------------------------------
# Recursive blanket passes: group-share everything, setgid on dirs so
# new files keep the group. Never strips exec bits (X, not x).
PERM_FIX_ALL='g+rwX'
PERM_FIX_DIRS='g+s'

# -- shared fixups -----------------------------------------------------------------
# fix_perms <path>: re-assert the group-shared model on caller-owned
# entries under <path> — chgrp AGENT_GROUP, g+rwX everywhere, setgid on
# dirs so new files (git objects, .git/index) keep the group.
# chmod/chgrp require ownership: scoped to caller-owned files; the
# agent's own files are born group-writable (umask 002) anyway.
fix_perms() {
    find "$1" ! -type l -user "$(id -un)" \
        -exec chgrp "${AGENT_GROUP:-blueagents}" {} +
    find "$1" ! -type l -user "$(id -un)" -exec chmod "$PERM_FIX_ALL" {} +
    find "$1" -type d -user "$(id -un)" -exec chmod "$PERM_FIX_DIRS" {} +
}

# fix_repo_perms <checkout>: fix_perms on the worktree PLUS its real
# gitdir and the shared common dir when they live outside — a linked
# worktree's `.git` is a FILE, so `find` under the checkout never
# reaches the admin dir or the shared object/ref store caller-side
# git ops (checkout/fetch/merge) degrade.
fix_repo_perms() {
    fix_perms "$1"
    local root common gitdir cguard
    root="$(cd "$1" && pwd -P)" || return 0
    common="$(git -C "$root" rev-parse --git-common-dir 2>/dev/null || true)"
    case "$common" in
        "") ;;
        /*) ;;
        *)  common="$root/$common" ;;
    esac
    [ -z "$common" ] \
        || common="$(cd "$common" 2>/dev/null && pwd -P || true)"
    # The common dir (shared objects/refs) lives OUTSIDE a linked
    # worktree — inside a plain checkout's `.git` the worktree pass
    # already covered it. It also contains worktrees/<name> admin
    # dirs, so for standard layouts it covers --absolute-git-dir too.
    case "$common" in
        ""|"$root"|"$root"/*) ;;
        *) fix_perms "$common" ;;
    esac
    # Fallback for exotic layouts where the admin gitdir is not under
    # the common dir.
    gitdir="$(git -C "$root" rev-parse --absolute-git-dir 2>/dev/null || true)"
    cguard="${common:-$'\001'}"
    case "$gitdir" in
        ""|"$root"|"$root"/*|"$cguard"|"$cguard"/*) ;;
        *) fix_perms "$gitdir" ;;
    esac
}
