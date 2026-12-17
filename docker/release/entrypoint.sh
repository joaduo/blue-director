#!/usr/bin/env bash
# entrypoint.sh — PID1 of the release image. `serve` (default) boots
# the whole stack; any other command is exec'd as-is, so:
#
#   docker run ghcr.io/<owner>/blue-director            # boot the stack
#   docker exec -it <c> blue-setup                      # first-run setup
#   docker exec -it <c> bash                            # shell
#   docker run <image> blue-setup --dry-run             # one-shot ops
#
# Boot = provision (idempotent, seeds the /data volume) + tailscaled
# (userspace networking — no /dev/net/tun needed; harmless when the
# node isn't logged in yet) + the real launcher (daemon supervisor,
# vite preview bundle). PID1 then parks and translates SIGTERM into a
# graceful env teardown.
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/bin:$PATH"
SRC=/opt/blue
CONF=/root/.config/blue-secretary
ENV_NAME="${BLUE_ENV:-prod}"

case "${1:-serve}" in
  serve) ;;
  *)
    exec "$@"
    ;;
esac

shutdown() {
  echo ">> stopping blue-director"
  blue-launch -k env >/dev/null 2>&1 || true
  pkill -x tailscaled 2>/dev/null || true
  kill "$SLEEP_PID" 2>/dev/null || true
  exit 0
}
trap shutdown TERM INT

echo ">> provisioning (env $ENV_NAME)"
blue-provision

# tailscaled — userspace networking works unprivileged inside a
# container (no /dev/net/tun, no NET_ADMIN) and still serves
# `tailscale serve` for inbound tailnet access. State persists on
# /data/tailscale.
if command -v tailscaled >/dev/null 2>&1; then
  if ! pgrep -x tailscaled >/dev/null 2>&1; then
    tailscaled --state=/var/lib/tailscale/tailscaled.state \
      --socket=/var/run/tailscale/tailscaled.sock \
      --tun=userspace-networking \
      >/data/logs/tailscaled.log 2>&1 &
  fi
fi

echo ">> launching env $ENV_NAME"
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

sleep infinity & SLEEP_PID=$!
wait "$SLEEP_PID"
