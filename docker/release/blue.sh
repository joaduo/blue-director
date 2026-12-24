#!/usr/bin/env bash
# blue.sh — minimal Blue Director bootstrap. What `curl | bash` runs:
#
#   curl -fsSL <BASE>/blue.sh | bash
#   curl -fsSL <BASE>/blue.sh | bash -s -- --dir /path/to/state
#
# It does ONE thing: download the `blue` program (the release image
# installer + manager) and hand off — a piped run installs for real,
# it never just prints a recipe. All flags and env vars pass through
# to `blue`.
#
# Env overrides:
#   BLUE_REPO_SLUG  <owner>/<repo> feeding the BLUE_BASE_URL default
#                   (default joaduo/blue-director)
#   BLUE_BASE_URL   fetch root where `blue` is served
#   BLUE_URL        exact program URL (overrides BLUE_BASE_URL)
set -e

BLUE_REPO_SLUG="${BLUE_REPO_SLUG:-joaduo/blue-director}"
BLUE_BASE_URL="${BLUE_BASE_URL:-https://raw.githubusercontent.com/${BLUE_REPO_SLUG}/main/docker/release}"
BLUE_URL="${BLUE_URL:-$BLUE_BASE_URL/blue}"

tmp="$(mktemp "${TMPDIR:-/tmp}/blue-install.XXXXXX")"
trap 'rm -f "$tmp"' EXIT

curl -fsSL --max-time 60 "$BLUE_URL" -o "$tmp" \
  || { echo "blue: couldn't fetch $BLUE_URL" >&2; exit 1; }

# Marker check — an error page is not the program.
grep -q 'blue.release.spec' "$tmp" \
  || { echo "blue: $BLUE_URL doesn't look like the blue program" >&2; exit 1; }

export BLUE_BASE_URL BLUE_REPO_SLUG
bash "$tmp" "$@"
