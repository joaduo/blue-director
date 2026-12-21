#!/usr/bin/env bash
# blue-sync — staged, idempotent sync of the checkout into the running
# release container. Built for dev mode (`stack.sh dev` mounts the
# checkout at /opt/blue and shadows the toolchain dirs with named cache
# volumes), but every stage is safe to re-run against the baked layout
# too — nothing under /data is ever touched.
#
#   blue-sync deps        uv sync per project (repo, port-keeper,
#                         echo-acp when present) + npm ci in blueclient
#   blue-sync web         blueclient npm run build → dist/
#                         (the bundle Caddy serves)
#   blue-sync tools       refresh the /usr/local/bin orchestration
#                         scripts + the port-keeper uv tool from the
#                         checkout
#   blue-sync provision   re-run blue-provision (seed-once: vault,
#                         pins, git lane, env home, configs)
#   blue-sync all         deps → web → tools → provision — stops at the
#                         first failure, naming the stage
#   blue-sync --check     read-only staleness + service report — the
#   blue-sync check       "what is broken right now" view before
#                         touching anything
#
# The repair loop: read the failure → fix → `blue-sync <stage>` →
# `blue-launch -r <svc>` (or `docker restart`) → verify.
set -euo pipefail

export PATH="/usr/local/bin:$PATH"

# Dev mode (BLUE_DEV_SOURCE=1 — stack.sh dev): the checkout is mounted
# over /opt/blue; re-exec the mounted twin so edits to this script
# apply without an image rebuild.
if [ "${BLUE_DEV_SOURCE:-}" = 1 ]; then
  _dev="/opt/blue/docker/release/sync.sh"
  [ "$(readlink -f "${BASH_SOURCE[0]}")" = "$_dev" ] || exec bash "$_dev" "$@"
fi

SRC=/opt/blue
SVC_USER="${BLUE_SVC_USER:-blue}"
SVC_HOME="$(getent passwd "$SVC_USER" | cut -d: -f6)"

say()  { echo ">> $*"; }
warn() { echo "blue-sync: $*" >&2; }

# `docker exec -u <user>` doesn't set HOME/USER — derive them so a
# directly-invoked service-account stage still finds its caches.
if [ "$(id -u)" != 0 ] && [ -z "${HOME:-}" ]; then
  export HOME="$(getent passwd "$(id -u)" | cut -d: -f6)" \
         USER="${USER:-$(id -un)}" LOGNAME="${LOGNAME:-$(id -un)}"
fi

# run_stage STAGE — deps/web write the service-owned checkout (.venv,
# node_modules, dist/) so they run as the service account; tools +
# provision need root (/usr/local/bin, provisioning fixups). Invoked
# as blue directly the dispatch is a no-op.
run_stage() {
  local s="$1"
  case "$s" in
    deps|web)
      if [ "$(id -u)" = 0 ]; then
        setpriv --reuid "$SVC_USER" --regid "$SVC_USER" --init-groups \
          env HOME="$SVC_HOME" USER="$SVC_USER" LOGNAME="$SVC_USER" \
          PATH="$SVC_HOME/.local/bin:/usr/local/bin:$PATH" \
          BLUE_DEV_SOURCE="${BLUE_DEV_SOURCE:-}" \
          bash "${BASH_SOURCE[0]}" "$s"
        return
      fi ;;
  esac
  "stage_$s"
}

# ensure_venv DIR — a bind-mounted or volume-populated .venv can hold
# foreign-platform binaries (the host checkout's own sync); remove it
# so `uv sync` rebuilds instead of choking on a dead interpreter.
ensure_venv() {
  if [ -e "$1/.venv/bin/python" ] \
     && ! "$1/.venv/bin/python" -c 'pass' >/dev/null 2>&1; then
    say "removing broken .venv at $1/.venv (foreign platform?)"
    rm -rf "$1/.venv"
  fi
}

stage_deps() {
  say "deps: uv sync (repo .venv)"
  ensure_venv "$SRC"
  (cd "$SRC" && uv sync) || return 1
  say "deps: uv sync (port-keeper .venv)"
  ensure_venv "$SRC/port-keeper"
  (cd "$SRC/port-keeper" && uv sync) || return 1
  if [ -f "$SRC/echo-acp/pyproject.toml" ]; then
    say "deps: uv sync (echo-acp .venv)"
    ensure_venv "$SRC/echo-acp"
    (cd "$SRC/echo-acp" && uv sync) || return 1
  fi
  say "deps: npm ci (blueclient)"
  (cd "$SRC/blueclient" && npm ci) || return 1
}

stage_web() {
  say "web: npm run build (blueclient → dist/)"
  [ -d "$SRC/blueclient/node_modules" ] || {
    warn "blueclient/node_modules missing — run 'blue-sync deps' first"
    return 1
  }
  (cd "$SRC/blueclient" && npm run build) || return 1
}

