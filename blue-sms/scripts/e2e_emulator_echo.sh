#!/usr/bin/env bash
# Injects an inbound SMS into a running emulator that has Blue SMS Android
# installed + pointed at a live SMS client, then proves the round trip by
# grepping the client's docker log.
#
#   scripts/e2e_emulator_echo.sh <sender> <text> [docker-name] [adb-serial]
#
# Prerequisites:
#   - an emulator on `adb devices` (default serial: first emulator-*)
#   - Blue SMS Android installed and Settings pointed at the client
#   - the client container running (default name: blue-sms-client)
#
# What it asserts:
#   1. `sms_in from='<sender>'` appears in the client log
#   2. an `echoed sms_out` line follows IFF <sender> matches the client's
#      outbound_senders (pass --expect-echo / --expect-no-echo; default
#      just reports what happened)
set -euo pipefail

EXPECT="auto"
SENDER=""
TEXT=""
DOCKER_NAME="blue-sms-client"
SERIAL=""

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --expect-echo) EXPECT="echo" ;;
        --expect-no-echo) EXPECT="noecho" ;;
        -h|--help) usage; exit 0 ;;
        -*) usage >&2; die "unknown flag: $1" ;;
        *)  if [ -z "$SENDER" ]; then SENDER="$1"
            elif [ -z "$TEXT" ]; then TEXT="$1"
            elif [ -z "${DOCKER_NAME_SET:-}" ]; then DOCKER_NAME="$1"; DOCKER_NAME_SET=1
            else SERIAL="$1"
            fi ;;
    esac
    shift
done

[ -n "$SENDER" ] && [ -n "$TEXT" ] || { usage >&2; die "need <sender> and <text>"; }
command -v adb >/dev/null || die "adb not on PATH"
docker ps --format '{{.Names}}' | grep -qx "$DOCKER_NAME" \
    || die "client container '$DOCKER_NAME' is not running"

if [ -z "$SERIAL" ]; then
    SERIAL="$(adb devices | awk '$2 == "device" && $1 ~ /^emulator-/ {print $1; exit}')"
    [ -n "$SERIAL" ] || die "no emulator found on adb devices"
fi

echo "==> injecting SMS from $SENDER into $SERIAL"
adb -s "$SERIAL" emu sms send "$SENDER" "$TEXT"

deadline=$((SECONDS + 15))
seen_in=""
seen_echo=""
while [ $SECONDS -lt $deadline ]; do
    logs="$(docker logs --since 30s "$DOCKER_NAME" 2>&1 || true)"
    seen_in="$(printf '%s\n' "$logs" | grep "sms_in from='$SENDER'" || true)"
    seen_echo="$(printf '%s\n' "$logs" | grep "echoed sms_out to '$SENDER'" || true)"
    [ -n "$seen_in" ] && { [ "$EXPECT" != "echo" ] || [ -n "$seen_echo" ]; } && break
    sleep 1
done

printf '%s\n' "$seen_in"
[ -n "$seen_in" ] || die "timed out — client never logged sms_in from $SENDER"

if [ -n "$seen_echo" ]; then
    printf '%s\n' "$seen_echo"
    [ "$EXPECT" = "noecho" ] && die "echo went out but --expect-no-echo was given"
    echo "==> OK: inbound SMS logged and echoed"
elif [ "$EXPECT" = "echo" ]; then
    die "sms_in logged but no echo within the deadline (outbound_senders not set?)"
else
    echo "==> OK: inbound SMS logged, no echo (sender not in outbound_senders)"
fi
