#!/usr/bin/env bash
# screen_stack.sh — shared lifecycle for GNU-screen-hosted services
# (or detached pidfile-tracked daemons where screen can't run).
#
# Source it:  . ~/.local/lib/screen_stack.sh
# Or run it:  screen_stack.sh kill SESSION [PORTS...]
#             screen_stack.sh exists SESSION
#             screen_stack.sh attach SESSION
#             screen_stack.sh selftest
#
# Canonical copy: scripts/screen_stack.sh in the port-keeper repo —
# the ~/.local/lib symlink is what consumers source. All functions carry
# the screen_stack_ prefix so they can't collide with caller names.
#
# Teardown semantics (screen_stack_kill): every screen window is its
# own process group (PGID = window-shell PID) and orphaned
# grandchildren keep that PGID, so group signals reach the whole tree
# even after `screen -X quit` — npm→node, uv→python, reload workers
# included. Servers treat SIGTERM as graceful shutdown and can hang
# draining websockets/asyncio threads/audio I/O (why one Ctrl+C
# doesn't finish them), so teardown escalates TERM → grace → KILL.
# SIGKILL is uncatchable: threads and async loops die with the
# process and its RAM is freed.
#
# Safe under callers' `set -euo pipefail` and standalone: every
# conditional is `if`-form and every $(...) that may fail is guarded —
# `var=$(cmd)` propagates cmd's exit status, and a bare
# `cond && action` aborts errexit callers when cond is false.
# Bash 3.2 compatible. Sourced mode defines functions only — it never
# touches the caller's shell options.

# Grace seconds between TERM and KILL escalation.
: "${SCREEN_STACK_KILL_GRACE:=3}"

# Supervisor backend: screen | daemon | auto (default). `auto` probes
# whether GNU screen can actually create a session for this user —
# macOS's /usr/bin/screen (4.00.03) dies silently for service users
# with no login session — and falls back to `daemon`: each window
# becomes a detached setsid process (own session + process group, so
# the same TERM → grace → KILL teardown applies), its output appended
# to a log file and its PID recorded in a pidfile. The resolved choice
# is cached in SCREEN_STACK_BACKEND_RESOLVED (exported, so child
# launchers don't re-probe).
: "${SCREEN_STACK_BACKEND:=auto}"
# Daemon backend state: pidfiles (<session>@<window>.pid) and logs
# (<session>-<window>.log). Callers may point these at their own dirs.
: "${SCREEN_STACK_RUN_DIR:=$HOME/.cache/screen-stack/run}"
: "${SCREEN_STACK_LOG_DIR:=$HOME/.cache/screen-stack/logs}"
# A log above this size (KiB) is renamed to .log.1 at the next start.
: "${SCREEN_STACK_LOG_MAX_KB:=10240}"

# ----------------------------------------------------------------------
# Introspection
# ----------------------------------------------------------------------

screen_stack_is_port() { [[ "$1" =~ ^[0-9]+$ ]] && [ "$1" -ge 1 ] && [ "$1" -le 65535 ]; }

