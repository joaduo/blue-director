#!/usr/bin/env bash
# lane-env.sh — lane-state file writer for the docker provisioners
# (release.env, docker-single.env). Rewrites FILE with the KEY=VAL
# block on stdin, carrying over every KEY=VAL line the existing FILE
# holds that the managed-key regex does NOT match — setup- and
# operator-managed keys (RELEASE_TS_PORT, extra publish vars) survive
# re-provisioning and `docker restart`, which regenerates these files
# on every boot.
#
#   lane-env.sh FILE 'MANAGED_KEY|OTHER_KEY|...' <<EOF ... EOF
#
# The regex must cover every key ANY provisioner owns — a key it
# doesn't emit itself still gets dropped (a stale line from another
# lane's write must not leak back in).
set -euo pipefail

FILE="${1:?usage: lane-env.sh FILE MANAGED_KEY_REGEX < block}"
MANAGED="${2:?usage: lane-env.sh FILE MANAGED_KEY_REGEX < block}"

new="$(mktemp "${FILE}.new.XXXXXX")"
trap 'rm -f "$new"' EXIT
cat > "$new"
if [ -f "$FILE" ]; then
  grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "$FILE" \
    | grep -vE "^(${MANAGED})=" >> "$new" || true
fi
mv "$new" "$FILE"
trap - EXIT
