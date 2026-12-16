#!/usr/bin/env bash
# launch.sh — boot the docker-single stack's inner env. Runs inside
# the container; invoked by stack.sh (and bdocker through it) on
# up/reset/reload/down/status.
#
# Lane state (docker-single.env, written by provision.sh /
# provision-multi.sh) selects the env + lane every invocation, so
# `-r env`, `-k env` and `-S` keep the provisioned --home + user-mode
# flag:
#   single — host-single: --home is the seeded env home, --single-user
#   multi  — host-multi: --home is the secretary user's workspace
#            clone, --multi-user (isolated OS accounts)
#
# The daemon supervisor backend owns lifecycle (no systemd, no screen
# session needed — detached setsid windows + pidfiles under
# ~/.cache/blue-secretary). NO_AUTH opens every gate — the inner env is
# a sandbox with no secrets; BLUE_WEB_CLIENT_BIND publishes the vite
# dev server on the container interface so the host's publish forward
# reaches it.
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/bin:$PATH"
export BLUEDIRECTOR_NO_AUTH=1
export BLUE_WEB_CLIENT_BIND=0.0.0.0

CONF=/root/.config/blue-secretary
ENV_NAME="${DS_ENV:-leg}"
MODE=single
HOME_DIR="/root/.local/share/blue-secretary/$ENV_NAME"
if [ -f "$CONF/docker-single.env" ]; then
  . "$CONF/docker-single.env"
  ENV_NAME="${DOCKER_SINGLE_ENV:-$ENV_NAME}"
  MODE="${DOCKER_SINGLE_MODE:-$MODE}"
  HOME_DIR="${DOCKER_SINGLE_HOME:-$HOME_DIR}"
fi

user_flag=(--single-user)
[ "$MODE" != "multi" ] || user_flag=(--multi-user)

exec /src/scripts/blauncher/blauncher -e "$ENV_NAME" \
  --home "$HOME_DIR" \
  --sidecar-dir /src/blue-agent \
  --pkeeper-dir /src/port-keeper \
  --sidecar private \
  "${user_flag[@]}" \
  --supervisor daemon \
  "$@"
