#!/usr/bin/env bash
# install.sh — pull-and-run wrapper for the release image. Host-side:
# creates the state/config bind-mount dirs, pulls the image (unless it
# already exists locally) and boots the container. Two commands total:
#
#   bash install.sh ghcr.io/<owner>/blue-director:<tag>
#   docker exec -it blue-director blue-setup
#
# Env overrides:
#   NAME           container name          (default blue-director)
#   PUBLISH        web client publish      (default 8080:5177)
#   GIT_PUBLISH    gitserver sshd publish  (default none; e.g. 2222:8011)
#   VOLUME         /data volume            (default blue-director-data)
#   BLUE_RELEASE_STATE_DIR   state binds base  (~/.local/share/blue-director)
#   BLUE_RELEASE_CONFIG_DIR  config binds base (~/.config/blue-director)
#   BLUE_ENV       inner env name          (default prod)
#   EXTRA_ENV      extra `docker run -e` entries, space-separated —
#                  KEY=VAL, or a bare KEY to forward the caller's own
#                  value (e.g. EXTRA_ENV="BLUE_WEB_CLIENT_ALLOW_HOST")
#
# Tailscale needs nothing extra on the run line — tailscaled runs in
# userspace-networking mode inside the container (no /dev/net/tun, no
# NET_ADMIN) and only joins the tailnet when you pick it in blue-setup.
set -euo pipefail

IMAGE="${1:?usage: install.sh <image> [e.g. ghcr.io/<owner>/blue-director:latest]}"
NAME="${NAME:-blue-director}"
PUBLISH="${PUBLISH:-8080:5177}"
VOLUME="${VOLUME:-blue-director-data}"
STATE_DIR="${BLUE_RELEASE_STATE_DIR:-$HOME/.local/share/blue-director}"
CONFIG_DIR="${BLUE_RELEASE_CONFIG_DIR:-$HOME/.config/blue-director}"
ENV_NAME="${BLUE_ENV:-prod}"

docker info >/dev/null 2>&1 || { echo "install: docker daemon unreachable" >&2; exit 1; }
case "$(docker inspect "$NAME" --format '{{.State.Status}}' 2>/dev/null || true)" in
  "") ;;
  *) echo "install: container '$NAME' already exists — docker rm it first" >&2; exit 1 ;;
esac

mkdir -p "$STATE_DIR/home" "$STATE_DIR/git" "$STATE_DIR/homes" \
         "$CONFIG_DIR" "$CONFIG_DIR/ssh" "$CONFIG_DIR/etc-blue/sshd" \
         "$CONFIG_DIR/tailscale"
# etc-blue must stay traversable by the in-container `git` account (its
# sshd reads authorized_keys + keeps host keys under etc-blue/sshd)
# even when the bind shows a foreign uid — 755 on the pubkeys dir,
# 700 on the host-key subdir.
chmod 700 "$STATE_DIR" "$CONFIG_DIR" "$CONFIG_DIR/ssh" \
          "$CONFIG_DIR/tailscale" "$CONFIG_DIR/etc-blue/sshd"
chmod 755 "$CONFIG_DIR/etc-blue"

docker image inspect "$IMAGE" >/dev/null 2>&1 || docker pull "$IMAGE"

run_args=(run -d --init --name "$NAME" --hostname blue-director
  -p "$PUBLISH"
  -e "BLUE_ENV=$ENV_NAME"
  -v "$STATE_DIR/home:/data/home"
  -v "$STATE_DIR/git:/data/git"
  -v "$STATE_DIR/homes:/data/homes"
  -v "$CONFIG_DIR:/data/config"
  -v "$CONFIG_DIR/ssh:/data/ssh"
  -v "$CONFIG_DIR/etc-blue:/data/etc-blue"
  -v "$CONFIG_DIR/tailscale:/data/tailscale"
  -v "$VOLUME:/data")
[ -z "${GIT_PUBLISH:-}" ] || run_args+=(-p "$GIT_PUBLISH")
# Operator-provided extras — each token becomes a `docker run -e`
# (a bare KEY forwards this shell's own value).
for e in ${EXTRA_ENV:-}; do run_args+=(-e "$e"); done
run_args+=("$IMAGE")
docker "${run_args[@]}" >/dev/null

hostport="${PUBLISH%:*}"; hostport="${hostport##*:}"
cat <<EOF
>> blue-director booting ($IMAGE)
   web client : http://localhost:$hostport/
   setup      : docker exec -it $NAME blue-setup
   logs       : docker logs -f $NAME
EOF
