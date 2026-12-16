#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ANDROID=0
YES=0
for arg in "$@"; do
    case "$arg" in
        --android) ANDROID=1 ;;
        --yes) YES=1 ;;
        -h|--help)
            echo "Usage: $0 [--android] [--yes]"
            echo "Install Ubuntu 26.04 prerequisites (x86_64/aarch64); --android adds JDK/SDK tools (x86_64 only)."
            echo "--yes approves OS package installation, not Android licenses."
            exit 0 ;;
        *) echo "Unknown option: $arg" >&2; exit 1 ;;
    esac
done

[ "$(uname -s)" = Linux ] || {
    echo "Only Ubuntu 26.04 on Linux is supported." >&2; exit 1;
}
arch="$(uname -m)"
case "$arch" in
    x86_64|aarch64) ;;
    *) echo "Only Ubuntu 26.04 on x86_64 or aarch64 is supported (found $arch)." >&2; exit 1 ;;
esac
if [ "$ANDROID" = 1 ] && [ "$arch" != x86_64 ]; then
    echo "Android tooling requires Linux x86_64; run without --android on $arch." >&2; exit 1
fi
. /etc/os-release
[ "${ID:-}" = ubuntu ] && [ "${VERSION_ID:-}" = 26.04 ] || {
    echo "Only Ubuntu 26.04 is supported (found ${PRETTY_NAME:-unknown})." >&2; exit 1;
}
[ "$(id -u)" != 0 ] || { echo "Run as your regular user, not root or sudo." >&2; exit 1; }
command -v sudo >/dev/null || { echo "sudo is required." >&2; exit 1; }

packages=(git curl ca-certificates screen lsof nodejs npm pipx libportaudio2 libsndfile1
          libopus0 ffmpeg docker.io docker-compose-v2)
[ "$ANDROID" = 0 ] || packages+=(openjdk-21-jdk-headless unzip)
printf 'OS packages: %s\n' "${packages[*]}"
echo "uv and pnpm will use Ubuntu packages when available, otherwise user-level installs."
if [ "$YES" = 0 ]; then
    read -r -p "Install these prerequisites using sudo? [y/N] " answer
    case "$answer" in y|Y|yes|YES) ;; *) echo "Cancelled."; exit 1 ;; esac
fi
sudo -v
sudo -n apt-get update
for tool in uv pnpm; do
    if apt-cache policy "$tool" | awk '/Candidate:/ {found=($2 != "(none)")} END {exit !found}'; then
        packages+=("$tool")
    fi
done
sudo -n apt-get install -y "${packages[@]}"
export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
    pipx install 'uv==0.13.5'
fi
node -e 'const [a,b]=process.versions.node.split(".").map(Number); if (!((a===20&&b>=19)||(a===22&&b>=12)||a>22)) {console.error("Node 20.19+ or 22.12+ is required by Vite; install a compatible Node release.");process.exit(1)}'
if ! command -v pnpm >/dev/null 2>&1; then
    npm install --global --prefix "$HOME/.local" pnpm@10.20.0
fi
uv --version
node --version
pnpm --version
# Docker runtimes (`runtime: docker` in agent_config.yaml) need the
# daemon reachable as this user — add it to the docker group once.
if ! id -nG "$USER" | tr ' ' '\n' | grep -qx docker; then
    sudo -n usermod -aG docker "$USER"
    echo "Added $USER to the docker group — log out and back in (or newgrp docker) before 'bsec docker up'."
fi
if [ "$ANDROID" = 1 ]; then
    bash "$ROOT/blue-smart/scripts/setup_linux_dev_env.sh"
fi
printf '\nPrerequisites ready. Next: export PATH="$HOME/.local/bin:$PATH"\n'
echo "Then run: $ROOT/scripts/install"
