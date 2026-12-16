#!/usr/bin/env bash
#
# blue-smart — Android dev environment setup for macOS.
#
#   scripts/setup_macos_dev_env.sh                 install JDK + Android SDK + Gradle
#   scripts/setup_macos_dev_env.sh --with-emulator also the emulator + a test AVD (~2 GB)
#   scripts/setup_macos_dev_env.sh --with-docker   also colima + docker + compose
#                                                (secretary stack docker runtimes)
#   scripts/setup_macos_dev_env.sh --uninstall     remove everything this script installed
#
# What it installs:
#   - JDK 21 via `brew install openjdk@21` (only if no JDK 17/21 is already present)
#   - Android command-line tools + SDK packages into $ANDROID_HOME
#     (default ~/Library/Android/sdk) — platform-tools (adb), platform, build-tools
#   - with --with-emulator: the `emulator` package, an API ${COMPILE_SDK} google_apis
#     system image (arm64-v8a on Apple Silicon, x86_64 on Intel) and the AVD
#     `blue-smart-test` that scripts/e2e_android.sh boots
#   - Gradle ${GRADLE_VERSION} into ~/.blue-smart-tools (used to build; the repo
#     already ships the Gradle wrapper for subsequent builds)
#   - PATH/ANDROID_HOME/JAVA_HOME block in ~/.zshrc between markers
#
# It only removes what it installed: a pre-existing SDK, JDK or .zshrc content
# outside the marked block is never touched.
#
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SDK_ROOT="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
COMPILE_SDK="35"
BUILD_TOOLS="35.0.0"
CMDLINE_TOOLS_URL="https://dl.google.com/android/repository/commandlinetools-mac-11076708_latest.zip"
GRADLE_VERSION="8.9"
GRADLE_URL="https://services.gradle.org/distributions/gradle-${GRADLE_VERSION}-bin.zip"
TOOLS_DIR="$HOME/.blue-smart-tools"
STATE_FILE="$HOME/.blue-smart-dev-env"
RC_FILE="$HOME/.zshrc"
MARK_BEGIN="# >>> blue-smart android env >>>"
MARK_END="# <<< blue-smart android env <<<"
AVD_NAME="blue-smart-test"
case "$(uname -m)" in
    arm64) EMULATOR_ABI="arm64-v8a" ;;
    *)     EMULATOR_ABI="x86_64" ;;
esac
SYSTEM_IMAGE="system-images;android-${COMPILE_SDK};google_apis;${EMULATOR_ABI}"
WITH_EMULATOR=0

log()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# ------------------------------------------------------------------ uninstall

uninstall() {
    log "Uninstalling blue-smart dev environment"

    if [ -f "$RC_FILE" ] && grep -qF "$MARK_BEGIN" "$RC_FILE"; then
        sed -i '' "/$MARK_BEGIN/,/$MARK_END/d" "$RC_FILE"
        log "Removed env block from $RC_FILE"
    fi

    # shellcheck disable=SC1090
    [ -f "$STATE_FILE" ] && . "$STATE_FILE"

    if [ "${SDK_CREATED:-0}" = "1" ] && [ -d "${SDK_ROOT_STATE:-}" ]; then
        rm -rf "$SDK_ROOT_STATE"
        log "Removed Android SDK at $SDK_ROOT_STATE"
    else
        log "Android SDK left in place (not created by this script or already gone)"
    fi

    if [ -n "${JDK_FORMULA:-}" ] && command -v brew >/dev/null 2>&1; then
        if brew uninstall "$JDK_FORMULA" 2>/dev/null; then
            log "Removed $JDK_FORMULA"
        else
            warn "Could not remove $JDK_FORMULA — remove manually if desired"
        fi
    fi

    # The AVD lives in ~/.android/avd, outside the SDK — remove it explicitly.
    if [ "${AVD_CREATED:-0}" = "1" ]; then
        rm -rf "$HOME/.android/avd/${AVD_NAME}.avd" "$HOME/.android/avd/${AVD_NAME}.ini"
        log "Removed AVD $AVD_NAME"
    fi

    if [ -d "${TOOLS_DIR_STATE:-}" ]; then
        rm -rf "$TOOLS_DIR_STATE"
        log "Removed $TOOLS_DIR_STATE"
    fi

    rm -f "$STATE_FILE"
    log "Done. Run 'exec zsh' (or open a new terminal) so PATH changes apply."
}

# -------------------------------------------------------------------- install

