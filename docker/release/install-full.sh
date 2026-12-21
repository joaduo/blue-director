#!/usr/bin/env bash
# install-full.sh — guided Blue Director bootstrap. The hand-holding
# twin of install.sh: checks docker is there, waits for the stack to
# come up, then opens the interactive first-run setup. This is the
# script the `curl | bash` one-liner runs.
#
#   curl -fsSL <raw>/install-full.sh | bash
#   bash install-full.sh [--dir DIR] [IMAGE] [DIR]
#
# All state lives in ONE host dir mounted at /data — pick it with
# --dir DIR, the second positional, or the DATA_DIR env var (the same
# knob; default ~/blue-director-data). A fresh dir is a clean install;
# an existing dir is a full state reuse.
#
# Env overrides (VAR=... bash install-full.sh):
#   IMAGE (or arg $1)   image ref        ghcr.io/joaduo/blue-director:latest
#   NAME                container name   blue-director
#   PUBLISH             web publish      8080:5177
#   DATA_DIR            host state dir   ~/blue-director-data (= --dir)
#   GIT_PUBLISH         store sshd       (none; e.g. 2222:8011)
#   BLUE_ENV            inner env name   prod
#   EXTRA_ENV           extra `docker run -e` tokens (KEY=VAL or a bare
#                       KEY to forward this shell's own value)
set -e

IMAGE="${IMAGE:-ghcr.io/joaduo/blue-director:latest}"
NAME="${NAME:-blue-director}"
PUBLISH="${PUBLISH:-8080:5177}"
DATA_DIR="${DATA_DIR:-$HOME/blue-director-data}"

pos=0
while [ $# -gt 0 ]; do
  case "$1" in
    --dir)    DATA_DIR="${2:?--dir needs a path}"; shift ;;
    --dir=*)  DATA_DIR="${1#--dir=}" ;;
    -h|--help)
      [ ! -f "${BASH_SOURCE[0]}" ] \
        || sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    -*)       echo "install: unknown option '$1'" >&2; exit 1 ;;
    *)        case "$pos" in
                0) IMAGE="$1" ;;
                1) DATA_DIR="$1" ;;
                *) echo "install: unexpected argument '$1'" >&2; exit 1 ;;
              esac
              pos=$((pos + 1)) ;;
  esac
  shift
done

command -v docker >/dev/null 2>&1 \
  || { echo "install: docker not found — get it at https://docs.docker.com/get-docker/" >&2; exit 1; }
docker info >/dev/null 2>&1 \
  || { echo "install: docker daemon unreachable — start it first" >&2; exit 1; }

mkdir -p "$DATA_DIR"
# A relative -v source would silently become a named volume — the dir
# is a host path, pin it absolute.
DATA_DIR="$(cd "$DATA_DIR" && pwd)"

run=(docker run -d --init --name "$NAME" --hostname blue-director
  -p "$PUBLISH" -e "BLUE_ENV=${BLUE_ENV:-prod}" -v "$DATA_DIR:/data")
[ -z "${GIT_PUBLISH:-}" ] || run+=(-p "$GIT_PUBLISH")
for e in ${EXTRA_ENV:-}; do run+=(-e "$e"); done
"${run[@]}" "$IMAGE" >/dev/null

hostport="${PUBLISH%:*}"; hostport="${hostport##*:}"
echo ">> $NAME booting ($IMAGE) — waiting for the director"
i=0
until docker exec "$NAME" curl -sf --max-time 2 \
      http://127.0.0.1:8766/health >/dev/null 2>&1 \
      || [ "$i" -ge 90 ]; do sleep 2; i=$((i + 1)); done

cat <<EOF
>> $NAME is up
   state      : $DATA_DIR
   web client : http://localhost:$hostport/
   logs       : docker logs -f $NAME
EOF
docker exec -it "$NAME" blue-setup \
  || echo ">> setup needs a terminal — run: docker exec -it $NAME blue-setup"
