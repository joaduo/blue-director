#!/usr/bin/env bash
# launch.sh — boot the release env inside the container. Invoked by
# entrypoint.sh on boot; also the entry for `blue-launch -S|-r|-k`
# service ops (it keeps the provisioned lane's --home + user-mode flag
# via the lane state file, like docker-single/launch.sh).
#
# REAL AUTH: no BLUEDIRECTOR_NO_AUTH — service identities come from the
# PortKeeper daemon (master_key: in port_keeper.yaml lets the launcher
# mint them) and human logins verify against the vault's clients:
# entries. BLUE_WEB_CLIENT_BIND publishes the Caddy listener
# (--web-server caddy) on the container interface so the host's port
# mapping reaches it.
set -euo pipefail

# Dev mode (BLUE_DEV_SOURCE=1 — `stack.sh dev`): re-exec the mounted
# twin so orchestration edits apply without an image rebuild.
if [ "${BLUE_DEV_SOURCE:-}" = 1 ]; then
  _dev="/opt/blue/docker/release/launch.sh"
  [ "$(readlink -f "${BASH_SOURCE[0]}")" = "$_dev" ] || exec bash "$_dev" "$@"
fi

SVC_USER="${BLUE_SVC_USER:-blue}"
# The whole service tree runs as the service account — when invoked as
# root (entrypoint PID1, `docker exec` ops), drop first so every state
# file lands service-owned.
if [ "$(id -u)" = 0 ]; then
  _svc_home="$(getent passwd "$SVC_USER" | cut -d: -f6)"
  exec setpriv --reuid "$SVC_USER" --regid "$SVC_USER" --init-groups \
    env HOME="$_svc_home" USER="$SVC_USER" LOGNAME="$SVC_USER" \
    PATH="$_svc_home/.local/bin:/usr/local/bin:$PATH" "$0" "$@"
fi
# `docker exec -u <user>` doesn't set HOME/USER — derive them.
if [ "$(id -u)" != 0 ] && [ -z "${HOME:-}" ]; then
  export HOME="$(getent passwd "$(id -u)" | cut -d: -f6)" \
         USER="${USER:-$(id -un)}" LOGNAME="${LOGNAME:-$(id -un)}"
fi

export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"
export BLUE_WEB_CLIENT_BIND=0.0.0.0
# Services run inside the fat container — spawned sessions key their
# self-user checks on this marker (under the service account the
# euid-0 checks it gates simply never fire).
export BLUE_AGENT_DOCKER=1
# Never let an inherited runner/secagent URL leak in — the director's
# window env pins them to the provisioned ports anyway, but a stale
# export reaching any hand-run process is how the :8000 ad-hoc
# blue-agent incident read as a working runner.
unset BLUEBUTTON_RUNNER_URL BLUEBUTTON_SECAGENT_URL || true

# Ports are provisioned pins (pkeeper pin in provision.sh); remapping
# breaks the runner/secagent contract. Refuse `-p/--ports` outright —
# the error message the old ad-hoc :8000 sidecar produced (401) cost a
# debugging session.
for a in "$@"; do
  case "$a" in
    -p|--ports|-p=*|--ports=*)
      echo "blue-launch: port remaps (-p/--ports) are not supported in the" >&2
      echo "release image — the env's ports are provisioned keeper pins." >&2
      exit 2 ;;
  esac
done

SRC=/opt/blue
CONF="$HOME/.config/blue-director"
ENV_NAME="${BLUE_ENV:-prod}"
MODE=single
HOME_DIR="$HOME/.local/share/blue-director/$ENV_NAME"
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
  --web-server caddy \
  "${ts_flag[@]}" \
  "$@"