find_jdk() {
    local v keg
    for v in 21 17; do
        if /usr/libexec/java_home -v "$v" >/dev/null 2>&1; then
            /usr/libexec/java_home -v "$v"
            return 0
        fi
    done
    # Keg-only brew JDKs are not registered with /usr/libexec/java_home.
    # Probe the opt links directly first: `brew --prefix <keg>` fails when
    # Homebrew belongs to another macOS user.
    for keg in openjdk@21 openjdk@17 openjdk; do
        local prefix
        for prefix in /opt/homebrew/opt /usr/local/opt; do
            if [ -x "$prefix/$keg/libexec/openjdk.jdk/Contents/Home/bin/java" ]; then
                echo "$prefix/$keg/libexec/openjdk.jdk/Contents/Home"
                return 0
            fi
        done
        if command -v brew >/dev/null 2>&1 && brew --prefix "$keg" >/dev/null 2>&1; then
            local home="$(brew --prefix "$keg")/libexec/openjdk.jdk/Contents/Home"
            if [ -x "$home/bin/java" ]; then
                echo "$home"
                return 0
            fi
        fi
    done
    return 1
}

install_jdk() {
    if JAVA_HOME_FOUND="$(find_jdk)"; then
        log "JDK found: $JAVA_HOME_FOUND"
        JDK_FORMULA=""
        return
    fi
    command -v brew >/dev/null 2>&1 || die "Homebrew is required to install a JDK — see https://brew.sh"
    log "Installing OpenJDK 21 via Homebrew (needed by Gradle)…"
    brew install openjdk@21
    JDK_FORMULA="openjdk@21"
    local prefix
    prefix="$(brew --prefix openjdk@21)"
    JAVA_HOME_FOUND="$prefix/libexec/openjdk.jdk/Contents/Home"
    [ -x "$JAVA_HOME_FOUND/bin/java" ] || die "openjdk@21 installed but java not found at $JAVA_HOME_FOUND"
}

install_sdk() {
    SDK_CREATED=0
    if [ -x "$SDK_ROOT/cmdline-tools/latest/bin/sdkmanager" ]; then
        log "Android cmdline-tools already present at $SDK_ROOT"
    else
        [ -d "$SDK_ROOT" ] || SDK_CREATED=1
        local tmp
        tmp="$(mktemp -d)"
        log "Downloading Android command-line tools…"
        curl -fL --retry 3 -o "$tmp/cmdtools.zip" "$CMDLINE_TOOLS_URL"
        unzip -q "$tmp/cmdtools.zip" -d "$tmp"
        mkdir -p "$SDK_ROOT/cmdline-tools"
        mv "$tmp/cmdline-tools" "$SDK_ROOT/cmdline-tools/latest"
        rm -rf "$tmp"
    fi

    local sdkmanager="$SDK_ROOT/cmdline-tools/latest/bin/sdkmanager"
    log "Installing SDK packages (platform-tools, platform $COMPILE_SDK, build-tools)…"
    yes | "$sdkmanager" --sdk_root="$SDK_ROOT" --licenses >/dev/null 2>&1 || true
    "$sdkmanager" --sdk_root="$SDK_ROOT" \
        "platform-tools" "platforms;android-${COMPILE_SDK}" "build-tools;${BUILD_TOOLS}"
}

install_emulator() {
    AVD_CREATED="${AVD_CREATED:-0}"
    [ "$WITH_EMULATOR" = "1" ] || return 0
    local sdkmanager="$SDK_ROOT/cmdline-tools/latest/bin/sdkmanager"
    local avdmanager="$SDK_ROOT/cmdline-tools/latest/bin/avdmanager"
    log "Installing the emulator and ${SYSTEM_IMAGE} (large download the first time)…"
    "$sdkmanager" --sdk_root="$SDK_ROOT" "emulator" "$SYSTEM_IMAGE"
    if "$avdmanager" list avd -c 2>/dev/null | grep -qx "$AVD_NAME"; then
        log "AVD $AVD_NAME already exists"
    else
        log "Creating AVD ${AVD_NAME}…"
        echo no | "$avdmanager" create avd -n "$AVD_NAME" -k "$SYSTEM_IMAGE" -d pixel_6 >/dev/null
        AVD_CREATED=1
    fi
}

install_gradle() {
    GRADLE_BIN="$TOOLS_DIR/gradle-${GRADLE_VERSION}/bin/gradle"
    if [ ! -x "$GRADLE_BIN" ]; then
        log "Downloading Gradle ${GRADLE_VERSION}..."
        mkdir -p "$TOOLS_DIR"
        curl -fL --retry 3 -o "$TOOLS_DIR/gradle.zip" "$GRADLE_URL"
        unzip -q "$TOOLS_DIR/gradle.zip" -d "$TOOLS_DIR"
        rm -f "$TOOLS_DIR/gradle.zip"
    else
        log "Gradle $GRADLE_VERSION already present"
    fi

    if [ ! -f "$PROJECT_ROOT/gradle/wrapper/gradle-wrapper.jar" ]; then
        log "Generating Gradle wrapper…"
        (cd "$PROJECT_ROOT" && "$GRADLE_BIN" wrapper --gradle-version "$GRADLE_VERSION")
    fi
}

