#!/usr/bin/env bash
# E2E tests (Playwright) — real agent server (echo backend,
# throwaway home) + vite dev client, on the Port Keeper
# blue-secretary/test/* ports so the dev/beta stacks are untouched.
#
#   scripts/e2e/e2e.sh                  # full suite
#   scripts/e2e/e2e.sh --fast           # @fast-tagged specs only
#   scripts/e2e/e2e.sh chat             # spec files matching "chat"
#   scripts/e2e/e2e.sh -- --ui          # raw playwright args (UI mode…)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT/blueclient"

# Setup — both steps are idempotent.
[ -d node_modules/@playwright/test ] || npm install
npx playwright install chromium

if [ "${1:-}" = "--fast" ]; then
  shift
  set -- --grep @fast "$@"
elif [ "${1:-}" = "--" ]; then
  shift
fi

exec npx playwright test "$@"
