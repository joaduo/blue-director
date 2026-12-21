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
#
# At the end it offers to install itself as `blue` into ~/.local/bin —
# TTY runs get a y/N prompt, piped ones just print the one-liner.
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

# ---------------------------------------------------------------------
# Self-install offer — put this script on PATH as `blue` so upgrades
# and re-runs are just `blue` / `blue --dir …`. Runs last and can never
# fail the install: every path below returns 0.
BLUE_RAW_URL="https://raw.githubusercontent.com/joaduo/blue-director/main/docker/release/install-full.sh"
BLUE_BINDIR="$HOME/.local/bin"

on_path() { case ":$PATH:" in *":$1:"*) return 0 ;; esac; return 1; }

first_writable_path_dir() {
  local d IFS=:
  for d in $PATH; do
    [ -d "$d" ] && [ -w "$d" ] && { echo "$d"; return; }
  done
}

offer_blue_command() {
  local target="$BLUE_BINDIR/blue"
  local hint="curl -fsSL $BLUE_RAW_URL -o $target && chmod +x $target"

  if [ ! -t 0 ]; then
    # curl|bash: stdin is the pipe — no prompt, and the script's own
    # file isn't reachable ($0 is `bash`), so the recipe re-downloads.
    echo ">> tip: keep this installer on PATH as 'blue':"
    echo ">>   $hint"
    on_path "$BLUE_BINDIR" || echo ">>   (then add $BLUE_BINDIR to PATH)"
    return 0
  fi

  # Real-file mode only — verify it is this script before copying
  # (a cwd file named 'bash' must not be picked up in pipe mode).
  local src=""
  if [ -f "${BASH_SOURCE[0]}" ] \
     && grep -q 'install-full.sh' "${BASH_SOURCE[0]}" 2>/dev/null; then
    src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
  fi

  local existing note=""
  existing="$(command -v blue 2>/dev/null || true)"
  if [ -n "$existing" ]; then
    if [ "$existing" != "$target" ]; then
      note=" — 'blue' already exists at $existing"
    elif [ -n "$src" ] && ! cmp -s "$src" "$target" 2>/dev/null; then
      note=" — replaces a different 'blue' already at $target"
    fi
  fi
  printf ">> add this installer to PATH as 'blue' (%s)%s? [y/N] " \
    "$target" "$note"
  local ans=""
  read -r ans || true
  case "$ans" in
    y|Y|yes|Yes|YES) ;;
    *) echo ">> skipped — add it anytime:"; echo ">>   $hint"; return 0 ;;
  esac

  if [ -z "$src" ]; then
    # Piped script on a TTY stdin — rare, but don't copy blindly:
    # fetch a fresh copy instead.
    src="$(mktemp)" \
      || { echo ">> mktemp failed — add it by hand:"; echo ">>   $hint"; return 0; }
    curl -fsSL "$BLUE_RAW_URL" -o "$src" \
      || { rm -f "$src"; echo ">> download failed — add it by hand:";
           echo ">>   $hint"; return 0; }
  fi

  if mkdir -p "$BLUE_BINDIR" 2>/dev/null \
     && cp "$src" "$target" 2>/dev/null && chmod +x "$target"; then
    if on_path "$BLUE_BINDIR"; then
      echo ">> installed: blue — re-run or upgrade anytime with 'blue'"
    else
      echo ">> installed: $target — put it on PATH with:"
      echo ">>   export PATH=\"\$HOME/.local/bin:\$PATH\""
      echo ">>   (add that line to your shell rc file to keep it)"
    fi
    return 0
  fi

  local alt
  alt="$(first_writable_path_dir)"
  if [ -n "$alt" ]; then
    echo ">> can't write $BLUE_BINDIR — $alt is on PATH and writable:"
    echo ">>   curl -fsSL $BLUE_RAW_URL -o $alt/blue && chmod +x $alt/blue"
  else
    echo ">> can't write $BLUE_BINDIR and nothing on PATH is writable:"
    echo ">>   $hint"
  fi
  return 0
}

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

offer_blue_command || true