# TCP connect probe — sees listeners of ANY user. lsof alone can't:
# without root, macOS lsof only lists the caller's own processes, so a
# port held by another user's server looks free.
screen_stack_port_open() {
  (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null && return 0
  (exec 3<>"/dev/tcp/::1/$1") 2>/dev/null
}

screen_stack_port_in_use() {
  lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1 || screen_stack_port_open "$1"
}

# True when the port's listener belongs to this user (lsof only lists
# our own processes unprivileged) — false for foreign or free ports.
screen_stack_port_owned() { [ -n "$(screen_stack_port_listeners "$1")" ]; }

# PIDs listening on a TCP port.
screen_stack_port_listeners() { lsof -tiTCP:"$1" -sTCP:LISTEN 2>/dev/null || true; }

# PIDs listening on any of the given ports.
screen_stack_any_listeners() {
  local p
  for p in "$@"; do screen_stack_port_listeners "$p"; done
}

# screen -ls exits 1 even on success — capture output first or
# pipefail makes this report "no session" forever.
screen_stack_screen_session_exists() {
  local sockets
  if ! command -v screen >/dev/null 2>&1; then return 1; fi
  sockets="$(screen -ls 2>/dev/null || true)"
  grep -qE "[0-9]+\.$1[[:space:]]" <<<"$sockets"
}

# A session exists when it has a screen session OR a live daemon window.
screen_stack_session_exists() {
  screen_stack_screen_session_exists "$1" || screen_stack_daemon_session_exists "$1"
}

# Which backend hosts SESSION right now: screen | daemon | (empty).
screen_stack_session_kind() {
  if screen_stack_screen_session_exists "$1"; then echo screen
  elif screen_stack_daemon_session_exists "$1"; then echo daemon
  fi
}

# PID of a screen session's daemon, parsed from `screen -ls`.
screen_stack_session_daemon_pid() {
  if ! command -v screen >/dev/null 2>&1; then return 0; fi
  screen -ls 2>/dev/null \
    | sed -n "s/^[[:space:]]*\([0-9][0-9]*\)\.$1[[:space:]].*/\1/p" \
    | head -1
}

# Unambiguous screen handle for $1: bare session names PREFIX-match in
# screen -S/-x (bluebutton vs bluebutton-dev → "several suitable
# screens" and the command silently does nothing), so every control
# command targets the PID-qualified "PID.name" form instead.
screen_stack_session_ref() {
  local dpid
  dpid="$(screen_stack_session_daemon_pid "$1")"
  if [ -n "$dpid" ]; then echo "$dpid.$1"; fi
}

# Window-shell PIDs: direct children of the SCREEN daemon.
screen_stack_session_windows() {
  local dpid
  dpid="$(screen_stack_session_daemon_pid "$1")"
  if [ -n "$dpid" ]; then pgrep -P "$dpid" 2>/dev/null || true; fi
}

# PGIDs of the session's windows, excluding $2 — the caller's own
# group, since kill may run inside a window of the session it kills.
screen_stack_session_pgroups() {
  local p pg
  for p in $(screen_stack_session_windows "$1"); do
    pg="$(ps -o pgid= -p "$p" 2>/dev/null | tr -d ' ')"
    if [ -n "$pg" ] && [ "$pg" != "$2" ]; then echo "$pg"; fi
  done | sort -u
}

# Recursive descendant PIDs of $1 (all uids — pgrep reads the global
# table, so `sudo -n -u` children show up too).
screen_stack_descendants() {
  local c
  for c in $(pgrep -P "$1" 2>/dev/null); do
    echo "$c"
    screen_stack_descendants "$c"
  done
}

# Every PID under the session's windows — window shells included.
screen_stack_session_descendants() {
  local p
  for p in $(screen_stack_session_windows "$1"); do
    echo "$p"
    screen_stack_descendants "$p"
  done
}

# Filter a pid list down to live, non-zombie processes.
screen_stack_live_pids() {
  local pid st
  for pid in "$@"; do
    st="$(ps -o stat= -p "$pid" 2>/dev/null | tr -d ' ')"
    if [ -n "$st" ] && [ "${st#Z}" = "$st" ]; then echo "$pid"; fi
  done
}

# ----------------------------------------------------------------------
# Backend selection + daemon backend
# ----------------------------------------------------------------------

# Can screen create a session for this user? Spins a throwaway
# detached session and waits briefly for its socket.
screen_stack_screen_works() {
  local name="screen-stack-probe-$$" i ref
  if ! command -v screen >/dev/null 2>&1; then return 1; fi
  screen -dmS "$name" sleep 30 >/dev/null 2>&1 || return 1
  for i in $(seq 1 15); do
    ref="$(screen_stack_session_ref "$name")"
    if [ -n "$ref" ]; then
      screen -S "$ref" -X quit >/dev/null 2>&1 || true
      return 0
    fi
    sleep 0.1
  done
  return 1
}

# Resolve SCREEN_STACK_BACKEND (auto → probe) into
# SCREEN_STACK_BACKEND_RESOLVED. Call it directly, not inside $(...) —
# the cache must land in the caller's shell.
screen_stack_resolve_backend() {
  if [ -n "${SCREEN_STACK_BACKEND_RESOLVED:-}" ]; then return 0; fi
  local b="${SCREEN_STACK_BACKEND:-auto}"
  case "$b" in
    screen|daemon) ;;
    auto)
      if screen_stack_screen_works; then b=screen; else b=daemon; fi ;;
    *)
      echo "screen_stack: unknown backend '$b' (expected auto|screen|daemon)" >&2
      return 1 ;;
  esac
  SCREEN_STACK_BACKEND_RESOLVED="$b"
  export SCREEN_STACK_BACKEND_RESOLVED
}

