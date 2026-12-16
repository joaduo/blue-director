#!/usr/bin/env bash
# List branches already merged into the main branch, optionally deleting
# them — local by default, remote tracking (origin/*) with --remote.
#
#   scripts/utils/clean-merged-branches.sh            # dry-run: list merged branches
#   scripts/utils/clean-merged-branches.sh --delete   # delete them with `git branch -d`
#   scripts/utils/clean-merged-branches.sh --inverse  # list branches NOT merged into main
#   scripts/utils/clean-merged-branches.sh -r         # list origin/* merged into main
#   scripts/utils/clean-merged-branches.sh -r -d      # push --delete each one to origin
#
# Options:
#   -r, --remote    operate on origin/* tracking branches instead of local
#   -d, --delete    delete the listed branches (local: -d, not -D; remote:
#                   `git push origin --delete`)
#   -i, --inverse   list branches with commits not yet in main (can't combine
#                   with --delete: deleting unmerged branches needs -D)
#   -f, --fetch     run `git fetch --prune` first
#   -h, --help      show this help
set -euo pipefail

cd "$(dirname "$0")/../.."

REMOTE=0
DELETE=0
INVERSE=0
FETCH=0
for arg in "$@"; do
  case "$arg" in
    -r|--remote)  REMOTE=1 ;;
    -d|--delete)  DELETE=1 ;;
    -i|--inverse) INVERSE=1 ;;
    -f|--fetch)   FETCH=1 ;;
    -h|--help)    sed -n '2,19p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

if [ "$DELETE" -eq 1 ] && [ "$INVERSE" -eq 1 ]; then
  echo "--delete and --inverse can't be combined" >&2
  exit 2
fi

# Resolve the default branch (main or master).
if git show-ref --verify --quiet refs/heads/main; then
  BASE=main
elif git show-ref --verify --quiet refs/heads/master; then
  BASE=master
else
  echo "no local 'main' or 'master' branch found" >&2
  exit 1
fi

if [ "$FETCH" -eq 1 ] || [ "$REMOTE" -eq 1 ]; then
  git fetch --prune
fi

CURRENT="$(git branch --show-current)"

# Branches merged (or not, with --inverse) into BASE, excluding BASE itself
# and the current branch.
if [ "$INVERSE" -eq 1 ]; then
  FLAG=--no-merged
  LABEL="not merged into"
else
  FLAG=--merged
  LABEL="merged into"
fi

if [ "$REMOTE" -eq 1 ]; then
  MERGED="$(git branch -r "$FLAG" "origin/$BASE" --format='%(refname:short)' \
    | sed -n 's|^origin/||p' \
    | grep -vx "$BASE" \
    | grep -vx HEAD \
    || true)"
else
  MERGED="$(git branch "$FLAG" "$BASE" --format='%(refname:short)' \
    | grep -vx "$BASE" \
    | grep -vx "$CURRENT" \
    || true)"
fi

if [ -z "$MERGED" ]; then
  echo "no branches $LABEL $BASE"
  exit 0
fi

if [ "$REMOTE" -eq 1 ]; then
  echo "origin branches $LABEL $BASE:"
else
  echo "branches $LABEL $BASE:"
fi
echo "$MERGED" | sed 's/^/  /'

if [ "$DELETE" -eq 1 ]; then
  echo
  if [ "$REMOTE" -eq 1 ]; then
    echo "$MERGED" | xargs -n1 git push origin --delete
  else
    echo "$MERGED" | xargs -n1 git branch -d
  fi
fi
