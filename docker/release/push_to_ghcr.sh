#!/usr/bin/env bash
# push_to_ghcr.sh — cut a dated release from the current HEAD: tag it
# vYYYYMMDD-HHMM (UTC) and push the tag to the GitHub remote → the
# release-image workflow builds + pushes
# ghcr.io/<owner>/blue-director:<yyyymmdd-hhmm> (+ :latest) and
# publishes a GitHub Release with generated notes for the tag.
#
#   docker/release/push_to_ghcr.sh [--dry-run] [remote]
#
# `remote` is optional — auto-detected as the first remote whose URL
# contains github.com (checkout-dependent: origin, gh, github, ...).
# Runs in your own checkout with plain git — no secretary-tools.
# --dry-run prints the release preview (tag, commit range, compare
# URL) and stops before tagging/pushing.
set -e

TAG="v$(date -u +%Y%m%d-%H%M)"

DRY_RUN=""
REMOTE=""
for arg in "$@"; do
  case "$arg" in
    --dry-run|-n) DRY_RUN=1 ;;
    *) REMOTE="$arg" ;;
  esac
done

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
PREV_TAG="$(git describe --tags --abbrev=0 --match 'v*' HEAD 2>/dev/null || true)"

if [ -n "$PREV_TAG" ]; then
  COUNT="$(git rev-list --count "$PREV_TAG"..HEAD)"
  echo ">> release preview: $TAG = $COUNT commit(s) since $PREV_TAG"
  git log --oneline "$PREV_TAG"..HEAD
  [ "$COUNT" -gt 0 ] || echo "   (empty range — HEAD is already $PREV_TAG)"
  echo ">> compare: $BASE/compare/$PREV_TAG...$TAG"
else
  COUNT="$(git rev-list --count HEAD)"
  echo ">> release preview: $TAG is the FIRST release — no prior v* tag reachable from HEAD"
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
echo "   ghcr.io/$OWNER/blue-director:${TAG#v}  (+ :latest)"
echo "   release:   $BASE/releases/tag/$TAG"
echo "   workflow:  $BASE/actions/workflows/release-image.yml"