# Window title → file-name stem: drop the ':env' label, keep it safe.
screen_stack_window_stem() {
  local t="${1%%:*}"
  printf '%s' "$t" | tr -c 'A-Za-z0-9_.-' '_'
}

screen_stack_daemon_pidfile() {
  printf '%s/%s@%s.pid' "$SCREEN_STACK_RUN_DIR" "$1" "$(screen_stack_window_stem "$2")"
}

screen_stack_daemon_logfile() {
  printf '%s/%s-%s.log' "$SCREEN_STACK_LOG_DIR" "$1" "$(screen_stack_window_stem "$2")"
}

# Start time of a PID — pins pidfiles against PID reuse.
screen_stack_proc_start() {
  ps -o lstart= -p "$1" 2>/dev/null | sed 's/^ *//; s/ *$//' || true
}

# Live PID recorded in a pidfile; empty when stale (dead, zombie, or
# the PID now belongs to a different process).
screen_stack_pidfile_pid() {
  local f="$1" pid start
  if [ ! -f "$f" ]; then return 0; fi
  pid="$(sed -n 1p "$f" 2>/dev/null || true)"
  start="$(sed -n 2p "$f" 2>/dev/null || true)"
  if [ -z "$pid" ] || [ -z "$(screen_stack_live_pids "$pid")" ]; then return 0; fi
  if [ -n "$start" ] && [ "$(screen_stack_proc_start "$pid")" != "$start" ]; then
    return 0
  fi
  echo "$pid"
}

# Pidfiles of SESSION ('@' never appears in session names, so
# 'bluebutton' doesn't prefix-match 'bluebutton-dev').
screen_stack_daemon_pidfiles() {
  local f
  for f in "$SCREEN_STACK_RUN_DIR/$1@"*.pid; do
    if [ -f "$f" ]; then echo "$f"; fi
  done
}

# Live window PIDs of a daemon session.
screen_stack_daemon_pids() {
  local f pid
  for f in $(screen_stack_daemon_pidfiles "$1"); do
    pid="$(screen_stack_pidfile_pid "$f")"
    if [ -n "$pid" ]; then echo "$pid"; fi
  done
}

screen_stack_daemon_session_exists() { [ -n "$(screen_stack_daemon_pids "$1")" ]; }

# Live PID of one daemon window (SESSION TITLE), empty if down.
screen_stack_daemon_window_pid() {
  screen_stack_pidfile_pid "$(screen_stack_daemon_pidfile "$1" "$2")"
}

# Log files of a daemon session.
screen_stack_session_logs() {
  local f
  for f in "$SCREEN_STACK_LOG_DIR/$1-"*.log; do
    if [ -f "$f" ]; then echo "$f"; fi
  done
}

# Run argv in a new session (setsid): no controlling terminal, own
# process group (PGID = PID). Execs in place — the PID is preserved.
screen_stack_setsid_exec() {
  if command -v setsid >/dev/null 2>&1; then
    exec setsid "$@"
  fi
  exec perl -MPOSIX -e 'POSIX::setsid(); exec { $ARGV[0] } @ARGV or die "exec $ARGV[0]: $!\n"' "$@"
}

