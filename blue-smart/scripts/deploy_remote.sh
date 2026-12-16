#!/usr/bin/env bash
# Test, build and install the *dev* variant of Blue Smart on a phone over
# remote ADB (e.g. wireless debugging reached through Tailscale).
#
#   scripts/deploy_remote.sh [--skip-tests] [--skip-install] [--launch] [host:port]
#
# Target resolution (first match wins): the host:port argument, $BLUE_SMART_ADB,
# or scripts/.adb-target (gitignored, a single "host:port" line).
#
# Only ever installs com.bluesmart.recorder.dev — never the stable app.
#
# Exit codes: 1 usage/config, 2 tests failed, 3 build failed,
#             4 device unreachable, 5 device unauthorized, 6 install failed.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TARGET_FILE="$SCRIPT_DIR/.adb-target"
DEV_PACKAGE="com.bluesmart.recorder.dev"
APK_REL="app/build/outputs/apk/dev/debug/app-dev-debug.apk"

skip_tests=0
skip_install=0
launch=0
target=""

usage() { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; }
log() { printf '==> %s\n' "$*"; }
die() { local code="$1"; shift; printf 'ERROR: %s\n' "$*" >&2; exit "$code"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --skip-tests) skip_tests=1 ;;
        --skip-install) skip_install=1 ;;
        --launch) launch=1 ;;
        -h|--help) usage; exit 0 ;;
        -*) usage >&2; die 1 "unknown flag: $1" ;;
        *)
            [ -z "$target" ] || die 1 "more than one target given: $target, $1"
            target="$1"
            ;;
    esac
    shift
done

cd "$PROJECT_ROOT"

# Resolve the target up front so a missing one fails before a long build.
if [ "$skip_install" -eq 0 ]; then
    if [ -z "$target" ] && [ -n "${BLUE_SMART_ADB:-}" ]; then
        target="$BLUE_SMART_ADB"
    fi
    if [ -z "$target" ] && [ -f "$TARGET_FILE" ]; then
        target="$(grep -v '^[[:space:]]*\(#\|$\)' "$TARGET_FILE" | head -1 | tr -d '[:space:]' || true)"
    fi
    if [ -z "$target" ]; then
        cat >&2 <<EOF
ERROR: no ADB target defined. Set one of (first match wins):
  1. an argument:       scripts/deploy_remote.sh 100.x.y.z:41234
  2. an env variable:   export BLUE_SMART_ADB=100.x.y.z:41234
  3. a target file:     echo 100.x.y.z:41234 > scripts/.adb-target   (gitignored)
The port is the one shown under Developer options → Wireless debugging on the
phone (it may change each time wireless debugging is turned on).
Use --skip-install to only run tests + build.
EOF
        exit 1
    fi
    case "$target" in
        *:[0-9]*) ;;
        *) die 1 "target must be host:port, got '$target'" ;;
    esac
    command -v adb >/dev/null 2>&1 \
        || die 1 "adb not found in PATH — run scripts/setup_macos_dev_env.sh (then 'exec zsh')"
fi

if [ "$skip_tests" -eq 0 ]; then
    log "Running unit tests (testDevDebugUnitTest)"
    ./gradlew testDevDebugUnitTest || die 2 "unit tests failed — nothing installed"
else
    log "Skipping tests (--skip-tests)"
fi

log "Building dev APK (assembleDevDebug)"
./gradlew assembleDevDebug || die 3 "build failed — nothing installed"
[ -f "$APK_REL" ] || die 3 "build succeeded but $APK_REL is missing"
log "APK: $PROJECT_ROOT/$APK_REL"

if [ "$skip_install" -eq 1 ]; then
    log "Skipping install (--skip-install)"
    exit 0
fi

log "Connecting to $target"
connect_out="$(adb connect "$target" 2>&1 || true)"
printf '%s\n' "$connect_out"

state="$(adb devices | awk -v t="$target" '$1 == t { print $2 }')"
case "$state" in
    device) ;;
    unauthorized)
        die 5 "$target is unauthorized — accept the debugging prompt on the phone. First time on this computer? Pair it: Wireless debugging → Pair device with pairing code, then 'adb pair <host:pairing-port>'." ;;
    offline)
        die 4 "$target is offline — re-enable Wireless debugging on the phone and update the port if it changed." ;;
    "")
        die 4 "$target unreachable — is the phone on Tailscale with Wireless debugging on, and is the port current? (adb said: ${connect_out:-nothing})" ;;
    *)
        die 4 "$target is in unexpected state '$state'" ;;
esac

log "Installing $DEV_PACKAGE on $target"
adb -s "$target" install -r "$APK_REL" || die 6 "adb install failed"

if [ "$launch" -eq 1 ]; then
    log "Launching $DEV_PACKAGE"
    adb -s "$target" shell monkey -p "$DEV_PACKAGE" -c android.intent.category.LAUNCHER 1 >/dev/null \
        || die 6 "installed, but launching $DEV_PACKAGE failed"
fi

log "Done."
