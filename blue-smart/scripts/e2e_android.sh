#!/usr/bin/env bash
#
# blue-smart — instrumented e2e tests on a local Android emulator (macOS).
# Sibling of scripts/e2e/e2e.sh (the web client's Playwright runner).
#
#   scripts/e2e_android.sh                  # all instrumented tests
#   scripts/e2e_android.sh --fast           # @Fast-annotated tests only
#   scripts/e2e_android.sh --keep-emulator  # leave a booted emulator running
#   scripts/e2e_android.sh -- <gradle args> # e.g. -- -Pandroid.testInstrumentationRunnerArguments.class=com.bluesmart.recorder.e2e.LaunchTest
#
#   BLUE_SMART_E2E_AUDIO=1 scripts/e2e_android.sh   # keep emulator audio on
#
# What it does:
#   1. Boots the AVD `blue-smart-test` headless unless an emulator running it
#      is already up (created by setup_macos_dev_env.sh --with-emulator).
#   2. Starts the echo secretary (scripts/e2e_agent.py) on the Port Keeper
#      port blue-secretary/test/blue-smart-agent, over a throwaway home, and
#      maps it into the emulator with `adb reverse` (the app sees it on its
#      own loopback, which its network config allows over plain HTTP).
#   3. Mutes every audio stream on the emulator — earcons and TTS would
#      otherwise reach the host's speakers (BLUE_SMART_E2E_AUDIO=1 opts out).
#   4. Runs `connectedDevDebugAndroidTest` against that emulator only
#      (ANDROID_SERIAL) — the dev variant; a phone also connected is untouched.
# Exits with Gradle's code. Everything it started is stopped on exit.
#
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_ROOT="$(cd "$PROJECT_ROOT/.." && pwd)"
SDK_ROOT="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-$HOME/Library/Android/sdk}}"
AVD_NAME="blue-smart-test"
BOOT_TIMEOUT=300

log()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

FAST=0
KEEP_EMULATOR=0
while [ $# -gt 0 ]; do
    case "$1" in
        --fast)          FAST=1; shift ;;
        --keep-emulator) KEEP_EMULATOR=1; shift ;;
        --)              shift; break ;;
        *)               die "unknown argument: $1 (supported: --fast, --keep-emulator, -- <gradle args>)" ;;
    esac
done

# ------------------------------------------------------------- prerequisites

SETUP_HINT="run $PROJECT_ROOT/scripts/setup_macos_dev_env.sh --with-emulator"
ADB="$SDK_ROOT/platform-tools/adb"
EMULATOR="$SDK_ROOT/emulator/emulator"
[ -x "$ADB" ] || die "adb not found at $ADB — $SETUP_HINT"
[ -x "$EMULATOR" ] || die "emulator not found at $EMULATOR — $SETUP_HINT"
"$EMULATOR" -list-avds 2>/dev/null | grep -qx "$AVD_NAME" || die "AVD $AVD_NAME missing — $SETUP_HINT"

if [ -z "${JAVA_HOME:-}" ]; then
    for candidate in \
        "$(/usr/libexec/java_home -v 21 2>/dev/null || true)" \
        "$(/usr/libexec/java_home -v 17 2>/dev/null || true)" \
        /opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home \
        /opt/homebrew/opt/openjdk@17/libexec/openjdk.jdk/Contents/Home \
        /usr/local/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home; do
        if [ -n "$candidate" ] && [ -x "$candidate/bin/java" ]; then
            export JAVA_HOME="$candidate"
            break
        fi
    done
    [ -n "${JAVA_HOME:-}" ] || die "no JDK 17/21 found — $SETUP_HINT"
fi
export ANDROID_HOME="$SDK_ROOT"

PYTHON="$REPO_ROOT/.venv/bin/python"
[ -x "$PYTHON" ] || die "no Python venv at $REPO_ROOT/.venv — run 'uv sync' in $REPO_ROOT"