# Daemon-backend window: CMD runs detached, appending to its log; the
# PID (+ start time) goes to the window's pidfile. A crashed server
# just exits — status reports it down and the next start relaunches it.
screen_stack_daemon_start() {
  local session="$1" title="$2" cmd="$3"
  local log pidf pid size
  mkdir -p "$SCREEN_STACK_RUN_DIR" "$SCREEN_STACK_LOG_DIR"
  log="$(screen_stack_daemon_logfile "$session" "$title")"
  pidf="$(screen_stack_daemon_pidfile "$session" "$title")"
  if [ -f "$log" ]; then
    size="$(du -k "$log" 2>/dev/null | cut -f1 || true)"
    if [ -n "$size" ] && [ "$size" -gt "$SCREEN_STACK_LOG_MAX_KB" ]; then
      mv -f "$log" "$log.1"
    fi
  fi
  printf '\n===== %s start %s (%s)\n$ %s\n' \
    "$(date '+%Y-%m-%d %H:%M:%S')" "$session" "$title" "$cmd" >> "$log"
  ( screen_stack_setsid_exec bash -c "$cmd" ) >>"$log" 2>&1 </dev/null &
  pid=$!
  disown "$pid" 2>/dev/null || true
  printf '%s\n%s\n' "$pid" "$(screen_stack_proc_start "$pid")" > "$pidf"
}

# ----------------------------------------------------------------------
# Lifecycle
# ----------------------------------------------------------------------

# Attach to a session (multi-display — works even when attached
# elsewhere); execs `screen -x` on success, returns 1 otherwise.
screen_stack_attach() {
  local ref
  ref="$(screen_stack_session_ref "$1")"
  if [ -n "$ref" ]; then
    exec screen -x "$ref"
  fi
  if screen_stack_daemon_session_exists "$1"; then
    screen_stack_print_logs_hint "$1" >&2
    return 1
  fi
  echo "no '$1' session" >&2
  return 1
}

# Daemon sessions have nothing to attach to — point at the logs.
screen_stack_print_logs_hint() {
  echo "'$1' runs detached (daemon backend) — no screen to attach; follow the logs:"
  echo "  tail -f $SCREEN_STACK_LOG_DIR/$1-*.log"
}

# Run CMD in a window of SESSION: daemonizes when the session doesn't
# exist (-dmS), adds a window when it does (-X screen). With the
# daemon backend (or a session already hosted by it) the "window" is
# a detached process logging to SCREEN_STACK_LOG_DIR instead.
#
# Screen windows wrap CMD so the window — and session — survives the
# server, Ctrl+C included: the wrapper ignores SIGINT, then a perl
# shim resets the child's SIGINT to DEFAULT and execs CMD (an ignored
# disposition is inherited across exec and `trap -` in the child does
# NOT restore it — hence perl, already this file's setsid fallback on
# macOS). Ctrl+C reaches the whole foreground group: the server dies
# of the signal, the wrapper lives on and lands in `exec bash`. Only
# SIGINT is shielded — TERM still reaps the wrapper instantly
# (screen_stack_kill, restart_kill_group). Optional HISTFILE seeds the
# window's history with CMD: Ctrl+C the server, then ↑ + Enter
# restarts it verbatim. HISTFILE also keeps CMD off the -X command
# line — screen 4.00.03's ~1KB socket cap silently drops oversized
# arguments, so the window runs `bash $hist` instead of CMD itself.
screen_stack_new_window() {
  local session="$1" title="$2" cmd="$3" hist="${4:-}"
  local ref
  ref="$(screen_stack_session_ref "$session")"
  screen_stack_resolve_backend || return 1
  if [ -z "$ref" ] \
      && { [ "$SCREEN_STACK_BACKEND_RESOLVED" = daemon ] \
           || screen_stack_daemon_session_exists "$session"; }; then
    # Daemon backend: the full command stays inline for readable logs.
    screen_stack_daemon_start "$session" "$title" "$cmd"
    return 0
  fi
  # Screen backend: the window runs a generated wrapper script over
  # the recorded .hist — the wrapper can NOT ride the command line.
  # `screen -X screen` re-tokenizes argv with the server's own parser
  # (no single-quote support on >= 4.09: '$SIG{INT}' loses its quotes,
  # bash expands $SIG to nothing, perl dies on '{INT}="DEFAULT"'),
  # while `-dmS` passes argv verbatim — no inline quoting survives
  # both. Single-token argv elements (script paths) parse identically
  # on either path, so window shells get `bash <wrap> <hist>`.
  local run_hist="$hist" wrap pre=()
  if [ -z "$run_hist" ]; then
    run_hist="$SCREEN_STACK_RUN_DIR/$session-$(screen_stack_window_stem "$title").hist"
  fi
  wrap="$SCREEN_STACK_RUN_DIR/.new-window"
  mkdir -p "$SCREEN_STACK_RUN_DIR"
  printf '%s\n' "$cmd" > "$run_hist"
  printf '%s\n' \
    'trap "" INT' \
    'perl -e '"'"'$SIG{INT}="DEFAULT"; exec @ARGV'"'"' bash "$1"' \
    'trap - INT' \
    'exec bash' > "$wrap"
  # $1 is the .hist path — the window execs `bash $hist`. When the
  # server exits — crash or Ctrl+C — `trap - INT` restores the
  # default and `exec bash` leaves an interactive shell in the window.
  if [ -n "$hist" ]; then pre=(env "HISTFILE=$hist"); fi
  if [ -n "$ref" ]; then
    screen -S "$ref" -X screen -t "$title" "${pre[@]+"${pre[@]}"}" bash "$wrap" "$run_hist"
  else
    screen -dmS "$session" -t "$title" "${pre[@]+"${pre[@]}"}" bash "$wrap" "$run_hist"
    # -dmS returns before the socket is guaranteed up; gate window 2+.
    local i
    for i in $(seq 1 15); do
      if screen_stack_session_exists "$session"; then break; fi
      sleep 0.2
    done
  fi
}

