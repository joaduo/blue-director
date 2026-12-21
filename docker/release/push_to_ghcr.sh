#!/usr/bin/env bash
# push_to_ghcr.sh — cut a dated release from the current HEAD: tag it
# vYYYYMMDD-HHMM (UTC) and push the tag to the GitHub remote → the
# release-image workflow builds + pushes
# ghcr.io/<owner>/blue-director:<yyyymmdd-hhmm> (+ :latest).
#
#   docker/release/push_to_ghcr.sh [remote]
#
# `remote` is optional — auto-detected as the first remote whose URL
# contains github.com (checkout-dependent: origin, gh, github, ...).
# Runs in your own checkout with plain git — no secretary-tools.
set -e

TAG="v$(date -u +%Y%m%d-%H%M)"

REMOTE="${1:-}"
if [ -z "$REMOTE" ]; then
  for r in $(git remote); do
    git remote get-url "$r" | grep -q github.com && { REMOTE="$r"; break; }
  done
fi
[ -n "$REMOTE" ] || { echo ">> no github.com remote found — pass it: $0 <remote>" >&2; exit 1; }

git tag "$TAG" HEAD
git push "$REMOTE" "$TAG"

OWNER="$(git remote get-url "$REMOTE" | sed -E 's#.*github\.com[:/]##; s#/.*##')"
echo ">> $TAG pushed to $REMOTE — CI publishes:"
echo "   ghcr.io/$OWNER/blue-director:${TAG#v}  (+ :latest)"