PKEEPER="$(command -v pkeeper || echo "$HOME/.local/bin/pkeeper")"
[ -x "$PKEEPER" ] || die "pkeeper not found — is port-keeper installed? (scripts/install links ~/.local/bin/pkeeper)"

# -------------------------------------------------------------------- cleanup

SERIAL=""
STARTED_EMULATOR=0
EMULATOR_PID=""
AGENT_PID=""
AGENT_PORT=""
AGENT_HOME=""
LOG_DIR="$(mktemp -d "${TMPDIR:-/tmp}/blue-smart-e2e.XXXXXX")"

cleanup() {
    local code=$?
    if [ -n "$AGENT_PID" ]; then
        kill "$AGENT_PID" 2>/dev/null || true
        wait "$AGENT_PID" 2>/dev/null || true
    fi
    [ -n "$AGENT_HOME" ] && rm -rf "$AGENT_HOME"
    if [ -n "$SERIAL" ] && [ -n "$AGENT_PORT" ]; then
        "$ADB" -s "$SERIAL" reverse --remove "tcp:$AGENT_PORT" >/dev/null 2>&1 || true
    fi
    if [ "$STARTED_EMULATOR" = "1" ] && [ "$KEEP_EMULATOR" = "0" ]; then
        log "Stopping emulator $SERIAL"
        "$ADB" -s "$SERIAL" emu kill >/dev/null 2>&1 || true
    fi
    if [ "$code" != "0" ]; then
        echo "Logs (emulator, agent): $LOG_DIR" >&2
    else
        rm -rf "$LOG_DIR"
    fi
    exit "$code"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# ------------------------------------------------------------------- emulator

"$ADB" start-server >/dev/null 2>&1

# An emulator already running our AVD is reused as is.
find_running() {
    local s
    for s in $("$ADB" devices | awk '$1 ~ /^emulator-/ && $2 == "device" { print $1 }'); do
        if [ "$("$ADB" -s "$s" emu avd name 2>/dev/null | head -1 | tr -d '\r')" = "$AVD_NAME" ]; then
            echo "$s"
            return 0
        fi
    done
    return 1
}

# Console ports are even, 5554-5584; the adb port is the next one.
free_console_port() {
    local p
    for p in $(seq 5554 2 5584); do
        if ! "$ADB" devices | grep -q "^emulator-$p[[:space:]]" && ! nc -z 127.0.0.1 "$p" 2>/dev/null; then
            echo "$p"
            return 0
        fi
    done
    return 1
}

if SERIAL="$(find_running)"; then
    log "Reusing emulator $SERIAL ($AVD_NAME)"
else
    PORT="$(free_console_port)" || die "no free emulator console port in 5554-5584"
    SERIAL="emulator-$PORT"
    log "Booting $AVD_NAME headless as $SERIAL (log: $LOG_DIR/emulator.log)"
    "$EMULATOR" -avd "$AVD_NAME" -port "$PORT" -no-window -no-boot-anim \
        -gpu swiftshader_indirect -camera-back none -camera-front none \
        >"$LOG_DIR/emulator.log" 2>&1 &
    EMULATOR_PID=$!
    STARTED_EMULATOR=1
fi
export ANDROID_SERIAL="$SERIAL"

deadline=$((SECONDS + BOOT_TIMEOUT))
until [ "$("$ADB" -s "$SERIAL" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = "1" ]; do
    [ "$SECONDS" -lt "$deadline" ] || die "emulator did not finish booting in ${BOOT_TIMEOUT}s"
    if [ "$STARTED_EMULATOR" = "1" ] && ! kill -0 "$EMULATOR_PID" 2>/dev/null \
        && ! "$ADB" devices | grep -q "^$SERIAL[[:space:]]"; then
        tail -20 "$LOG_DIR/emulator.log" >&2 || true
        die "emulator exited during boot"
    fi
    sleep 2
done
log "Emulator ready"

# Animations off: Compose tests wait on idle, and transitions only slow them.
for key in window_animation_scale transition_animation_scale animator_duration_scale; do
    "$ADB" -s "$SERIAL" shell settings put global "$key" 0 >/dev/null
done

# Silence every audio stream: the app's earcons (STREAM_MUSIC take beeps and
# ACK/NACK tones, STREAM_VOICE_CALL when the call link is up) and any TTS
# playback would otherwise reach the host's speakers through the emulator's
# audio backend. Recording still works — the audio HAL keeps running, the
# streams just emit silence. Runs on both the boot and reuse paths so a
# shared emulator stays quiet. BLUE_SMART_E2E_AUDIO=1 keeps audio on.
if [ "${BLUE_SMART_E2E_AUDIO:-0}" = "1" ]; then
    log "Keeping emulator audio on (BLUE_SMART_E2E_AUDIO=1)"
else
    # 0..11 covers every public stream index (voice call..assistant); streams
    # the image lacks or refuses to mute (alarm) just fail and are skipped.
    for stream in $(seq 0 11); do
        "$ADB" -s "$SERIAL" shell cmd audio set-volume "$stream" 0 >/dev/null 2>&1 || true
        "$ADB" -s "$SERIAL" shell cmd audio adj-mute "$stream" >/dev/null 2>&1 || true
    done
fi

# ---------------------------------------------------------------- echo agent

AGENT_PORT="$("$PKEEPER" register blue-secretary/test/blue-smart-agent -f port)"
[ -n "$AGENT_PORT" ] || die "pkeeper returned no port for blue-secretary/test/blue-smart-agent"
if nc -z 127.0.0.1 "$AGENT_PORT" 2>/dev/null; then
    die "port $AGENT_PORT (blue-secretary/test/blue-smart-agent) is already in use — a stale run?"
fi

AGENT_HOME="$(mktemp -d "${TMPDIR:-/tmp}/blue-smart-e2e-home.XXXXXX")"
log "Starting echo secretary on :$AGENT_PORT (log: $LOG_DIR/agent.log)"
# HOME redirected so the user's ~/.config/blue-secretary never leaks in.
env HOME="$AGENT_HOME" BLUEDIRECTOR_HOME="$AGENT_HOME" PYTHONPATH="$REPO_ROOT" \
    "$PYTHON" "$PROJECT_ROOT/scripts/e2e_agent.py" --port "$AGENT_PORT" \
    >"$LOG_DIR/agent.log" 2>&1 &
AGENT_PID=$!

deadline=$((SECONDS + 30))
until curl -sf "http://127.0.0.1:$AGENT_PORT/agent/health" >/dev/null; do
    kill -0 "$AGENT_PID" 2>/dev/null || { tail -20 "$LOG_DIR/agent.log" >&2; die "echo secretary exited"; }
    [ "$SECONDS" -lt "$deadline" ] || die "echo secretary not healthy after 30s"
    sleep 0.5
done

"$ADB" -s "$SERIAL" reverse "tcp:$AGENT_PORT" "tcp:$AGENT_PORT" >/dev/null

# ---------------------------------------------------------------------- tests

GRADLE_ARGS=(
    connectedDevDebugAndroidTest
    "-Pandroid.testInstrumentationRunnerArguments.agentUrl=http://127.0.0.1:$AGENT_PORT"
)
if [ "$FAST" = "1" ]; then
    GRADLE_ARGS+=("-Pandroid.testInstrumentationRunnerArguments.annotation=com.bluesmart.recorder.e2e.Fast")
fi

log "Running instrumented tests on $SERIAL"
set +e
(cd "$PROJECT_ROOT" && ./gradlew "${GRADLE_ARGS[@]}" "$@")
code=$?
set -e
if [ "$code" = "0" ]; then
    log "All instrumented tests passed"
else
    echo "Report: $PROJECT_ROOT/app/build/reports/androidTests/connected/debug/flavors/dev/index.html" >&2
fi
exit "$code"
