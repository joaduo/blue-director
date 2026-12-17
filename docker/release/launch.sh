#!/usr/bin/env bash
# launch.sh — boot the release env inside the container. Invoked by
# entrypoint.sh on boot; also the entry for `blue-launch -S|-r|-k`
# service ops (it keeps the provisioned lane's --home + user-mode flag
# via the lane state file, like docker-single/launch.sh).
#
# REAL AUTH: no BLUEDIRECTOR_NO_AUTH — service identities come from the
# PortKeeper daemon (master_key: in port_keeper.yaml lets the launcher
# mint them) and human logins verify against the vault's clients:
# entries. BLUE_WEB_CLIENT_BIND publishes vite preview on the container
# interface so the host's port mapping reaches it.
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/bin:$PATH"
export BLUE_WEB_CLIENT_BIND=0.0.0.0

SRC=/opt/blue
CONF=/root/.config/blue-secretary
ENV_NAME="${BLUE_ENV:-prod}"
MODE=single
HOME_DIR="/root/.local/share/blue-secretary/$ENV_NAME"
TS_PORT=""
if [ -f "$CONF/release.env" ]; then
  . "$CONF/release.env"
  ENV_NAME="${RELEASE_ENV:-$ENV_NAME}"
  MODE="${RELEASE_MODE:-$MODE}"
  HOME_DIR="${RELEASE_HOME:-$HOME_DIR}"
  TS_PORT="${RELEASE_TS_PORT:-}"
elif [ -f "$CONF/docker-single.env" ]; then
  # provision-multi.sh (reused verbatim) writes the docker-single lane
  # file — honor it so the multi lane launches host-multi. blue-setup
  # still appends RELEASE_TS_PORT here for tailscale republish.
  . "$CONF/docker-single.env"
  ENV_NAME="${DOCKER_SINGLE_ENV:-$ENV_NAME}"
  MODE="${DOCKER_SINGLE_MODE:-$MODE}"
  HOME_DIR="${DOCKER_SINGLE_HOME:-$HOME_DIR}"
  TS_PORT="${RELEASE_TS_PORT:-}"
fi

user_flag=(--single-user)
[ "$MODE" != "multi" ] || user_flag=(--multi-user)

ts_flag=()
[ -z "$TS_PORT" ] || ts_flag=(--ts-port "$TS_PORT")

exec "$SRC/scripts/blauncher/blauncher" -e "$ENV_NAME" \
  --home "$HOME_DIR" \
  --sidecar-dir "$SRC/blue-agent" \
  --pkeeper-dir "$SRC/port-keeper" \
  --sidecar private \
  "${user_flag[@]}" \
  --supervisor daemon \
  --preview \
  "${ts_flag[@]}" \
  "$@"