# ----------------------------------------------------------------------
# Teardown internals
# ----------------------------------------------------------------------

# Any non-zombie process left in the given PGIDs?
screen_stack_groups_alive() {
  local g
  for g in $1; do
    if [ -n "$(screen_stack_live_pids $(pgrep -g "$g" 2>/dev/null))" ]; then
      return 0
    fi
  done
  return 1
}

# Window groups $1 gone and no listener on the remaining port args?
screen_stack_tree_dead() {
  local pgids="$1"; shift
  if screen_stack_groups_alive "$pgids"; then return 1; fi
  [ -z "$(screen_stack_any_listeners "$@")" ]
}

# KILL whatever escaped the group kills: setsid children and
# foreign-uid `sudo -n -u` sessions. Candidates are the captured
# window descendants ($1) plus anything still carrying a `--port N`
# on its command line for the given ports — both scoped to the
# session's own tree/ports, so parallel envs stay untouched.
screen_stack_sweep_strays() {
  local pids="$1" self_pgid="$2"; shift 2
  local cand p pid pg killed="" failed=""
  cand="$(printf '%s\n' $pids | sort -u)"
  for p in "$@"; do
    cand="$cand
$(pgrep -f -- "--port[ =]$p([^0-9]|\$)" 2>/dev/null || true)"
  done

  for pid in $(screen_stack_live_pids $cand); do
    if [ "$pid" = "$$" ]; then continue; fi
    pg="$(ps -o pgid= -p "$pid" 2>/dev/null | tr -d ' ')"
    if [ "$pg" = "$self_pgid" ]; then continue; fi
    kill -KILL "$pid" 2>/dev/null && killed="$killed $pid" || failed="$failed $pid"
  done

  # Foreign-UID survivors reject our signals — escalate through
  # non-interactive sudo, else report them for a manual `sudo kill`.
  local left=""
  for pid in $failed; do
    if [ -z "$(screen_stack_live_pids "$pid")" ]; then continue; fi
    sudo -n kill -KILL "$pid" 2>/dev/null \
      && killed="$killed $pid" || left="$left $pid"
  done

  if [ -n "$killed" ]; then echo "killed leftover process(es):$killed"; fi
  if [ -n "$left" ]; then
    echo "warning: couldn't kill foreign-uid leftover(s):$left — run: sudo kill -9$left" >&2
  fi
}

