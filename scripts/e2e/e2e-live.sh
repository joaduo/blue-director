#!/usr/bin/env bash
# Live-env E2E (Playwright) — runs against an ALREADY-RUNNING env
# (bdirector -<env> / run_blue_director.sh): real web client, real
# director, real auth gate, real sidecars. Nothing is spawned or
# wiped; the suite is read-only-ish — its one write is a normal user
# prompt into the current conversation.
#
#   scripts/e2e/e2e-live.sh               # dev env, full suite
#   scripts/e2e/e2e-live.sh beta          # the beta env
#   scripts/e2e/e2e-live.sh dev --fast    # @fast-tagged specs only
#   scripts/e2e/e2e-live.sh dev boot      # spec files matching "boot"
#   scripts/e2e/e2e-live.sh -- --ui       # raw playwright args (UI mode…)
#
# E2E_ENV overrides the positional env; E2E_AUTH_FILE relocates
# ~/.config/blue-secretary/e2e-auth.json (the e2e client's
# {"user","h1","password"} — see docs/operations/dev-as-secretary.md).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT/blueclient"
export PATH="$HOME/.local/bin:$PATH"

ENV="${E2E_ENV:-dev}"
case "${1:-}" in
  ""|-*) ;;
  *) ENV="$1"; shift ;;
esac
export E2E_ENV="$ENV"

die() { echo "e2e-live: $*" >&2; exit 1; }

command -v pkeeper >/dev/null 2>&1 \
  || die "'pkeeper' not on PATH — run scripts/install (links ~/.local/bin/pkeeper)"

pkget() { pkeeper get "blue-secretary/$ENV/$1" -f port 2>/dev/null || true; }

CLIENT_PORT="$(pkget blue-web-client)"
AGENT_PORT="$(pkget blue-director)"
# The director registered as role 'blue-secretary' before the rename.
[ -z "$AGENT_PORT" ] && AGENT_PORT="$(pkget blue-secretary)"

[ -n "$CLIENT_PORT" ] \
  || die "no Port Keeper record for blue-secretary/$ENV/blue-web-client — wrong env? (pkeeper list)"
[ -n "$AGENT_PORT" ] \
  || die "no Port Keeper record for blue-secretary/$ENV/blue-director — wrong env? (pkeeper list)"

curl -sf -o /dev/null --max-time 3 "http://127.0.0.1:$CLIENT_PORT/" \
  || die "web client not answering on :$CLIENT_PORT — is the '$ENV' env running? (bdirector -$ENV -S)"
curl -sf -o /dev/null --max-time 3 "http://127.0.0.1:$AGENT_PORT/health" \
  || die "director not answering on :$AGENT_PORT — is the '$ENV' env running? (bdirector -$ENV -S)"

# Setup — both steps are idempotent.
[ -d node_modules/@playwright/test ] || npm install
npx playwright install chromium

if [ "${1:-}" = "--fast" ]; then
  shift
  set -- --grep @fast "$@"
elif [ "${1:-}" = "--" ]; then
  shift
fi

exec npx playwright test --config playwright.live.config.ts "$@"
