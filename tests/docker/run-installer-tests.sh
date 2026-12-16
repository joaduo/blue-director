#!/usr/bin/env bash
# run-installer-tests.sh — container-side stage runner for the Ubuntu
# installer Docker harness. Invoked as the fixture user's entrypoint by
# scripts/e2e/test_install_docker.sh; never run on the host.
#
#   run-installer-tests.sh --tests install,repeat,unit,build,lifecycle \
#       [--expect-arch aarch64|x86_64] [--report-dir DIR]
#
# Stage names: install repeat unit build lifecycle e2e android android-build.
# 'android'/'android-build' assume --with-android prerequisites and only
# make sense on x86_64; the host runner enforces that boundary.
set -uo pipefail

APP="$HOME/blue-secretary"
REPORT_DIR="${REPORT_DIR:-/report}"
TESTS="install"
EXPECT_ARCH=""

while [ $# -gt 0 ]; do
    case "$1" in
        --tests) TESTS="$2"; shift 2 ;;
        --expect-arch) EXPECT_ARCH="$2"; shift 2 ;;
        --report-dir) REPORT_DIR="$2"; shift 2 ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
done
mkdir -p "$REPORT_DIR"

export PATH="$HOME/.local/bin:$PATH"

SUMMARY="$REPORT_DIR/summary.txt"
: > "$SUMMARY"
FAILED=0

stage_log() { echo "$REPORT_DIR/$1.log"; }

run_stage() {
    local name="$1" fn="$2"
    echo "===== stage: $name ====="
    # Each stage runs in a fresh bash -e subprocess so an early failing
    # command aborts the stage (errexit is suppressed inside functions
    # called from an if condition).
    if bash -o errexit -c "$fn" > "$(stage_log "$name")" 2>&1; then
        echo "$name: pass" | tee -a "$SUMMARY"
    else
        local rc=$?
        echo "$name: fail (exit $rc)" | tee -a "$SUMMARY"
        tail -40 "$(stage_log "$name")"
        FAILED=1
    fi
}

record_env() {
    {
        echo "uname: $(uname -s) $(uname -m)"
        echo "os: $(. /etc/os-release && echo "$PRETTY_NAME")"
        echo "user: $(id -un) uid=$(id -u) home=$HOME"
        echo "app rev: $(git -C "$APP" rev-parse HEAD 2>/dev/null || echo none)"
        echo "requested stages: $TESTS"
    } > "$REPORT_DIR/environment.txt"
}

assert_baseline() {
    . /etc/os-release
    [ "$ID" = ubuntu ] && [ "$VERSION_ID" = 26.04 ] || {
        echo "expected Ubuntu 26.04, found $PRETTY_NAME"; return 1; }
    [ -n "$EXPECT_ARCH" ] || { echo "--expect-arch not provided"; return 1; }
    [ "$(uname -m)" = "$EXPECT_ARCH" ] || {
        echo "expected arch $EXPECT_ARCH, found $(uname -m)"; return 1; }
    [ "$(id -u)" != 0 ] || { echo "must run as non-root"; return 1; }
    [ -w "$HOME" ] && [ -w "$APP" ] || { echo "HOME/app not writable"; return 1; }
    [ ! -e "$APP/host-should-not-exist.sentinel" ] || {
        echo "host sentinel leaked into snapshot"; return 1; }
    dpkg -l > "$REPORT_DIR/packages-before.txt" 2>/dev/null || true
    command -v sudo >/dev/null
}

stage_install() {
    bash "$APP/scripts/install" --setup-linux --yes
    bash "$APP/scripts/install" --check
    uv --version; node --version; pnpm --version
    (cd "$APP" && .venv/bin/python -c 'import bsec, bluedirector; print("imports ok")')
    (cd "$APP" && .venv/bin/python -c 'import bsec; assert "darwin" not in __import__("sys").platform')
    for link in pkeeper bsec bagent bdirector devservers; do
        [ -e "$HOME/.local/bin/$link" ] || { echo "missing ~/.local/bin/$link"; return 1; }
    done
    # Fresh minimal shell must resolve tools via the documented PATH.
    env -i HOME="$HOME" PATH="$HOME/.local/bin:/usr/bin:/bin" \
        bash -c 'command -v uv node pnpm bdirector pkeeper'
}

stage_repeat() {
    cfg="$HOME/.config/blue-secretary/dev.agent_config.yaml"
    marker="${XDG_DATA_HOME:-$HOME/.local/share}/blue-secretary/dev/AGENTS.md"
    [ -f "$cfg" ] || { echo "no config to preserve"; return 1; }
    printf '\n# docker-repeat-probe\n' >> "$cfg"
    printf '\nrepeat-probe\n' >> "$marker"
    bash "$APP/scripts/install" --yes --setup-linux
    grep -q docker-repeat-probe "$cfg"
    grep -q repeat-probe "$marker"
    bash "$APP/scripts/install" --check
}

stage_unit() {
    # The installer regression suite only; the full tests/ tree carries
    # macOS-specific coverage and the harness tests need a git repo,
    # neither of which exists in the application snapshot.
    (cd "$APP" && .venv/bin/python -m unittest tests.test_linux_install)
}

stage_build() {
    cd "$APP/blueclient"
    [ -d node_modules ] || npm ci
    npm run build
}

port_of() { pkeeper register blue-secretary dev "$1" --field port; }

wait_http() {
    local url="$1" tries="${2:-60}"
    while [ "$tries" -gt 0 ]; do
        curl -sf --max-time 2 -o /dev/null "$url" && return 0
        sleep 2; tries=$((tries - 1))
    done
    echo "timeout waiting for $url"; return 1
}