# Tear down a session's whole process tree: capture groups/descendants,
# quit the daemon, TERM groups + port listeners, give async shutdown a
# grace window, then SIGKILL survivors and sweep strays. PORTS are the
# caller's recorded/configured ports — the lib never guesses them.
screen_stack_kill() {
  local session="${1:?screen_stack_kill needs a session name}"; shift
  local self_pgid pgids="" pids="" existed=0
  local g p pid listeners stubborn i kind=""
  self_pgid="$(ps -o pgid= -p $$ | tr -d ' ')"
  trap '' HUP   # kill may run inside a window of the dying session

  # Captured BEFORE `screen -X quit` — orphaned window trees keep
  # their PGID, so the group signals below still reach them.
  local ref
  ref="$(screen_stack_session_ref "$session")"
  if [ -n "$ref" ]; then
    existed=1
    kind=screen
    pgids="$(screen_stack_session_pgroups "$session" "$self_pgid")"
    pids="$(screen_stack_session_descendants "$session")"
    screen -S "$ref" -X quit
  fi

  # Daemon-backend windows: each is a setsid leader (PGID = PID).
  local dpids pf
  dpids="$(screen_stack_daemon_pids "$session")"
  if [ -n "$dpids" ]; then
    existed=1
    kind="${kind:+$kind+}daemon"
    for p in $dpids; do
      g="$(ps -o pgid= -p "$p" 2>/dev/null | tr -d ' ')"
      if [ -n "$g" ] && [ "$g" != "$self_pgid" ]; then pgids="$pgids $g"; fi
      pids="$pids $p $(screen_stack_descendants "$p" | tr '\n' ' ')"
    done
  fi
  for pf in $(screen_stack_daemon_pidfiles "$session"); do rm -f "$pf"; done

  # TERM the window groups and every listener on the given ports.
  for g in $pgids; do pkill -TERM -g "$g" 2>/dev/null || true; done
  listeners=""
  for p in "$@"; do
    if screen_stack_port_owned "$p"; then listeners="$listeners :$p"; fi
  done
  for pid in $(screen_stack_any_listeners "$@"); do
    kill -TERM "$pid" 2>/dev/null || true
  done
  if [ -n "$listeners" ]; then echo "TERM'd leftover listener(s) on$listeners"; fi

  # Grace for async shutdown (uvicorn drains, threads, audio flush).
  for i in $(seq 1 $((SCREEN_STACK_KILL_GRACE * 10))); do
    if screen_stack_tree_dead "$pgids" "$@"; then break; fi
    sleep 0.1
  done

  # SIGKILL whatever ignored TERM — uncatchable, frees the RAM.
  stubborn="$(screen_stack_live_pids $(
    for g in $pgids; do pgrep -g "$g" 2>/dev/null; done
    screen_stack_any_listeners "$@"
  ) | sort -u | tr '\n' ' ')"
  if [ -n "${stubborn// /}" ]; then
    for g in $pgids; do pkill -KILL -g "$g" 2>/dev/null || true; done
    for pid in $stubborn; do kill -KILL "$pid" 2>/dev/null || true; done
    echo "SIGKILL'd stubborn process(es):$stubborn"
  fi

  screen_stack_sweep_strays "$pids" "$self_pgid" "$@"

  if [ "$existed" = 1 ]; then
    echo "stopped session '$session' ($kind)"
  else
    echo "no '$session' session — leftovers swept"
  fi
}

