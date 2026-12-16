#!/usr/bin/env bash
# run_port_keeper_server.sh — launcher/status/attach for the port-keeper
# server (`port-keeper serve`), one detached GNU screen session.
#
#   run_port_keeper_server.sh            ensure the server is running
#   run_port_keeper_server.sh -x         attach (screen -x — Ctrl+A D detaches)
#   run_port_keeper_server.sh -s         status: screen session, port, /healthz
#   run_port_keeper_server.sh -k         stop the session and sweep the port
#   run_port_keeper_server.sh -p PORT -d DIR   override port / repo dir
#   run_port_keeper_server.sh --config FILE    pass --config to `serve`
#   run_port_keeper_server.sh --supervisor daemon   no screen: detached
#       process + pidfile, log in ~/.cache/screen-stack/logs/
#       (default auto — screen if it can create sessions; see
#       screen_stack.sh)
set -euo pipefail

SESSION="port-keeper"
# Self-resolve the repo dir (readlink -f follows the ~/.local/bin
# symlink back into this checkout) — -d still overrides.
REAL_FILE="$(readlink -f "${BASH_SOURCE[0]}")"
DIR="$(cd "$(dirname "$REAL_FILE")/.." && pwd)"
PORT=3000
CONFIG_FILE=""

STOP=0
ATTACH=0
STATUS=0

# ----------------------------------------------------------------------
# Small helpers (mirror run_blue_director.sh conventions)
# ----------------------------------------------------------------------
usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

  -p, --port PORT   Port Keeper port (default $PORT)
  -d, --dir DIR     port-keeper repo (default $DIR)
      --config FILE Pass --config FILE to 'port-keeper serve'
  -x, --attach      Attach to the '$SESSION' screen session
  -s, --status      Report screen/port/health status and exit
  -k, --stop        Kill the '$SESSION' screen session and sweep the port
      --supervisor M auto|screen|daemon (default auto: screen if usable)
  -h, --help        Show this help

No options starts the server if it isn't running (idempotent).
Attach later with: $(basename "$0") -x   ·   stop with: $(basename "$0") -k
EOF
}

# Screen-session lifecycle (probes, window plumbing, TERM→grace→KILL
# teardown) comes from screen_stack.sh — sourced in main.
# Canonical: scripts/screen_stack.sh in this repo (linked into
# ~/.local/lib by blue-secretary's scripts/install).

# ----------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------
attach_session() {
  local ref
  ref="$(screen_stack_session_ref "$SESSION")"
  if [ -n "$ref" ]; then
    # -x (multi-display) attaches even when attached elsewhere.
    # PID-qualified — a bare name prefix-matches sibling sessions.
    exec screen -x "$ref"
  fi
  if screen_stack_daemon_session_exists "$SESSION"; then
    screen_stack_print_logs_hint "$SESSION" >&2
    exit 1
  fi
  echo "no '$SESSION' session — start it first: $(basename "$0")" >&2
  exit 1
}

stop_session() {
  screen_stack_kill "$SESSION" "$PORT"
  exit 0
}

svc_pid() { lsof -tiTCP:"$1" -sTCP:LISTEN 2>/dev/null | head -1 || true; }

# The real server proc is the venv script — `pgrep -f` on the bare
# command string also matches the screen/bash -c wrappers (their
# cmdline embeds the launch command).
serve_pid() {
  pgrep -f "bin/port-keeper serve --port $1" 2>/dev/null | head -1 || true
}

status_session() {
  echo "$SESSION — status"
  echo "  folder $DIR"
  local kind
  kind="$(screen_stack_session_kind "$SESSION")"
  echo "  session: $SESSION=$([ -n "$kind" ] && echo "up($kind)" || echo down)"
  echo

  local pid rc=0
  pid="$(svc_pid "$PORT")"
  # lsof can't see another user's listener — fall back to a connect probe.
  if [ -z "$pid" ] && screen_stack_port_open "$PORT"; then pid="? (other user)"; fi
  if [ -n "$pid" ]; then
    if curl -sf --max-time 2 -o /dev/null "http://127.0.0.1:$PORT/healthz" 2>/dev/null; then
      printf '  server   :%-5s up      pid %s · http ok%s\n' "$PORT" "$pid" \
        "$(dp="$(screen_stack_daemon_window_pid "$SESSION" serve)"; [ -z "$dp" ] || echo " · proc $dp")"
    else
      printf '  server   :%-5s up      pid %s · http FAIL\n' "$PORT" "$pid"
      rc=1
    fi
  else
    local wpid
    wpid="$(serve_pid "$PORT")"
    if [ -n "$wpid" ]; then
      printf '  server   :%-5s wedged?  pid %s · alive, :%s not listening\n' \
        "$PORT" "$wpid" "$PORT"
    else
      printf '  server   :%-5s down\n' "$PORT"
    fi
    rc=1
  fi
  return "$rc"
}

