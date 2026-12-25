#!/usr/bin/env bash
# push-release.sh — cut a dated release tag off the current HEAD and
# push it to the GitHub remote:
#
#   (default)  vYYYYMMDD-HHMM     → the release-image workflow builds +
#                                   pushes ghcr.io/<owner>/blue-director:
#                                   <yyyymmdd-hhmm> (+ :latest) and
#                                   publishes a GitHub Release with
#                                   generated notes for the tag.
#   --base     base-YYYYMMDD-HHMM → the release-base-image workflow
#                                   publishes ghcr.io/<owner>/
#                                   blue-director-base:<tag> (+ :latest)
#                                   — the `base-*` prefix deliberately
#                                   misses the release workflow's `v*`
#                                   trigger (and no GitHub Release).
#
#   docker/release/push-release.sh [--base] [--dry-run] [target]
#
# `target` says WHERE the tag is pushed — no remote config needed:
#   (empty)      first configured remote whose URL has github.com
#   <remote>     a configured remote (origin, gh, github, ...)
#   <owner>      git@github.com:<owner>/<repo-dir-name>.git
#   <owner/repo> git@github.com:<owner>/<repo>.git
#   <git-url>    any URL verbatim (git@…, https://…, ssh://…)
#
# With several github.com remotes (e.g. official + a scratch test
# account) detection picks the first — pass the target explicitly:
# `push-release.sh myuser` pushes onto github.com/myuser/<repo>.
# Runs in your own checkout with plain git — no secretary-tools.
# --dry-run prints the release preview (tag, commit range, compare
# URL) and stops before tagging/pushing.
set -e

BASE_MODE=""
DRY_RUN=""
TARGET=""
for arg in "$@"; do
  case "$arg" in
    --base)       BASE_MODE=1 ;;
    --dry-run|-n) DRY_RUN=1 ;;
    -h|--help)    awk 'NR==1{next} !/^#/{exit} {sub(/^# ?/,""); print}' \
                  "${BASH_SOURCE[0]}"; exit 0 ;;
    *)            TARGET="$arg" ;;
  esac
done

if [ -n "$BASE_MODE" ]; then
  TAG="base-$(date -u +%Y%m%d-%H%M)"
  MATCH='base-*'
  IMAGE=blue-director-base
  WORKFLOW=release-base-image.yml
else
  TAG="v$(date -u +%Y%m%d-%H%M)"
  MATCH='v*'
  IMAGE=blue-director
  WORKFLOW=release-image.yml
fi

if [ -z "$TARGET" ]; then
  for r in $(git remote); do
    git remote get-url "$r" | grep -q github.com && { TARGET="$r"; break; }
  done
fi
[ -n "$TARGET" ] || { echo ">> no github.com remote found — pass it: $0 <target>" >&2; exit 1; }

# Resolve TARGET into a push destination: a configured remote is used
# as-is; a URL goes verbatim; a bare OWNER or OWNER/REPO becomes the
# github SSH URL (repo name defaults to this checkout's dir name).
if git remote | grep -qx "$TARGET"; then
  PUSH_TO="$TARGET"
  PUSH_URL="$(git remote get-url "$TARGET")"
elif printf '%s' "$TARGET" | grep -qE '://|^git@'; then
  PUSH_TO="$TARGET"
  PUSH_URL="$TARGET"
else
  OWNER_ARG="${TARGET%%/*}"
  REPO_ARG="${TARGET#*/}"
  [ "$REPO_ARG" != "$TARGET" ] \
    || REPO_ARG="$(basename "$(git rev-parse --show-toplevel)")"
  PUSH_TO="git@github.com:$OWNER_ARG/$REPO_ARG.git"
  PUSH_URL="$PUSH_TO"
fi

REPO_PATH="$(printf '%s' "$PUSH_URL" | sed -E 's#.*github\.com[:/]##; s#\.git$##')"
OWNER="${REPO_PATH%%/*}"
BASE="https://github.com/$REPO_PATH"

echo ">> push target: $PUSH_TO"

# Previous release tag reachable from HEAD — empty on a first release.
PREV_TAG="$(git describe --tags --abbrev=0 --match "$MATCH" HEAD 2>/dev/null || true)"

if [ -n "$PREV_TAG" ]; then
  COUNT="$(git rev-list --count "$PREV_TAG"..HEAD)"
  echo ">> release preview: $TAG = $COUNT commit(s) since $PREV_TAG"
  git log --oneline "$PREV_TAG"..HEAD
  [ "$COUNT" -gt 0 ] || echo "   (empty range — HEAD is already $PREV_TAG)"
  echo ">> compare: $BASE/compare/$PREV_TAG...$TAG"
else
  COUNT="$(git rev-list --count HEAD)"
  echo ">> release preview: $TAG is the FIRST $MATCH release — no prior $MATCH tag reachable from HEAD"
  echo "   ($COUNT commits in history; the generated notes cover the full log)"
  git log --oneline -20
  [ "$COUNT" -le 20 ] || echo "   … ($((COUNT - 20)) more)"
fi

if [ -n "$DRY_RUN" ]; then
  echo ">> --dry-run — not tagging/pushing"
  exit 0
fi

git tag "$TAG" HEAD
git push "$PUSH_TO" "$TAG"

echo ">> $TAG pushed to $PUSH_TO — CI publishes:"
if [ -n "$BASE_MODE" ]; then
  echo "   ghcr.io/$OWNER/$IMAGE:$TAG  (+ :latest)   [base image — no GitHub Release]"
else
  echo "   ghcr.io/$OWNER/$IMAGE:${TAG#v}  (+ :latest)"
  echo "   release:   $BASE/releases/tag/$TAG"
fi
echo "   workflow:  $BASE/actions/workflows/$WORKFLOW"
