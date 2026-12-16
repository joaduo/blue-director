#!/bin/bash
# setup_new_project — mint a brand-new canonical project repo.
#
# Runs as the MAIN (orchestrator) user under `bsec project add` —
# NOT inside the broker dispatch lifecycle — so there is no
# AGENT_USER / lib_perms.sh perm-fix phase here. Agent users get
# their own clone later via setup_project.sh on first dispatch;
# this repo is only the canonical source.
#
# Idempotent: re-running on an already-seeded repo (>=1 commit) is a
# no-op. A non-empty dir that is not a seeded repo is refused — the
# script never sweeps pre-existing files into the seed commit.
#
# Guarantee: the repo always ends with >=1 commit. An EMPTY repo
# breaks dispatch — the clone works but setup_plan.sh cannot
# `checkout -b` from an unborn HEAD.
#
# Env contract (set by `bsec project add`):
#   REPO_PATH     canonical repo dir to mint (required)
#   PROJECT_NAME  README title + log prefix (required)
#   SEED_BRANCH   initial branch name (default: main)
#   SEED_FILES    optional seed list — colon/newline-separated
#                 src:dest pairs copied into the repo (e.g.
#                 "/path/LICENSE:LICENSE:/path/gi:.gitignore").
#                 README.md with "# <PROJECT_NAME>" is still written
#                 when no seed pair provides one.
set -euo pipefail

: "${REPO_PATH:?}" "${PROJECT_NAME:?}"
SEED_BRANCH="${SEED_BRANCH:-main}"

log() { echo "setup_new_project[$PROJECT_NAME]: $*"; }
fail() { echo "setup_new_project: ERROR: $*" >&2; exit 1; }

# -- existing dir -------------------------------------------------------------------
[ ! -e "$REPO_PATH" ] || [ -d "$REPO_PATH" ] \
    || fail "$REPO_PATH exists and is not a directory"

if [ -d "$REPO_PATH/.git" ]; then
    if git -C "$REPO_PATH" rev-parse --verify --quiet HEAD >/dev/null; then
        log "exists — already seeded"
        exit 0
    fi
    # .git present but HEAD unborn: seed only a clean worktree —
    # uncommitted files must never join the seed commit silently.
    [ -z "$(git -C "$REPO_PATH" status --porcelain)" ] \
        || fail "$REPO_PATH has uncommitted files under an unborn HEAD"
elif [ -d "$REPO_PATH" ]; then
    [ -z "$(ls -A "$REPO_PATH")" ] \
        || fail "$REPO_PATH exists and is not empty"
fi

# -- seed plan (validated before anything is written) -------------------------------
PAIRS=()
if [ -n "${SEED_FILES:-}" ]; then
    # Colon/newline-separated src:dest pairs -> flat token stream.
    tokens=()
    while IFS= read -r t || [ -n "$t" ]; do
        t="${t#"${t%%[![:space:]]*}"}"
        t="${t%"${t##*[![:space:]]}"}"
        if [ -n "$t" ]; then tokens+=("$t"); fi
    done < <(printf '%s' "$SEED_FILES" | tr ':' '\n')
    [ $(( ${#tokens[@]} % 2 )) -eq 0 ] \
        || fail "SEED_FILES must be src:dest pairs (odd token count)"
    for (( i=0; i<${#tokens[@]}; i+=2 )); do
        src="${tokens[i]}"; dest="${tokens[i+1]}"
        case "$dest" in
            /*|*..*) fail "unsafe seed dest: $dest" ;;
        esac
        [ -f "$src" ] || fail "seed file not found: $src"
        PAIRS+=("$src" "$dest")
    done
fi

# -- mint -----------------------------------------------------------------------------
if [ -d "$REPO_PATH/.git" ]; then
    git -C "$REPO_PATH" symbolic-ref HEAD "refs/heads/$SEED_BRANCH"
else
    mkdir -p "$REPO_PATH"
    git init -q -b "$SEED_BRANCH" "$REPO_PATH"
fi

# -- seed ----------------------------------------------------------------------------
if [ ${#PAIRS[@]} -gt 0 ]; then
    for (( i=0; i<${#PAIRS[@]}; i+=2 )); do
        src="${PAIRS[i]}"; dest="${PAIRS[i+1]}"
        mkdir -p "$REPO_PATH/$(dirname "$dest")"
        cp "$src" "$REPO_PATH/$dest"
    done
fi

# The minimal README is part of the default seed — only skipped when a
# seed pair already provides a README.md.
have_readme=0
for (( i=1; i<${#PAIRS[@]}; i+=2 )); do
    [ "${PAIRS[i]}" = "README.md" ] && have_readme=1
done
[ "$have_readme" -eq 1 ] || printf '# %s\n' "$PROJECT_NAME" > "$REPO_PATH/README.md"

# -- initial commit -------------------------------------------------------------------
git -C "$REPO_PATH" add -A
if git -C "$REPO_PATH" diff --cached --quiet; then
    fail "nothing seeded into $REPO_PATH"
fi
GIT_ID=()
git -C "$REPO_PATH" config user.name >/dev/null 2>&1 \
    || GIT_ID+=(-c "user.name=${USER:-bsec}")
git -C "$REPO_PATH" config user.email >/dev/null 2>&1 \
    || GIT_ID+=(-c "user.email=${USER:-bsec}@localhost")
git -C "$REPO_PATH" ${GIT_ID[@]+"${GIT_ID[@]}"} commit -qm "Initial commit"

log "repo ready: $REPO_PATH (branch $SEED_BRANCH, seeded)"
