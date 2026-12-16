#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SDK_ROOT="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-$HOME/Android/Sdk}}"
ACCEPT=0
WRITE_BASHRC=0
for arg in "$@"; do
    case "$arg" in
        --accept-licenses) ACCEPT=1 ;;
        --write-bashrc) WRITE_BASHRC=1 ;;
        -h|--help)
            echo "Usage: $0 [--accept-licenses] [--write-bashrc]"
            echo "Install Linux Android command-line tools; SDK packages require accepted licenses."
            echo "--accept-licenses opens Google's interactive license review, then installs SDK packages."
            echo "--write-bashrc adds one managed environment block to ~/.bashrc."
            exit 0 ;;
        *) echo "Unknown option: $arg" >&2; exit 1 ;;
    esac
done
[ "$(uname -s)" = Linux ] && [ "$(uname -m)" = x86_64 ] || {
    echo "Android setup supports Linux x86_64 only." >&2; exit 1;
}
[ "$(id -u)" != 0 ] || { echo "Run as your regular user, not root." >&2; exit 1; }
for cmd in java javac curl unzip sha256sum; do
    command -v "$cmd" >/dev/null || {
        echo "Missing $cmd. Run scripts/setup/setup_linux_dev_env.sh --android first." >&2; exit 1;
    }
done
if [ -z "${JAVA_HOME:-}" ]; then
    JAVA_HOME="$(dirname "$(dirname "$(readlink -f "$(command -v javac)")")")"
fi
export JAVA_HOME
java_version="$("$JAVA_HOME/bin/javac" -version 2>&1)"
case "$java_version" in
    'javac 17.'*|'javac 21.'*) ;;
    *) echo "JDK 17 or 21 is required; set JAVA_HOME (found $java_version)." >&2; exit 1 ;;
esac
case "$SDK_ROOT" in /*) ;; *) echo "ANDROID_HOME must be absolute." >&2; exit 1 ;; esac
export ANDROID_HOME="$SDK_ROOT" ANDROID_SDK_ROOT="$SDK_ROOT"
SDKMANAGER="$SDK_ROOT/cmdline-tools/latest/bin/sdkmanager"
if [ ! -x "$SDKMANAGER" ]; then
    [ ! -e "$SDK_ROOT/cmdline-tools/latest" ] || {
        echo "Existing incomplete cmdline-tools/latest; repair it manually before retrying." >&2; exit 1;
    }
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    curl -fL --retry 3 -o "$tmp/tools.zip" \
        https://dl.google.com/android/repository/commandlinetools-linux-11076708_latest.zip
    printf '%s  %s\n' 2d2d50857e4eb553af5a6dc3ad507a17adf43d115264b1afc116f95c92e5e258 "$tmp/tools.zip" | sha256sum -c -
    unzip -q "$tmp/tools.zip" -d "$tmp"
    mkdir -p "$SDK_ROOT/cmdline-tools"
    mv "$tmp/cmdline-tools" "$SDK_ROOT/cmdline-tools/latest"
fi
if [ "$ACCEPT" = 1 ]; then
    "$SDKMANAGER" --sdk_root="$SDK_ROOT" --licenses
fi
if [ -f "$SDK_ROOT/licenses/android-sdk-license" ]; then
    "$SDKMANAGER" --sdk_root="$SDK_ROOT" \
        platform-tools 'platforms;android-35' 'build-tools;35.0.0' < /dev/null
else
    echo "Command-line tools installed. SDK packages require Google's Android license acceptance."
    echo "Continue with: bash $0 --accept-licenses"
fi
if [ ! -e "$PROJECT_ROOT/local.properties" ]; then
    escaped="${SDK_ROOT//\\/\\\\}"
    escaped="${escaped// /\\ }"
    escaped="${escaped//:/\\:}"
    printf 'sdk.dir=%s\n' "$escaped" > "$PROJECT_ROOT/local.properties"
else
    echo "Preserved local.properties; ensure its sdk.dir matches $SDK_ROOT."
fi
if [ "$WRITE_BASHRC" = 1 ]; then
    begin='# >>> blue-smart linux android env >>>'
    end='# <<< blue-smart linux android env <<<'
    rc="$HOME/.bashrc"
    touch "$rc"
    if grep -qF "$begin" "$rc"; then
        echo "Existing Android Bash block preserved; edit ~/.bashrc if paths changed."
    else
        {
            printf '\n%s\n' "$begin"
            printf 'export ANDROID_HOME=%q\n' "$SDK_ROOT"
            printf 'export ANDROID_SDK_ROOT=%q\n' "$SDK_ROOT"
            printf 'export JAVA_HOME=%q\n' "$JAVA_HOME"
            echo 'export PATH="$ANDROID_HOME/platform-tools:$ANDROID_HOME/cmdline-tools/latest/bin:$PATH"'
            echo "$end"
        } >> "$rc"
    fi
fi
printf '\nBuild after accepting licenses: cd %q && JAVA_HOME=%q ANDROID_HOME=%q ./gradlew assembleDebug\n' "$PROJECT_ROOT" "$JAVA_HOME" "$SDK_ROOT"
echo "No USB rules, emulator, or shell changes are installed unless explicitly requested."
