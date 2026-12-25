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
#   docker/release/push-release.sh [--base] [--dry-run] [remote]
#
# `remote` is optional — auto-detected as the first remote whose URL
# contains github.com (checkout-dependent: origin, gh, github, ...).
# With several github.com remotes (e.g. official + a scratch test
# account) detection picks the first — pass the target explicitly.
# Runs in your own checkout with plain git — no secretary-tools.
# --dry-run prints the release preview (tag, commit range, compare
# URL) and stops before tagging/pushing.
set -e

BASE_MODE=""
DRY_RUN=""
REMOTE=""
for arg in "$@"; do
  case "$arg" in
    --base)       BASE_MODE=1 ;;
    --dry-run|-n) DRY_RUN=1 ;;
    -h|--help)    sed -n '2,25p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *)            REMOTE="$arg" ;;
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

if [ -z "$REMOTE" ]; then
  for r in $(git remote); do
    git remote get-url "$r" | grep -q github.com && { REMOTE="$r"; break; }
  done
fi
[ -n "$REMOTE" ] || { echo ">> no github.com remote found — pass it: $0 <remote>" >&2; exit 1; }

REPO_PATH="$(git remote get-url "$REMOTE" | sed -E 's#.*github\.com[:/]##; s#\.git$##')"
OWNER="${REPO_PATH%%/*}"
BASE="https://github.com/$REPO_PATH"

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
git push "$REMOTE" "$TAG"

echo ">> $TAG pushed to $REMOTE — CI publishes:"
if [ -n "$BASE_MODE" ]; then
  echo "   ghcr.io/$OWNER/$IMAGE:$TAG  (+ :latest)   [base image — no GitHub Release]"
else
  echo "   ghcr.io/$OWNER/$IMAGE:${TAG#v}  (+ :latest)"
  echo "   release:   $BASE/releases/tag/$TAG"
fi
echo "   workflow:  $BASE/actions/workflows/$WORKFLOW"