write_rc_block() {
    touch "$RC_FILE"
    if grep -qF "$MARK_BEGIN" "$RC_FILE"; then
        sed -i '' "/$MARK_BEGIN/,/$MARK_END/d" "$RC_FILE"
    fi
    {
        echo "$MARK_BEGIN"
        echo "export ANDROID_HOME=\"$SDK_ROOT\""
        echo "export ANDROID_SDK_ROOT=\"$SDK_ROOT\""
        echo "export JAVA_HOME=\"$JAVA_HOME_FOUND\""
        echo 'export PATH="$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator:$ANDROID_HOME/cmdline-tools/latest/bin:$PATH"'
        echo "$MARK_END"
    } >> "$RC_FILE"
    log "Wrote env block to $RC_FILE"
}

write_local_properties() {
    # Lets Gradle locate the SDK even without sourcing the env block.
    printf 'sdk.dir=%s\n' "$SDK_ROOT" > "$PROJECT_ROOT/local.properties"
}

write_state() {
    {
        echo "SDK_ROOT_STATE=\"$SDK_ROOT\""
        echo "SDK_CREATED=$SDK_CREATED"
        echo "JDK_FORMULA=\"${JDK_FORMULA:-}\""
        echo "TOOLS_DIR_STATE=\"$TOOLS_DIR\""
        echo "AVD_CREATED=${AVD_CREATED:-0}"
    } > "$STATE_FILE"
}

install() {
    log "Setting up blue-smart Android dev environment (project: $PROJECT_ROOT)"
    install_jdk
    export JAVA_HOME="$JAVA_HOME_FOUND"
    # Keep AVD_CREATED from an earlier run, so a rerun does not forget the AVD.
    # shellcheck disable=SC1090
    [ -f "$STATE_FILE" ] && AVD_CREATED="$(. "$STATE_FILE"; echo "${AVD_CREATED:-0}")"
    install_sdk
    install_emulator
    install_gradle
    write_rc_block
    write_local_properties
    write_state

    echo
    log "All set. Versions:"
    "$JAVA_HOME/bin/java" -version 2>&1 | head -1 | sed 's/^/    /'
    "$SDK_ROOT/platform-tools/adb" --version | head -1 | sed 's/^/    /'
    echo
    echo "Next steps:"
    echo "  1. exec zsh                          # pick up ANDROID_HOME / PATH"
    echo "  2. cd $PROJECT_ROOT && ./gradlew assembleBetaDebug"
    echo "  3. Enable Developer options + USB debugging on the phone, plug it in,"
    echo "     accept the RSA prompt, then:"
    echo "     adb install -r app/build/outputs/apk/beta/debug/app-beta-debug.apk"
    echo
    if [ "$WITH_EMULATOR" = "1" ]; then
        echo "Emulator tests: $PROJECT_ROOT/scripts/e2e_android.sh"
    else
        echo "Emulator tests need: $0 --with-emulator"
    fi
    echo "To remove everything later: $0 --uninstall"
}

install_docker() {
    # The secretary stack's docker runtimes (`runtime: docker` in
    # agent_config.yaml) need a Docker VM + the CLI + compose on the
    # host — Colima covers all three via Homebrew.
    if command -v docker >/dev/null 2>&1 \
        && { docker compose version >/dev/null 2>&1 \
            || docker-compose version >/dev/null 2>&1; }; then
        log "docker + compose already present — nothing to install"
        return 0
    fi
    command -v brew >/dev/null 2>&1 \
        || die "Homebrew is required to install docker — see https://brew.sh"
    log "Installing colima + docker + docker-compose via Homebrew…"
    brew install colima docker docker-compose
    log "Done — start the VM with 'colima start' before 'bsec docker up'"
}

WITH_DOCKER=0
for arg in "$@"; do
    case "$arg" in
        --uninstall)     uninstall; exit $? ;;
        --with-emulator) WITH_EMULATOR=1 ;;
        --with-docker)   WITH_DOCKER=1 ;;
        *)               die "unknown argument: $arg (supported: --with-emulator, --with-docker, --uninstall)" ;;
    esac
done
install
[ "$WITH_DOCKER" = "1" ] && install_docker
exit 0