# ----------------------------------------------------------------------
# Selftest — spins a throwaway session with the hostile shapes (TERM-
# ignoring listener, setpgid'd grandchild, external --port stray) and
# asserts screen_stack_kill leaves nothing behind.
# ----------------------------------------------------------------------
screen_stack_selftest() {
  local sname="screen-stack-selftest" port="" p stray_pid fails=0
  command -v python3 >/dev/null 2>&1 || { echo "selftest: python3 missing" >&2; return 1; }

  for p in $(seq 18990 18999); do
    if ! screen_stack_port_in_use "$p"; then port="$p"; break; fi
  done
  if [ -z "$port" ]; then echo "selftest: no free port in 18990-18999" >&2; return 1; fi

  screen_stack_new_window "$sname" w0 'sleep 970'
  screen_stack_new_window "$sname" w1 \
    "python3 -c 'import signal,socket,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind((\"\",$port));s.listen(1);time.sleep(972)'"
  screen_stack_new_window "$sname" w2 \
    "python3 -c 'import os,time;os.setpgid(0,0);time.sleep(973)' & sleep 974"
  sleep 1
  # Stray OUTSIDE the session carrying the test port on its cmdline.
  python3 -c 'import os,time;os.setpgid(0,0);time.sleep(975)' --port "$port" &
  stray_pid=$!

  echo "selftest: tearing down '$sname' (:$port, backend $SCREEN_STACK_BACKEND_RESOLVED)"
  screen_stack_kill "$sname" "$port"

  local left=""
  if screen_stack_session_exists "$sname"; then echo "FAIL: session alive"; fails=1; fi
  if screen_stack_port_in_use "$port"; then echo "FAIL: :$port still listening"; fails=1; fi
  left="$left $(pgrep -f 'sleep 97[0-9]' 2>/dev/null || true)"
  left="$left $(pgrep -f 'time\.sleep\(97' 2>/dev/null || true)"
  left="$left $(pgrep -f "port $port" 2>/dev/null || true)"
  left="$(printf '%s\n' $left | sort -u | tr '\n' ' ')"
  if [ -n "${left// /}" ]; then echo "FAIL: survivors:$left"; fails=1; fi
  if kill -0 "$stray_pid" 2>/dev/null; then echo "FAIL: stray alive"; fails=1; fi

  # Last-resort cleanup so a failed selftest never leaks.
  for p in $left; do kill -9 "$p" 2>/dev/null || true; done
  kill -9 "$stray_pid" 2>/dev/null || true
  local ref
  ref="$(screen_stack_session_ref "$sname")"
  if [ -n "$ref" ]; then screen -S "$ref" -X quit >/dev/null 2>&1 || true; fi
  for p in $(screen_stack_daemon_pidfiles "$sname"); do rm -f "$p"; done
  for p in $(screen_stack_session_logs "$sname"); do rm -f "$p" "$p.1"; done

  if [ "$fails" = 0 ]; then echo "selftest: PASS"; return 0; fi
  echo "selftest: FAIL" >&2; return 1
}

# ----------------------------------------------------------------------
# CLI mode — only when executed, not when sourced.
# ----------------------------------------------------------------------
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -euo pipefail
  case "${1:-}" in
    kill)
      shift
      if [ $# -lt 1 ]; then
        echo "usage: screen_stack.sh kill SESSION [PORTS...]" >&2; exit 2
      fi
      screen_stack_kill "$@"
      ;;
    exists)
      screen_stack_session_exists "${2:?usage: screen_stack.sh exists SESSION}"
      ;;
    attach)
      screen_stack_attach "${2:?usage: screen_stack.sh attach SESSION}"
      ;;
    selftest)
      screen_stack_selftest
      ;;
    backend)
      screen_stack_resolve_backend
      echo "$SCREEN_STACK_BACKEND_RESOLVED"
      ;;
    -h|--help|"")
      cat <<EOF
screen_stack.sh — shared lifecycle for GNU-screen-hosted services.

  kill SESSION [PORTS...]   TERM → ${SCREEN_STACK_KILL_GRACE}s grace → KILL the
                           session's process tree; sweeps leftover
                           listeners and --port strays on PORTS
  exists SESSION            exit 0 iff the screen session exists
  attach SESSION            exec screen -x SESSION
  selftest                  teardown test on a throwaway session
  backend                   print the resolved backend (screen|daemon)

SCREEN_STACK_BACKEND=auto|screen|daemon picks the supervisor (auto
probes screen; daemon = detached setsid process + pidfile + log).

Source it instead: . ~/.local/lib/screen_stack.sh
Canonical copy: scripts/screen_stack.sh in the port-keeper repo
EOF
      ;;
    *)
      echo "unknown command: $1 (try --help)" >&2; exit 2 ;;
  esac
fi
