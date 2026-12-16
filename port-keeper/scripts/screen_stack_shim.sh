#!/usr/bin/env bash
# screen_stack_shim.sh — argv dispatcher onto the screen_stack.sh
# function library, for callers that don't run bash (the Python port
# scripts/blauncher (blauncherlib) reaches the session library through it).
#
#   screen_stack_shim.sh <function> [ARGS...]
#
# invokes  screen_stack_<function> "$@"  from the sibling
# screen_stack.sh — the canonical checkout copy, so no install step
# (~/.local/lib symlink) is required.
#
# Boundary contract: plain string arguments in; the function's stdout
# and exit code out. The library's configuration rides the subprocess
# environment (SCREEN_STACK_RUN_DIR, SCREEN_STACK_LOG_DIR,
# SCREEN_STACK_BACKEND, SCREEN_STACK_BACKEND_RESOLVED,
# SCREEN_STACK_KILL_GRACE) which the caller controls natively.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/screen_stack.sh"

if [ $# -lt 1 ]; then
  echo "usage: screen_stack_shim.sh <function> [ARGS...]" >&2
  exit 2
fi
fn="screen_stack_$1"
shift
if ! declare -F "$fn" >/dev/null 2>&1; then
  echo "screen_stack_shim: unknown function '$fn'" >&2
  exit 2
fi
"$fn" "$@"
