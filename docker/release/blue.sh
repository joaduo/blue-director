#!/usr/bin/env bash
# blue.sh — guided Blue Director bootstrap. The hand-holding twin of
# install.sh: checks docker is there, waits for the stack to come up,
# then opens the interactive first-run setup. This is the script the
# `curl | bash` one-liner runs — and it installs itself on PATH as
# `blue` when it finishes.
#
#   curl -fsSL <raw>/blue.sh | bash
#   bash blue.sh [--dir DIR] [IMAGE] [DIR]
#
# All state lives in ONE host dir mounted at /data — pick it with
# --dir DIR, the second positional, or the DATA_DIR env var (the same
# knob; default ~/blue-director-data). A fresh dir is a clean install;
# an existing dir is a full state reuse.
#
# Env overrides (VAR=... bash blue.sh):
#   IMAGE (or arg $1)   image ref        ghcr.io/joaduo/blue-director:latest
#   NAME                container name   blue-director
#   PUBLISH             web publish      8080:5177
#   DATA_DIR            host state dir   ~/blue-director-data (= --dir)
#   GIT_PUBLISH         store sshd       (none; e.g. 2222:8011)
#   BLUE_ENV            inner env name   prod
#   EXTRA_ENV           extra `docker run -e` tokens (KEY=VAL or a bare
#                       KEY to forward this shell's own value)
#   BLUE_RAW_URL        self-install source (default: the canonical
#                       raw URL of this script on main)
#
# At the end it installs itself as `blue` into ~/.local/bin (or the
# first writable PATH dir): a file run copies the script, a piped
# `curl | bash` run re-downloads it from BLUE_RAW_URL.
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
        || sed -n '2,30p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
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
# re-runs are just `blue` / `blue --dir …`. A file run copies itself;
# a piped `curl | bash` run has no file to copy ($0 is `bash`) so it
# downloads BLUE_RAW_URL instead — marker-verified, same backup rules.
# Runs last and can never fail the install: a failed download or an
# unwritable target falls back to printing the recipe.
BLUE_RAW_URL="${BLUE_RAW_URL:-https://raw.githubusercontent.com/joaduo/blue-director/main/docker/release/blue.sh}"
BLUE_BINDIR="$HOME/.local/bin"
# Marker proving a file is really this script — guards both the
# file-mode copy (a cwd file named 'bash' is not us) and the piped
# download (an error page is not us either).
BLUE_MARKER='BLUE_RAW_URL='

on_path() { case ":$PATH:" in *":$1:"*) return 0 ;; esac; return 1; }

first_writable_path_dir() {
  local d IFS=:
  for d in $PATH; do
    [ -d "$d" ] && [ -w "$d" ] && { echo "$d"; return; }
  done
}

self_install_blue() {
  # Where `blue` lands: ~/.local/bin when writable (created on
  # demand), else the first writable dir already on PATH.
  mkdir -p "$BLUE_BINDIR" 2>/dev/null || true
  local dir="$BLUE_BINDIR"
  { [ -d "$dir" ] && [ -w "$dir" ]; } || dir="$(first_writable_path_dir)"
  if [ -z "$dir" ]; then
    echo ">> can't write $BLUE_BINDIR and nothing on PATH is writable:"
    echo ">>   curl -fsSL $BLUE_RAW_URL -o $BLUE_BINDIR/blue && chmod +x $BLUE_BINDIR/blue"
    return 0
  fi
  local target="$dir/blue"

  # A copyable source exists only in file mode — verify it is really
  # this script via the marker. A piped run has no file ($0 is
  # `bash`): download the canonical raw URL to a temp file instead,
  # verified by the same marker.
  local src="" tmp=""
  if [ -f "${BASH_SOURCE[0]}" ] \
     && grep -q "$BLUE_MARKER" "${BASH_SOURCE[0]}" 2>/dev/null; then
    src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
  else
    tmp="$(mktemp "${TMPDIR:-/tmp}/blue-install.XXXXXX" 2>/dev/null || true)"
    if [ -n "$tmp" ] \
       && curl -fsSL --max-time 60 "$BLUE_RAW_URL" -o "$tmp" 2>/dev/null \
       && grep -q "$BLUE_MARKER" "$tmp" 2>/dev/null; then
      src="$tmp"
    else
      rm -f "$tmp"
      echo ">> couldn't fetch $BLUE_RAW_URL — install 'blue' by hand:"
      echo ">>   curl -fsSL $BLUE_RAW_URL -o $target && chmod +x $target"
      return 0
    fi
  fi

  # Identical re-install (or the installed `blue` re-run itself, where
  # src IS the target and cp would fail) — nothing to do.
  if cmp -s "$src" "$target" 2>/dev/null; then
    [ -z "$tmp" ] || rm -f "$tmp"
    echo ">> 'blue' already installed at $target"
    return 0
  fi

  # An existing DIFFERENT `blue` at the target is backed up before
  # overwriting. One living elsewhere on PATH is only noted below —
  # never touched.
  local backup=""
  if { [ -e "$target" ] || [ -L "$target" ]; } \
     && mv "$target" "$target.bak" 2>/dev/null; then
    backup="$target.bak"
  fi

  if cp "$src" "$target" 2>/dev/null && chmod +x "$target"; then
    [ -z "$tmp" ] || rm -f "$tmp"
    echo ">> installed: 'blue' → $target"
    [ -z "$backup" ] \
      || echo ">>   the previous different 'blue' was backed up → $backup"
    if on_path "$dir"; then
      echo ">>   re-run or upgrade anytime with 'blue'"
    else
      echo ">>   warning: $dir is not on PATH — 'blue' won't resolve yet:"
      echo ">>   export PATH=\"$dir:\$PATH\""
      echo ">>   (add that line to your shell rc file to keep it)"
    fi
    local existing
    existing="$(command -v blue 2>/dev/null || true)"
    [ -z "$existing" ] || [ "$existing" = "$target" ] \
      || echo ">>   note: another 'blue' exists at $existing"
    return 0
  fi

  [ -z "$tmp" ] || rm -f "$tmp"
  echo ">> couldn't install 'blue' to $target — by hand:"
  echo ">>   curl -fsSL $BLUE_RAW_URL -o $target && chmod +x $target"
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