stage_tools() {
  say "tools: refresh /usr/local/bin orchestration scripts"
  install -m 755 "$SRC/docker/release/entrypoint.sh" \
    /usr/local/bin/blue-director-entrypoint || return 1
  install -m 755 "$SRC/docker/release/setup.sh" \
    /usr/local/bin/blue-setup || return 1
  install -m 755 "$SRC/docker/release/provision.sh" \
    /usr/local/bin/blue-provision || return 1
  install -m 755 "$SRC/docker/release/launch.sh" \
    /usr/local/bin/blue-launch || return 1
  install -m 755 "$SRC/docker/release/sync.sh" \
    /usr/local/bin/blue-sync || return 1
  install -m 755 "$SRC/docker/release/sudo-apply.sh" \
    /usr/local/bin/blue-sudo-apply || return 1
  say "tools: uv tool install --force ./port-keeper"
  uv tool install --force "$SRC/port-keeper" || return 1
}

stage_provision() {
  say "provision: blue-provision (seed-once)"
  blue-provision || return 1
}

# ----------------------------------------------------------------------
check_row() { printf '  %-44s %s\n' "$1" "$2"; }

cmd_check() {
  local rc=0 s b pair out d
  echo "blue-sync --check — staleness + service report (read-only)"
  if [ "${BLUE_DEV_SOURCE:-}" != 1 ]; then
    check_row "dev mode" "off — /opt/blue is the baked image"
  fi

  # Orchestration scripts: installed copy vs checkout source.
  for pair in entrypoint.sh:blue-director-entrypoint \
              setup.sh:blue-setup \
              provision.sh:blue-provision \
              launch.sh:blue-launch \
              sync.sh:blue-sync \
              sudo-apply.sh:blue-sudo-apply; do
    s="$SRC/docker/release/${pair%%:*}"
    b="/usr/local/bin/${pair##*:}"
    if [ ! -f "$b" ]; then
      check_row "tools ${pair##*:}" "missing — blue-sync tools"; rc=1
    elif ! cmp -s "$s" "$b"; then
      check_row "tools ${pair##*:}" "differs — blue-sync tools"; rc=1
    else
      check_row "tools ${pair##*:}" "ok"
    fi
  done

  # Project venvs: presence, executability, uv sync drift.
  for d in . port-keeper echo-acp; do
    [ -f "$SRC/$d/pyproject.toml" ] || continue
    if [ -e "$SRC/$d/.venv/bin/python" ] \
       && ! "$SRC/$d/.venv/bin/python" -c 'pass' >/dev/null 2>&1; then
      check_row "deps $d/.venv" "foreign/broken — blue-sync deps"; rc=1
      continue
    fi
    if [ ! -e "$SRC/$d/.venv/bin/python" ]; then
      # echo-acp's own .venv is optional (the root workspace venv
      # already installs it editable) — report but don't fail.
      if [ "$d" = echo-acp ]; then
        check_row "deps $d/.venv" "absent (optional)"
      else
        check_row "deps $d/.venv" "missing — blue-sync deps"; rc=1
      fi
      continue
    fi
    out="$(cd "$SRC/$d" && uv sync --dry-run 2>&1)" || true
    if grep -q 'Would make no changes' <<<"$out"; then
      check_row "deps $d" "in sync"
    else
      check_row "deps $d" "drift — blue-sync deps"; rc=1
    fi
  done

  # Web bundle: dist/ vs blueclient sources.
  if [ ! -f "$SRC/blueclient/dist/index.html" ]; then
    check_row "web dist/" "missing — blue-sync web"; rc=1
  elif [ -n "$(find "$SRC/blueclient/src" "$SRC/blueclient/index.html" \
        "$SRC/blueclient/vite.config.ts" "$SRC/blueclient/package.json" \
        -newer "$SRC/blueclient/dist/index.html" -print -quit 2>/dev/null)" ]; then
    check_row "web dist/" "older than sources — blue-sync web"; rc=1
  else
    check_row "web dist/" "current"
  fi

  echo "  services:"
  blue-launch -S env || rc=1
  return "$rc"
}

# ----------------------------------------------------------------------
stage="${1:-all}"
case "$stage" in
  --check|-c|check) cmd_check ;;
  deps|web|tools|provision)
    run_stage "$stage" && say "$stage ok" || { echo ">> stage FAILED ($stage)" >&2; exit 1; } ;;
  all)
    for s in deps web tools provision; do
      run_stage "$s" && say "$s ok" || { echo ">> stage FAILED ($s)" >&2; exit 1; }
    done ;;
  -h|--help)
    sed -n '2,28p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' ;;
  *) echo "unknown stage '$stage' (deps|web|tools|provision|all|--check)" >&2; exit 2 ;;
esac
