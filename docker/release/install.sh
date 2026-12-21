#!/usr/bin/env bash
# install.sh — Blue Director in one container, all state in one host
# directory mounted at /data. Two commands:
#
#   bash install.sh                          # pull + boot the image
#   docker exec -it blue-director blue-setup # first-run logins/secrets
#
# Env overrides (VAR=... bash install.sh):
#   IMAGE (or arg $1)   image ref        ghcr.io/<owner>/blue-director:latest
#   NAME                container name   blue-director
#   PUBLISH             web publish      8080:5177
#   DATA_DIR            host state dir   ~/blue-director-data
#   GIT_PUBLISH         store sshd       (none; e.g. 2222:8011)
#   BLUE_ENV            inner env name   prod
#   EXTRA_ENV           extra `docker run -e` tokens (KEY=VAL or a bare
#                       KEY to forward this shell's own value)
set -e

IMAGE="${1:-${IMAGE:-ghcr.io/<owner>/blue-director:latest}}"
NAME="${NAME:-blue-director}"
PUBLISH="${PUBLISH:-8080:5177}"
DATA_DIR="${DATA_DIR:-$HOME/blue-director-data}"

mkdir -p "$DATA_DIR"

# `docker run` pulls the image on first run and fails with Docker's
# own clear error when the daemon is down or the container exists.
run=(docker run -d --init --name "$NAME" --hostname blue-director
  -p "$PUBLISH" -e "BLUE_ENV=${BLUE_ENV:-prod}" -v "$DATA_DIR:/data")
[ -z "${GIT_PUBLISH:-}" ] || run+=(-p "$GIT_PUBLISH")
for e in ${EXTRA_ENV:-}; do run+=(-e "$e"); done
"${run[@]}" "$IMAGE" >/dev/null

hostport="${PUBLISH%:*}"; hostport="${hostport##*:}"
cat <<EOF
>> $NAME booting ($IMAGE)
   state      : $DATA_DIR
   web client : http://localhost:$hostport/
   setup      : docker exec -it $NAME blue-setup
   logs       : docker logs -f $NAME
EOF