start_session() {
  if screen_stack_session_exists "$SESSION"; then
    if screen_stack_port_in_use "$PORT"; then
      echo "session '$SESSION' already running — attach: $(basename "$0") -x"
      return 0
    fi
    # The window's shell survives the server's exit — a crashed serve
    # leaves the session up with nothing listening.
    # Restart unless a serve process is still alive (mid-startup).
    if [ -n "$(serve_pid "$PORT")" ]; then
      echo "session '$SESSION' exists, serve still starting (port not bound yet) — attach: $(basename "$0") -x"
      return 0
    fi
    echo "session '$SESSION' alive but server not listening — restarting"
    # Full teardown, not just `quit`: a wedged serve must die too,
    # or it keeps holding its RAM after the restart.
    screen_stack_kill "$SESSION" "$PORT"
  fi
  if [ ! -d "$DIR" ]; then
    echo "port-keeper repo not found: $DIR" >&2
    exit 1
  fi
  # A healthy keeper we don't own (another user's session — invisible
  # to our screen -ls) is the shared daemon: reuse, never manage it.
  if curl -sf --max-time 2 -o /dev/null "http://127.0.0.1:$PORT/healthz" 2>/dev/null; then
    echo "port-keeper already serving on :$PORT (not our session) — reusing"
    return 0
  fi
  if screen_stack_port_in_use "$PORT"; then
    echo "port $PORT is already listening but no '$SESSION' session — pick another -p or stop the other process" >&2
    exit 1
  fi

  local config_arg=""
  [ -n "$CONFIG_FILE" ] && config_arg=" --config '$CONFIG_FILE'"
  # screen_stack_new_window shields the window's shell from the
  # server's exit (crash or Ctrl+C) — it never takes the session down.
  screen_stack_new_window "$SESSION" serve \
    "cd '$DIR' && uv run port-keeper serve --port $PORT$config_arg"
  echo "port-keeper server → session '$SESSION' (port=$PORT, repo=$DIR)"
  [ "$SCREEN_STACK_BACKEND_RESOLVED" = daemon ] && \
    echo "log: $(screen_stack_daemon_logfile "$SESSION" serve)"
  echo "attach: $(basename "$0") -x · status: $(basename "$0") -s · stop: $(basename "$0") -k"
}

# ----------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------
main() {
  while [ $# -gt 0 ]; do
    case "$1" in
      -p|--port)     PORT="${2:?'--port' needs a port}"; shift ;;
      -d|--dir)      DIR="${2:?'--dir' needs a directory}"; shift ;;
      --config)      CONFIG_FILE="${2:?'--config' needs a file}"; shift ;;
      -x|--attach)   ATTACH=1 ;;
      -s|--status)   STATUS=1 ;;
      -k|--stop)     STOP=1 ;;
      --supervisor)
        export SCREEN_STACK_BACKEND="${2:?'--supervisor' needs auto|screen|daemon}"
        unset SCREEN_STACK_BACKEND_RESOLVED; shift ;;
      -h|--help)     usage; exit 0 ;;
      *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
    esac
    shift
  done

  # Shared screen-session lifecycle — sourced lazily so -h works
  # without it. Canonical: ./screen_stack.sh in this repo, linked from
  # ~/.local/lib/.
  . "$HOME/.local/lib/screen_stack.sh" || {
    echo "missing ~/.local/lib/screen_stack.sh — symlink it from scripts/screen_stack.sh" >&2
    exit 1
  }
  # Older installed copies (a stale non-symlink) predate the cross-user
  # connect probe — define it so status/reuse checks still work.
  if ! declare -F screen_stack_port_open >/dev/null; then
    screen_stack_port_open() {
      (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null && return 0
      (exec 3<>"/dev/tcp/::1/$1") 2>/dev/null
    }
  fi

  screen_stack_is_port "$PORT" || { echo "Invalid port '$PORT' (expected 1-65535)" >&2; exit 1; }

  if [ "$ATTACH" = 1 ]; then attach_session; fi
  if [ "$STOP" = 1 ]; then stop_session; fi
  if [ "$STATUS" = 1 ]; then status_session; exit $?; fi

  for cmd in lsof curl uv; do
    command -v "$cmd" >/dev/null 2>&1 || { echo "Missing required command: $cmd" >&2; exit 1; }
  done
  if ! declare -F screen_stack_resolve_backend >/dev/null; then
    echo "~/.local/lib/screen_stack.sh predates the daemon backend — relink it to scripts/screen_stack.sh" >&2
    exit 1
  fi
  screen_stack_resolve_backend || exit 1

  start_session
}

main "$@"
