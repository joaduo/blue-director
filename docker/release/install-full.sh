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
# At the end it installs itself as `blue` into ~/.local/bin when it
# can copy itself (a file run) — a piped run prints the one-liner.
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
# Self-install — put this script on PATH as `blue` so upgrades and
# re-runs are just `blue` / `blue --dir …`. Automatic whenever the
# script can copy itself (a real file); a piped `curl | bash` run
# can't reach its own file ($0 is `bash`), so it prints the recipe
# instead. Runs last and can never fail the install.
BLUE_RAW_URL="https://raw.githubusercontent.com/joaduo/blue-director/main/docker/release/install-full.sh"
BLUE_BINDIR="$HOME/.local/bin"

on_path() { case ":$PATH:" in *":$1:"*) return 0 ;; esac; return 1; }

first_writable_path_dir() {
  local d IFS=:
  for d in $PATH; do
    [ -d "$d" ] && [ -w "$d" ] && { echo "$d"; return; }
  done
}

self_install_blue() {
  local target="$BLUE_BINDIR/blue"
  local hint="curl -fsSL $BLUE_RAW_URL -o $target && chmod +x $target"

  # A copyable source exists only in file mode — verify it is really
  # this script (a cwd file named 'bash' is not us).
  local src=""
  if [ -f "${BASH_SOURCE[0]}" ] \
     && grep -q 'install-full.sh' "${BASH_SOURCE[0]}" 2>/dev/null; then
    src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
  fi
  if [ -z "$src" ]; then
    # curl|bash: $0 is `bash`, there is no file to copy — leave the
    # recipe; it re-downloads from the canonical raw URL.
    echo ">> tip: keep this installer on PATH as 'blue':"
    echo ">>   $hint"
    on_path "$BLUE_BINDIR" || echo ">>   (then add $BLUE_BINDIR to PATH)"
    return 0
  fi

  # An existing DIFFERENT `blue` at the target is backed up before
  # overwriting (identical = a re-install, no backup). One living
  # elsewhere on PATH is only noted below — never touched.
  local backup=""
  if { [ -e "$target" ] || [ -L "$target" ]; } \
     && ! cmp -s "$src" "$target" 2>/dev/null \
     && mv "$target" "$target.bak" 2>/dev/null; then
    backup="$target.bak"
  fi

  if mkdir -p "$BLUE_BINDIR" 2>/dev/null \
     && cp "$src" "$target" 2>/dev/null && chmod +x "$target"; then
    echo ">> installed: 'blue' → $target"
    [ -z "$backup" ] \
      || echo ">>   the previous different 'blue' was backed up → $backup"
    if on_path "$BLUE_BINDIR"; then
      echo ">>   re-run or upgrade anytime with 'blue'"
    else
      echo ">>   warning: $BLUE_BINDIR is not on PATH — 'blue' won't resolve yet:"
      echo ">>   export PATH=\"\$HOME/.local/bin:\$PATH\""
      echo ">>   (add that line to your shell rc file to keep it)"
    fi
    local existing
    existing="$(command -v blue 2>/dev/null || true)"
    [ -z "$existing" ] || [ "$existing" = "$target" ] \
      || echo ">>   note: another 'blue' exists at $existing"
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
# Under `curl | bash` stdin is the pipe, not the terminal — when a
# real terminal still exists, attach the setup's stdin to /dev/tty so
# the interactive checklist works in piped mode too.
if { : < /dev/tty; } 2>/dev/null; then
  docker exec -it "$NAME" blue-setup < /dev/tty
else
  docker exec -it "$NAME" blue-setup
fi || echo ">> setup needs a terminal — run: docker exec -it $NAME blue-setup"

self_install_blue || true
