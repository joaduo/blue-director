#!/usr/bin/env bash
# entrypoint.sh — PID1 of the release image. `serve` (default) boots
# the whole stack; any other command is exec'd as-is, so:
#
#   docker run ghcr.io/<owner>/blue-director            # boot the stack
#   docker exec -it <c> blue-setup                      # first-run setup
#   docker exec -it <c> bash                            # shell
#   docker run <image> blue-setup --dry-run             # one-shot ops
#
# Boot = provision (idempotent, seeds + re-owns the /data volume — the
# only root phase) + tailscaled + the real launcher (daemon
# supervisor, Caddy-served web bundle), both under the `blue` service
# account. PID1 stays root — only to translate SIGTERM into a graceful
# env teardown (blue-launch self-drops back to the service account).
set -euo pipefail

# Dev mode (BLUE_DEV_SOURCE=1 — `stack.sh dev`): the checkout is mounted
# over /opt/blue; re-exec the mounted twin so orchestration edits apply
# without an image rebuild.
if [ "${BLUE_DEV_SOURCE:-}" = 1 ]; then
  _dev="/opt/blue/docker/release/entrypoint.sh"
  [ "$(readlink -f "${BASH_SOURCE[0]}")" = "$_dev" ] || exec bash "$_dev" "$@"
fi

export PATH="/usr/local/bin:$PATH"
SRC=/opt/blue
SVC_USER="${BLUE_SVC_USER:-blue}"
SVC_HOME="$(getent passwd "$SVC_USER" | cut -d: -f6)"
[ -n "$SVC_HOME" ] || { echo "entrypoint: no such user '$SVC_USER'" >&2; exit 1; }
CONF="$SVC_HOME/.config/blue-director"
ENV_NAME="${BLUE_ENV:-prod}"

# as_svc CMD... — run a command as the service account with its full
# env (init-groups keeps the blueagents membership dispatch needs).
as_svc() {
  setpriv --reuid "$SVC_USER" --regid "$SVC_USER" --init-groups \
    env HOME="$SVC_HOME" USER="$SVC_USER" LOGNAME="$SVC_USER" \
    PATH="$SVC_HOME/.local/bin:/usr/local/bin:$PATH" "$@"
}

case "${1:-serve}" in
  serve) ;;
  *)
    exec "$@"
    ;;
esac

shutdown() {
  echo ">> stopping blue-director"
  kill "$WATCHDOG_PID" 2>/dev/null || true
  blue-launch -k env >/dev/null 2>&1 || true
  pkill -x tailscaled 2>/dev/null || true
  kill "$SLEEP_PID" 2>/dev/null || true
  exit 0
}
trap shutdown TERM INT
WATCHDOG_PID="" SLEEP_PID=""

echo ">> provisioning (env $ENV_NAME)"
blue-provision

# Dev mode: the toolchain dirs are named cache volumes shadowing the
# mount — empty on the first dev boot (the .dockerignore keeps them out
# of the image). Populate them once; later boots skip straight to launch.
if [ "${BLUE_DEV_SOURCE:-}" = 1 ] \
   && ! "$SRC/.venv/bin/python" -c 'pass' >/dev/null 2>&1; then
  echo ">> dev mode: populating toolchain volumes (first boot — sync all)"
  # The mounted copy directly — the image's blue-sync may predate it.
  # Stages drop to the service account where the checkout needs it.
  "$SRC/docker/release/sync.sh" all
fi

# tailscaled — userspace networking works unprivileged inside a
# container (no /dev/net/tun, no NET_ADMIN) and still serves
# `tailscale serve` for inbound tailnet access. Runs as the service
# account; state persists on /data/tailscale, the socket dir is
# service-owned /run/tailscale.
if command -v tailscaled >/dev/null 2>&1; then
  if ! pgrep -x tailscaled >/dev/null 2>&1; then
    as_svc tailscaled --state=/var/lib/tailscale/tailscaled.state \
      --socket=/var/run/tailscale/tailscaled.sock \
      --tun=userspace-networking \
      >/data/logs/tailscaled.log 2>&1 &
  fi
fi

echo ">> launching env $ENV_NAME (as $SVC_USER)"
blue-launch

# Wait for the director to answer — bounded, boot continues either way
# (the banner prints diagnostics either way).
i=0
while [ $i -lt 120 ]; do
  if curl -sf --max-time 2 http://127.0.0.1:8766/health >/dev/null 2>&1; then
    break
  fi
  sleep 1; i=$((i + 1))
done

cat <<EOF

====================================================================
 Blue Director is up (env $ENV_NAME)
   web client : http://localhost:5177/   (publish it with -p HOST:5177)
   director   : http://localhost:8766/health
   gitserver  : ssh://git@127.0.0.1:${BLUE_GIT_PORT:-8011}/<repo>.git
 First run  : docker exec -it <container> blue-setup
 Logs       : docker logs <container>  or  /data/logs/
====================================================================
EOF
curl -sf --max-time 2 http://127.0.0.1:8766/health \
  || echo "warning: director /health not answering yet — see /data/logs/"

# Service watchdog — the daemon supervisor launches each window as a
# detached process; nothing respawns a dead one (a clean `wk` shutdown
# once left the env serving 401s with no signal). Every 30s: while the
# env session lives, probe the API services and relaunch any that
# dropped (`blue-launch -s` is a no-op for running services and refuses
# foreign port holders). A deliberate `blue-launch -k env` makes the
# session vanish — the watchdog exits rather than fight the teardown.
# Runs as the service account — the screen-session run dir it probes
# lives in the service home.
as_svc env ENV_NAME="$ENV_NAME" CONF="$CONF" bash -c '
  export SCREEN_STACK_RUN_DIR="$HOME/.cache/blue-director/screen-sessions"
  SS_LIB="$HOME/.local/lib/screen_stack.sh"
  [ -f "$SS_LIB" ] || exit 0
  . "$SS_LIB"
  # Resolve the session env the way launch.sh does — the lane files
  # can override BLUE_ENV (multi lane).
  SENV="$ENV_NAME"
  if [ -f "$CONF/release.env" ]; then
    . "$CONF/release.env"; SENV="${RELEASE_ENV:-$SENV}"
  elif [ -f "$CONF/docker-single.env" ]; then
    . "$CONF/docker-single.env"; SENV="${DOCKER_SINGLE_ENV:-$SENV}"
  fi
  while :; do
    sleep 30
    screen_stack_session_exists "bluebutton-$SENV" || exit 0
    for svc in pk dr wk sec web; do
      if ! blue-launch -S "$svc" >/dev/null 2>&1; then
        echo "watchdog: $svc down — restarting (blue-launch -s $svc)" >&2
        blue-launch -s "$svc" >/dev/null 2>&1 \
          || echo "watchdog: $svc restart failed — see /data/logs/" >&2
      fi
    done
  done
' &
WATCHDOG_PID=$!

sleep infinity & SLEEP_PID=$!
wait "$SLEEP_PID"