stage_lifecycle() {
    bdirector -dev --echo --no-tailscale
    local agent client sidecar secagent pk probe events tries
    agent=$(port_of blue-director); client=$(port_of blue-web-client)
    sidecar=$(port_of blue-agent); secagent=$(port_of blue-agent-secretary)
    # Port Keeper daemon port is fixed by run_blue_director.sh (PKEEPER_PORT=3000).
    pk=3000
    {
        wait_http "http://127.0.0.1:$agent/health"
        wait_http "http://127.0.0.1:$client/"
        wait_http "http://127.0.0.1:$sidecar/docs"
        wait_http "http://127.0.0.1:$secagent/docs"
        [ -z "$pk" ] || wait_http "http://127.0.0.1:$pk/healthz"
    } || { bdirector -dev -S || true; return 1; }
    bdirector -dev -S
    # Deterministic echo reply through the REST contract: the verbatim
    # text must come back as an agent-role message, not just the prompt.
    local probe="docker-echo-$RANDOM$RANDOM" found=1 tries=30
    curl -sf -X POST "http://127.0.0.1:$agent/conversations/current/prompt" \
        -H 'Content-Type: application/json' \
        -d "{\"text\": \"$probe\", \"source\": \"docker-test\"}" >/dev/null
    while [ "$tries" -gt 0 ]; do
        if curl -sf "http://127.0.0.1:$agent/conversations/current/events?after=0&kinds=agent_message" \
            | "$APP/.venv/bin/python" -c '
import json, sys
probe = sys.argv[1]
body = json.load(sys.stdin)
events = body.get("events", body) if isinstance(body, dict) else body
ok = any(probe in (e.get("text") or "") for e in events)
sys.exit(0 if ok else 1)' "$probe"; then
            found=0; break
        fi
        sleep 2; tries=$((tries - 1))
    done
    [ "$found" = 0 ] || { echo "echo probe never answered by an agent msg"; return 1; }
    bdirector -dev -k env
    # Ports recorded by the keeper must be released after teardown.
    if curl -sf --max-time 2 -o /dev/null "http://127.0.0.1:$agent/health"; then
        echo "agent still listening after --kill"; return 1
    fi
    bdirector -dev --echo --no-tailscale
    wait_http "http://127.0.0.1:$agent/health"
    bdirector -dev -k env
}

stage_e2e() {
    sudo -n apt-get update
    sudo -n apt-get install -y --no-install-recommends chromium-browser 2>/dev/null \
        || sudo -n apt-get install -y --no-install-recommends libnss3 libatk1.0-0t64 libatk-bridge2.0-0t64 libcups2t64 libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxrandr2 libgbm1 libasound2t64 libpangocairo-1.0-0 libgtk-3-0t64
    cd "$APP/blueclient"
    npx playwright install chromium
    "$APP/scripts/e2e/e2e.sh" --fast
}

stage_android() {
    [ "$(uname -m)" = x86_64 ] || {
        echo "android stage requires linux/amd64 (found $(uname -m))"; return 1; }
    # Under Rosetta/QEMU emulation, distro python3 postinst byte-compiles
    # (py3compile) segfault nondeterministically; apt resume via --fix-broken
    # plus an installer rerun is honest recovery, bounded at 3 attempts.
    local attempt=1
    until bash "$APP/scripts/install" --with-android --yes; do
        attempt=$((attempt + 1))
        [ "$attempt" -le 3 ] || return 1
        echo "install attempt $attempt after apt failure (emulated postinst?)"
        sudo -n dpkg --configure -a || true
        sudo -n apt-get install -f -y || true
    done
    bash "$APP/blue-smart/scripts/setup_linux_dev_env.sh"
    sdk="${ANDROID_HOME:-$HOME/Android/Sdk}"
    [ -x "$sdk/cmdline-tools/latest/bin/sdkmanager" ] || {
        echo "sdkmanager missing"; return 1; }
    [ ! -f "$sdk/licenses/android-sdk-license" ] || {
        echo "licenses must not be auto-accepted"; return 1; }
}

stage_android_build() {
    [ -t 0 ] || { echo "android-build needs a terminal (docker run -t)"; return 1; }
    bash "$APP/blue-smart/scripts/setup_linux_dev_env.sh" --accept-licenses
    sdk="${ANDROID_HOME:-$HOME/Android/Sdk}"
    if [ ! -f "$sdk/licenses/android-sdk-license" ]; then
        echo "licenses declined — skipping APK build"; return 0
    fi
    cd "$APP/blue-smart"
    JAVA_HOME="${JAVA_HOME:-$(dirname "$(dirname "$(readlink -f "$(command -v javac)")")")}" \
        ANDROID_HOME="$sdk" ./gradlew assembleDebug
}

export APP REPORT_DIR EXPECT_ARCH
export -f assert_baseline stage_install stage_repeat stage_unit \
    stage_build stage_lifecycle stage_e2e stage_android \
    stage_android_build port_of wait_http

record_env
IFS=',' read -ra selected <<< "$TESTS"
for stage in "${selected[@]}"; do
    case "$stage" in
        install)
            run_stage baseline assert_baseline
            run_stage install stage_install ;;
        repeat)  run_stage repeat stage_repeat ;;
        unit)    run_stage unit stage_unit ;;
        build)   run_stage build stage_build ;;
        lifecycle) run_stage lifecycle stage_lifecycle ;;
        e2e)     run_stage e2e stage_e2e ;;
        android) run_stage android stage_android ;;
        android-build) run_stage android-build stage_android_build ;;
        *) echo "$stage: unknown stage" | tee -a "$SUMMARY"; FAILED=1 ;;
    esac
done

echo "== summary =="
cat "$SUMMARY"
[ "$FAILED" = 0 ]
