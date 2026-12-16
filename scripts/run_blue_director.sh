#!/usr/bin/env bash
# *** FROZEN — legacy fallback ***
# Superseded by the Python port in scripts/blauncher/ (exec'd by
# scripts/bdirector, scripts/bdev and scripts/e2e/e2e-env-reset.sh).
# This file stays in the repo as the manual fallback — flip the
# commented LAUNCHER line at those exec sites to switch back. New
# lifecycle work lands in Python only; this script no longer receives
# feature mirrors.
#
# Local lifecycle launcher for the bluedirector stack — voice server,
# director, blue-agent sidecars, vite client and optional BlueHUD, each
# in its own window of a detached GNU screen session (or detached
# setsid processes where screen can't run).
#
#   launch:  run_blue_director.sh [-e ENV]
#   attach:  screen -r bluebutton[-ENV]   (Ctrl+A D detaches again)
#   ops:     -s|-b|-r|-k|-S <svc[,svc...]> (see below)
#
# Window map (Ctrl+A <n>):  0 = placeholder shell
#                           1 = voice        (:8765)
#                           2 = agent        (:8766)
#                           3 = sidecar      (:8767)  — private mode only
#                           4 = secagent     (:8771)  — agent-user sidecar
#                                                       for the secretary session
#                           5 = client       (:5177)
#                           6 = hud          (:5178)  — opt-in
# (numbers shift when services are omitted)
#
# --home DIR sets the secretary home: server cwd and runtime state
# (under .storage/: conversations, recordings, voices; plans/, memory/
# stay at the root). The repo (this script's dir) only supplies the
# code — PYTHONPATH + uv --project.
#
# Service ops — every service can be started, stopped and restarted
# independently, whether or not it booted with the stack:
#
#   -s LIST  start    launch stopped services (no-op when running)
#   -b LIST  build    per-service build step (web: npm install + bundle
#                     + relaunch preview · hud: pnpm install ·
#                     docker: image rebuild; others: nothing to build)
#   -r LIST  restart  TERM → grace → KILL, then relaunch; starts the
#                     service when it isn't running
#   -k LIST  kill     stop services; env windows keep their shell (a
#                     later -s relaunches in place) — --kill-window
#                     removes the window too
#   -S LIST  status   per-service status (bare -S = the whole stack)
#   -p PAIRS per-service ports: -p web=6177,vo=9765
#   -br      open the client in a browser (never automatic)
#
# LIST takes service keys, aliases, keeper roles or the groups
# env|shared|all (env = this env's services incl. docker containers;
# shared = stt, pkeeper, gitserver, shared sidecar). -ls|--list-services
# prints the service table (keys, aliases, roles, scopes) and exits.
# Ops combine freely; execution order is deterministic: kills →
# restarts → builds/starts, service-table order within each phase.
# Examples: -k env (full env teardown), -r dr,web, -s hud, -k wk -s vo.
#
# Starts and restarts always build their service's command fresh
# from this invocation's ports/env/flags — the recorded .hist never
# decides what runs; it only seeds the window's bash history, carries
# the command past screen's 1KB stuff limit, and locates the running
# listener a restart has to kill. Each service window gets a bash history
# seeded with its launch command — kill a server with Ctrl+C and
# ↑ + Enter restarts it by hand. Shared services (stt, pkeeper, the
# shared sidecar, gitserver) affect every env — their
# ops warn, ignore -e, and refuse to touch another user's session or
# port.
#
# Docker runtimes are auto-detected from the env's agent_config.yaml:
# containers come up BEFORE any window (a failed `bsec docker up`
# aborts the launch in this terminal), and each dockerized agent user
# gets a `docker logs -f` window — `docker-<user>` (or docker-secagent /
# docker-director). The `dk` service covers every docker-run service
# of the env: -r dk bounces the containers, -k dk downs them,
# -s dk brings them up, -b dk rebuilds the images.
# BLUEDIRECTOR_DOCKER_SIDECARS (JSON user→url from `bsec docker urls`)
# is exported when unset so the director reaches each container's
# sidecar without a config sidecar_url.
#
# -e/--env names a parallel environment: the screen session becomes
# 'bluebutton-<env>', window titles get the env label, and the servers
# read ~/.config/blue-secretary/<env>.config.yaml +
# <env>.agent_config.yaml (BLUEDIRECTOR_ENV — strict: the prefixed
# files must exist). `e2e` aliases dev_e2e. Ports are per-env —
# -p svc=port supplies them (bdirector resolves them from Port
# Keeper). Cross-service wiring rides env vars set inside each
# window: BLUEBUTTON_AGENT_URL (voice→agent), BLUEBUTTON_RUNNER_URL
# (agent→sidecar), BLUEBUTTON_VOICE_PORT / BLUEBUTTON_AGENT_PORT /
# BLUEBUTTON_ENV (vite proxies + env badge). The config.yaml values
# stay as fallback when unset. PKEEPER_GROUP / PKEEPER_ENV ride along
# too so tools spawned inside a window (e.g. secretary-tools from the
# secagent's Devin session) resolve ports via Port Keeper.
# BLUE_REPO_{SHA,BRANCH,DATE,DIRTY} freeze each window's code checkout
# at boot ($ROOT for the bluedirector services + vite, $SIDECAR_DIR
# for the blue-agent sidecars) — GET /version reports it.
#
# --sidecar shared keeps the blue-agent sidecar in its own 'blue-agent'
# screen session, reused if already running — for checkouts sharing
# the same blue-agent repo. -k env never touches it; -k wk does.
# private (default) runs it as a window of this session.
#
# The shared STT service ('blue-stt' screen session) holds the single
# whisper model every env's voice server transcribes against — the
# voice windows get BLUEBUTTON_STT_URL instead of loading mlx-whisper
# in-process. It unloads the model after its idle timeout and reloads
# on the next request. -k env never touches it; -k stt does.
# --stt-reuse-only never starts it (uploaded takes and voice
# transcription fall back to their groq config meanwhile).
#
# Secrets live outside the shared home now:
# ~/.config/blue-secretary/local.env is sourced (set -a) before the
# session is created — GROQ_API_KEY, ... The legacy
# $HOME_DIR/.local.env still works with a deprecation warning.
#
# Remote access (phone, other tailnet devices): --ts-port PORT publishes
# the stack through Tailscale Serve on https://<machine>.ts.net:PORT —
# / → vite client, /agent → director, /voice → voice server (the same
# paths the vite proxy uses); the secagent stays internal. The servers
# keep listening on loopback only — under docker runtimes the mounts
# still work: the containers publish the same keeper ports on
# 127.0.0.1, and a mount is taken whenever its backend port answers.
# Mounts are added on a full launch and removed by -k env. `tail` is a
# control service (no window): -s tail republishes, -k tail unpublishes,
# -S tail shows every mount's backend reachability; a publish failure
# warns in the launch summary and in -S. The allow-lists a published
# stack needs come from the caller's environment:
# BLUE_WEB_CLIENT_ALLOW_HOST (vite Host check),
# BLUE_DIRECTOR_ALLOW_ORIGIN, VOICE_SERVER_ALLOW_ORIGIN (browser
# Origin check) — comma-separated hosts.
#
# The Port Keeper daemon (:3000) is a required stack service — the
# secretary agent user resolves ports through it (registry.yaml is
# owner-private). It runs as a shared 'port-keeper' screen session,
# reused across envs; -k env never touches it.
#
# Cross-user: the shared services (port-keeper, blue-stt, the shared
# blue-agent sidecar) may belong to another user — e.g. the owner's keeper
# serving the 'secretary' user's dev stack. Their screen sessions and
# (unprivileged, on macOS) their lsof entries are invisible to us, so
# detection is by port: a port that answers its health URL is reused
# as-is, a free port gets our own session, a port that is taken but
# unhealthy aborts. Stops only ever touch our own sessions and
# listeners.
#
# Supervisor (--supervisor auto|screen|daemon, default auto): GNU
# screen where it works; where it can't create sessions (macOS's
# /usr/bin/screen for service users like 'secretary' — no login
# session) every window becomes a detached setsid process instead,
# output appended to ~/.cache/blue-secretary/logs/<session>-<svc>.log
# and its PID kept in screen-sessions/<session>@<svc>.pid. -k, -S and
# the shared-service reuse work the same; there is no attach —
# `tail -f` the logs (see docs/operations/dev-as-secretary.md).
set -euo pipefail

# ----------------------------------------------------------------------
# Defaults & globals
# ----------------------------------------------------------------------
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

ENV=""
SESSION="bluebutton"
SHARED_SESSION="blue-agent"
STT_SESSION="blue-stt"

VOICE_PORT=8765
AGENT_PORT=8766
SIDECAR_PORT=8767
SECAGENT_PORT=8771
CLIENT_PORT=5177
HUD_PORT=5178
STT_PORT=8773
SMS_PORT=8791
SIDECAR_DIR="$ROOT/blue-agent"
SIDECAR_MODE="private"
HOME_DIR=""
HOME_EXPLICIT=0         # --home given — docker home resolution must
                        # not override it
PKEEPER_DIR="$ROOT/port-keeper"
PKEEPER_PORT="${PORT_KEEPER_PORT:-3000}"  # same override the pkeeper client honours

# Default boot set — the services a bare launch starts. Linux runs
# single-user (host-single mode) without voice (and therefore without
# the shared STT).
RUN_VOICE=1
RUN_AGENT=1
RUN_SIDECAR=1
RUN_SECAGENT=1
RUN_CLIENT=1
RUN_HUD=0             # hud is opt-in: -s hud / -r hud / -b hud
RUN_STT=1
RUN_ANDROID=0         # env_services-declared shared adb-reverse supervisor
RUN_GIT=0             # env_services-declared shared gitserver
STT_REUSE_ONLY=0      # --stt-reuse-only: never start the shared STT ourselves
SEED_GRANTS=1         # --no-seed-grants: the keeper already provisioned them
NO_SECAGENT=0         # secagent absent from the wanted set — skips a
                      # dockerized secagent container too, not just
                      # the window
SINGLE_USER=0
if [ "$(uname -s)" = Linux ]; then
  SINGLE_USER=1
  RUN_VOICE=0
  RUN_STT=0
fi
TS_PORT=""            # --ts-port: Tailscale Serve https port, empty = unpublished
TS_LOG=/dev/null

RELOAD=0
OPEN_BROWSER=0        # -br: browser is opt-in
ATTACH=0
KILL_WINDOW=0         # --kill-window: -k removes the window shell too
PK_REINSTALL=0
ECHO=0
CLIENT_PREVIEW=0      # --preview: client serves the built bundle

# Ops — per action, explicit service keys go in *_KEYS and group
# tokens (env/shared/all) in *_GROUPS; the groups matter because a
# group restart only touches services already in the stack while an
# explicitly named one always restarts (stopped = start). The
# expanded union is derived into OPS_<ACTION> once --sidecar is final.
OPS_KILL_KEYS="";  OPS_KILL_GROUPS=""
OPS_RESTART_KEYS=""; OPS_RESTART_GROUPS=""
OPS_START_KEYS=""; OPS_START_GROUPS=""
OPS_BUILD_KEYS=""; OPS_BUILD_GROUPS=""
OPS_KILL=""; OPS_RESTART=""; OPS_START=""; OPS_BUILD=""
OPS_STATUS=""         # -S|--status [LIST] — flat, no gating
STATUS_IMPLICIT_ALL=0 # bare -S — every service, old full-report shape
DOCKER_UP_BUILD=0     # -b docker — rebuild images before containers start

# Docker runtime state — resolved by docker_detect() from the env's
# agent_config.yaml (runtime: docker agent_users +
# agent.secretary.user.runtime: docker for the secagent). DENV is
# the bsec env default ('dev' when -e is unset).
BSEC="$ROOT/scripts/bsec"
DOCKER_USERS=""
DOCKER_SECAGENT=""      # user name of a dockerized secagent (its
                        # blue-secagent-<env> container replaces
                        # the host secagent window)
DOCKER_DIRECTOR=""      # "1" when agent.secretary.runtime: docker —
                        # the blue-director-<env> container replaces
                        # the host agent window
DENV="dev"

SHARED_PORTS_DIR="$HOME/.cache/blue-secretary/screen-sessions"
PORTS_DIR=""          # resolved under HOME_DIR in validate_options
SUPERVISOR=""         # --supervisor: auto|screen|daemon ("" = env/auto)
# Daemon-backend state for screen_stack.sh — pidfiles next to the
# .hist/port records, logs in their own dir. Not exported: the
# port-keeper launcher keeps its own lib defaults.
SCREEN_STACK_RUN_DIR="$SHARED_PORTS_DIR"
SCREEN_STACK_LOG_DIR="$HOME/.cache/blue-secretary/logs"

RESTART_WAIT="${RESTART_WAIT:-30}"   # seconds to wait for a relaunched port

# ----------------------------------------------------------------------
# The one service table — every service lifecycle op derives from it:
# flag lookup, group expansion, dispatch order (rows run top to
# bottom, deps first) and the shared-service warnings.
#
#   key      alias  keeper role            scope    health    port var     build
SVC_TABLE="
pkeeper   pk     port-keeper            shared   /healthz  PKEEPER_PORT -
stt       stt    stt-server             shared   /health   STT_PORT     -
sidecar   wk     blue-agent             sidecar  /docs     SIDECAR_PORT -
secagent  sec    blue-agent-secretary   env      /docs     SECAGENT_PORT -
agent     dr     blue-director          env      /health   AGENT_PORT   -
voice     vo     voice-server           env      /health   VOICE_PORT   -
client    web    blue-web-client        env      /         CLIENT_PORT  web
hud       hud    blue-hud               env      /         HUD_PORT     hud
docker    dk     docker-agents          env      -         -            docker
tail      tailscale -                   env      -         -            -
gitserver git    blue-gitserver         shared   -         -            -
android   and    -                     shared   -         -            -
smsclient  sms   blue-sms-client       env      /health   SMS_PORT     -
telegram  tg    blue-telegram-client  env      -         -            -
"

# android: the shared adb-reverse supervisor (`bsec android`) — no
# window, no container, no port: its ops delegate to `bsec android
# up|down|status`. Shared like gitserver — `env` teardown never stops
# it, even when env_services names it.

# telegram: the env's own client — a host window on bare-metal envs,
# the blue-telegram-<env> container when the env dockerizes. Portless:
# it long-polls the Bot API; its keeper role only holds the bot token.
#
# smsclient: the env's own SMS client — same dual-mode shape (host
# window / blue-sms-<env> container), but it DOES listen: the phone
# app connects to its keeper port (localhost-only either way — the
# container publishes 127.0.0.1, the window binds --bind 127.0.0.1 —
# reached via `adb reverse`, never the LAN). Opt-in: only envs that
# have an <env>.sms-client.yaml config participate (`bsec smsclient
# up --env` or an explicit -s sms is the opt-in).

# Env-scope services — `env` group members (sidecar joins only in
# private mode; shared mode puts it in the `shared` group).
ENV_SVCS="secagent agent voice client hud docker smsclient"

# svc_lookup TOKEN → service key matching a key, alias or keeper role
# ("" when unknown). The bdocker-canonical spellings (director, workers)
# map onto this table's legacy keys — both launchers share the service
# vocabulary.
svc_lookup() {
  local key alias role tok="$1" line
  line="$(printf '%s\n' "$SVC_TABLE" | awk 'NF')"
  while read -r key alias role _; do
    [ -n "$key" ] || continue
    case "$tok" in "$key"|"$alias"|"$role") echo "$key"; return 0 ;; esac
  done <<<"$line"
  case "$tok" in
    director) echo agent ;;
    workers)  echo docker ;;
  esac
  return 0
}

# svc_field KEY COLUMN → that column of KEY's row.
svc_field() {
  printf '%s\n' "$SVC_TABLE" | awk -v k="$1" -v c="$2" '$1 == k { print $c }'
}

svc_port() { local v; v="$(svc_field "$1" 6)"; [ "$v" != - ] && printf '%s' "${!v}"; }
svc_scope() {
  local s; s="$(svc_field "$1" 4)"
  if [ "$s" = sidecar ]; then
    if [ "$SIDECAR_MODE" = shared ]; then s=shared; else s=env; fi
  fi
  printf '%s' "$s"
}
svc_health() { svc_field "$1" 5; }
svc_known_list() {
  printf '%s\n' "$SVC_TABLE" | awk 'NF { printf "%s%s", sep, $1; sep="," }'
}

# Expand service tokens (keys, aliases, roles, groups) into keys.
# Groups: env = env-scope services, shared = shared-scope services
# (sidecar follows --sidecar), all = both.
svc_expand() {
  local tok key out="" line
  for tok in "$@"; do
    case "$tok" in
      env)    out="$out $(svc_group env)" ;;
      shared) out="$out $(svc_group shared)" ;;
      all)    out="$out $(svc_group env) $(svc_group shared)" ;;
      *)
        key="$(svc_lookup "$tok")"
        [ -n "$key" ] || { echo "unknown service '$tok' (known: $(svc_known_list), env, shared, all)" >&2; exit 1; }
        out="$out $key" ;;
    esac
  done
  printf '%s' "${out# }"
}

# env_services — the agent_config.yaml root list that redefines the
# `env` group for this env (same key bdocker reads). Resolved once,
# lazily, via `bsec env-services` — empty output means the built-in
# set applies. Members may name shared-scope rows (stt/git/and): they
# ride UP with the env, but env teardown stays shared-safe.
ENV_SERVICES_DONE=0 ENV_SERVICES_RESOLVED=""

env_services_resolve() {
  [ "$ENV_SERVICES_DONE" = 1 ] && return 0
  ENV_SERVICES_DONE=1
  [ -x "$BSEC" ] || return 0
  local tok key out=""
  while read -r tok; do
    [ -n "$tok" ] || continue
    case "$tok" in
      env)
        echo "env_services: 'env' is self-referential — list the env's services explicitly" >&2
        exit 1 ;;
      shared|all)
        out="$out $(svc_scope_group "$tok")"
        [ "$tok" = all ] && out="$out $(svc_scope_group env)" ;;
      *)
        key="$(svc_lookup "$tok")"
        [ -n "$key" ] || {
          echo "env_services: unknown service '$tok' (known: $(svc_known_list), shared, all)" >&2
          exit 1
        }
        out="$out $key" ;;
    esac
  done <<EOF
$("$BSEC" env-services --env "${ENV:-dev}" 2>/dev/null || true)
EOF
  ENV_SERVICES_RESOLVED="$(printf '%s\n' $out | awk 'NF && !seen[$1]++' \
    | tr '\n' ' ')"
  ENV_SERVICES_RESOLVED="${ENV_SERVICES_RESOLVED% }"
}

# env_services_has KEY — declared in the env's env_services set.
env_services_has() {
  env_services_resolve
  [ -n "$ENV_SERVICES_RESOLVED" ] || return 1
  op_list_has "$1" "$ENV_SERVICES_RESOLVED"
}

# Raw scope walk — never consults env_services (the resolver itself
# uses it for shared/all so an `all` token can't recurse into `env`).
svc_scope_group() {
  local key alias role scope portvar build line out=""
  line="$(printf '%s\n' "$SVC_TABLE" | awk 'NF')"
  while read -r key alias role scope portvar build _; do
    [ -n "$key" ] || continue
    # tail joins the env group only while this env is tailnet-bound —
    # `-k env` covers it; unpublished envs don't list it.
    [ "$key" = tail ] && [ -z "$TS_PORT" ] && continue
    [ "$(svc_scope "$key")" = "$1" ] && out="$out $key"
  done <<<"$line"
  printf '%s' "${out# }"
}

# Service group → keys. `env` is the env's env_services list when
# agent_config.yaml declares it; otherwise the table's env-scope rows.
svc_group() {
  if [ "$1" = env ]; then
    env_services_resolve
    [ -n "$ENV_SERVICES_RESOLVED" ] \
      && { printf '%s' "$ENV_SERVICES_RESOLVED"; return 0; }
  fi
  svc_scope_group "$1"
}

ops_add() { # ops_add VARNAME key
  eval "case \" \$${1} \" in *\" $2 \"*) ;; *) ${1}=\"\${${1}:+\${${1}} }$2\" ;; esac"
}

ops_any() {
  [ -n "$OPS_KILL_KEYS$OPS_KILL_GROUPS$OPS_RESTART_KEYS$OPS_RESTART_GROUPS" ] \
    || [ -n "$OPS_START_KEYS$OPS_START_GROUPS$OPS_BUILD_KEYS$OPS_BUILD_GROUPS" ]
}

# ----------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------
# The help body lives in its own function so the heredoc stays out of
# the $( ) substitution: bash 3.2 (macOS /bin/bash) parses a heredoc
# body inside $( ) as shell code — an apostrophe or unbalanced paren
# in the text breaks the whole script's syntax check.
usage_text() {
  cat <<'EOF'

  -e,  --env NAME           Env label — session 'bluebutton-NAME' + window
                            titles (dev|beta|e2e alias to the named envs;
                            e2e = dev_e2e)
  -p,  --ports SVC=PORT[,SVC=PORT...]
                            Per-service port assignment — keys or aliases:
                            vo voice (8765) · dr director (8766) · wk
                            sidecar (8767) · sec secagent (8771) · web
                            client (5177) · hud HUD (5178) · stt (8773) ·
                            sms SMS client (8791)
      --sidecar-dir DIR     blue-agent repo (default <repo>/blue-agent)
      --pkeeper-dir DIR     port-keeper repo (default <repo>/port-keeper)
      --sidecar MODE        shared|private (default private)
      --single-user         Run as the current user — host-single mode
                            (Linux default; no account isolation)
      --multi-user          Isolated OS accounts — host-multi mode; undoes
                            the Linux host-single default (needs `bsec user
                            add` users + agent.secretary.user in the config)
      --stt-reuse-only      Use the shared STT only if it already answers;
                            never start it (ephemeral envs — RAM). Down →
                            warn, takes fail until it answers (groq fallback aside)
      --no-seed-grants      Skip the registry grant seeding (keeper-
                            provisioned envs, e.g. bdev ephemeral ones)
      --ts-port PORT        Publish the stack on the tailnet through
                            Tailscale Serve at https://<machine>:PORT
                            (/ client, /agent, /voice); removed by -k env
      --home DIR            Secretary home dir (default: $ROOT/secretary-home)
      --reload              Pass --reload to the uvicorn servers
      --echo                Secretary echo backend (testing, no agent sidecar)
      --preview             Client serves the built bundle (vite preview)
                            instead of the dev server — applies to any
                            web start/restart of this invocation
      --pkeeper-reinstall   Reinstall the port-keeper package + shim
                            from --pkeeper-dir before launching (beta
                            stacks — the shim tracks the launching env)

  Service ops (LIST = keys/aliases/roles or env|shared|all; see the
  service table: vo dr wk sec web hud dk stt pk git and sms tg tail — the
  bdocker-canonical names director|workers also resolve):

  -s,  --start LIST         Start stopped services; no-op when running —
                            'env' tops up every missing service of this
                            env session, a fresh session gets a
                            partial stack
  -b,  --build LIST         Per-service build step: web = npm install +
                            bundle build + relaunch in preview mode (the
                            built bundle instead of `npm run dev`), hud =
                            pnpm install, docker = image rebuild; other
                            services report nothing to build
  -r,  --restart LIST       Restart running services in place — TERM →
                            grace → KILL the window process group,
                            relaunch a freshly built command (same as
                            -s: current ports/env/flags); a stopped
                            service is started instead
  -k,  --kill LIST          Stop services. 'env' tears the whole session
                            down (all windows + docker containers +
                            tailscale mounts); a single env service
                            keeps its window shell — --kill-window
                            removes it; shared services stop their own
                            session/daemon
      --kill-window         With -k: also kill the window shell
                            (default keeps it — a later -s relaunches
                            in place and the .hist survives either way)
  -S,  --status [LIST]      Per-service status; bare -S reports the whole
                            stack (exit 1 when an expected service is down)
  -ls, --list-services      Print the service table — every key, alias,
                            keeper role and scope the LISTs accept —
                            and exit (bdirector -ls shows it too)
  -br, --browser            Open the client in a browser
  -x,  --attach             Attach to the '$SESSION' screen session
                            (daemon backend: prints the log paths)
      --supervisor MODE     auto|screen|daemon (default auto — screen if it
                            can create sessions, else detached processes
                            with pidfiles + ~/.cache/blue-secretary/logs)
  -v,  --version            Print the checkout version stamp
  -h,  --help               Show this help

Shared-service ops sit on top of the bsec lifecycle commands —
`-k git` maps to `bsec gitserver down`, `-s git` to `bsec gitserver
up`, `and` → `bsec android` (the shared adb-reverse supervisor),
likewise `dk` → `bsec docker`. The `tg` and `sms` services are
env-scope: a host window on bare-metal envs, the blue-telegram-<env>
/ blue-sms-<env> container (`bsec telegram|smsclient --env`) when
dockerized — both opt-in per env (tg needs a bot token; sms an
<env>.sms-client.yaml config or an env_services member).

Bare launch (no ops) boots the env set — voice, agent, sidecar,
secagent, client, docker containers + shared stt/sidecar ensure —
then attaches tailscale when --ts-port is set. The env's
agent_config.yaml `env_services` list replaces that built-in set
(same tokens the -s lists take — shared members like stt/and ride
UP with the env; env teardown stays shared-safe and never stops
them). Servers run detached
inside screen — attach with: screen -r $SESSION
(or, daemon backend: tail -f ~/.cache/blue-secretary/logs/$SESSION-*.log)
EOF
}

usage() {
  printf 'Usage: %s [options]\n' "${0##*/}"
  local help
  help="$(usage_text)"
  help="${help//\$SESSION/$SESSION}"
  help="${help//\$ROOT/$ROOT}"
  printf '\n%s\n' "$help"
}

# The service table for humans — bdirector's -ls lands here too.
list_services() {
  printf '%-10s %-6s %-22s %-8s %-10s %-11s %s\n' \
    "key" "alias" "keeper role" "scope" "health" "port var" "build"
  printf '%s\n' "$SVC_TABLE" | awk 'NF {
    printf "%-10s %-6s %-22s %-8s %-10s %-11s %s\n", $1,$2,$3,$4,$5,$6,$7 }'
  printf '\ngroups: env (this env) · shared (host-wide infra) · all — any key, alias or keeper role above addresses a service in -s/-b/-r/-k/-S lists\n'
  printf 'env group: agent_config.yaml env_services replaces the built-in set when the key is set\n'
}

print_version() {
  local v; v="$(repo_version_env "$ROOT" 2>/dev/null || true)"
  if [ -n "$v" ]; then
    eval "$v"
    echo "blue-secretary ${BLUE_REPO_BRANCH:-unknown} ${BLUE_REPO_SHA:-unknown} (${BLUE_REPO_DATE:-unknown}) dirty=${BLUE_REPO_DIRTY:-?}"
  else
    echo "blue-secretary (no git checkout)"
  fi
}

env_ports_file() { printf '%s/%s' "$PORTS_DIR" "$SESSION"; }
shared_ports_file() { printf '%s/%s' "$SHARED_PORTS_DIR" "$SHARED_SESSION"; }
stt_ports_file() { printf '%s/%s' "$SHARED_PORTS_DIR" "$STT_SESSION"; }

# Client installs — a `server_url:` in port_keeper.yaml means the :3000
# daemon owns the registry and this user's local registry.yaml (if any)
# is not authoritative. Same check scripts/install + the pkeeper shim
# apply.
pk_client_mode() {
  local yaml="${PORT_KEEPER_CONFIG:-$HOME/.config/port-keeper/port_keeper.yaml}"
  [ -f "$yaml" ] \
    && grep -qE '^server_url:[[:space:]]*[^[:space:]#]' "$yaml"
}

# Window title for an env service (env label suffix).
svc_title() { printf '%s' "$1${ENV:+:$ENV}"; }

# .hist / .pgid records for one window. Env windows live under
# PORTS_DIR, shared-session windows under SHARED_PORTS_DIR.
win_hist()   { printf '%s/%s-%s.hist' "$2" "$1" "$(printf '%s' "$3" | tr ': ' '__')"; }
win_marker() { printf '%s/%s-%s.pgid' "$2" "$1" "$(printf '%s' "$3" | tr ': ' '__')"; }

# The recorded launch set — 'svc port' pairs, one per line. Bare
# number lines (pre-lifecycle format) come back with an empty svc.
ports_file_read() { cat "$1" 2>/dev/null || true; }

# Port recorded for SVC in env_ports_file ("" when absent or in the
# legacy svc-less format).
ports_file_get() {
  ports_file_read "$(env_ports_file)" | awk -v s="$1" '$1 == s { print $2 }'
}

# All recorded ports (any format).
ports_file_ports() {
  ports_file_read "$(env_ports_file)" | awk 'NF { print $NF }'
}

# Services recorded in env_ports_file — legacy bare ports map back
# through the current port vars.
ports_file_svcs() {
  local line svc port
  ports_file_read "$(env_ports_file)" | while read -r svc port; do
    [ -n "$svc" ] || continue
    if [ -n "$port" ]; then echo "$svc"; continue; fi
    port="$svc"
    for svc in $ENV_SVCS; do
      [ "$(svc_port "$svc")" = "$port" ] && { echo "$svc"; break; }
    done
  done
}

ports_file_set() { # svc port — upsert into env_ports_file
  local svc="$1" port="$2" f tmp
  f="$(env_ports_file)"; mkdir -p "$PORTS_DIR"
  tmp="$(mktemp "${TMPDIR:-/tmp}/blueports.XXXXXX")"
  ports_file_read "$f" | awk -v s="$svc" '$1 != s' > "$tmp"
  printf '%s %s\n' "$svc" "$port" >> "$tmp"
  mv "$tmp" "$f"
}

ports_file_del() { # svc — drop from env_ports_file
  local f tmp
  f="$(env_ports_file)"
  [ -f "$f" ] || return 0
  tmp="$(mktemp "${TMPDIR:-/tmp}/blueports.XXXXXX")"
  awk -v s="$1" '$1 != s' "$f" > "$tmp"
  mv "$tmp" "$f"
}

# ----------------------------------------------------------------------
# Docker runtime — detection, bring-up, teardown
#
# The env's agent_config.yaml decides which agent_users are
# dockerized (runtime: docker per user) and whether the secagent is
# (agent.secretary.user.runtime: docker). Containers come up BEFORE
# any screen window — a failure aborts the launch in the invoking
# terminal; the services' screen windows then just tail
# `docker logs -f`. A dockerized secagent replaces the host secagent
# window entirely (RUN_SECAGENT=0): its blue-secagent-<env>
# container publishes the env's blue-agent-secretary keeper port, so
# BLUEBUTTON_SECAGENT_URL keeps working unchanged. A dockerized
# director (agent.secretary.runtime: docker) replaces the
# host agent window the same way (RUN_AGENT=0).
# ----------------------------------------------------------------------
docker_detect() {
  DOCKER_USERS="" DOCKER_SECAGENT="" DOCKER_DIRECTOR="" \
    DOCKER_TELEGRAM="" DOCKER_SMS="" DENV="${ENV:-dev}"
  [ -x "$BSEC" ] || return 0
  # agent.env_mode: docker-single — the env's whole lifecycle is
  # bdocker's fat container; the host launcher must never start host
  # windows for it.
  local env_mode
  env_mode="$("$BSEC" env-mode --env "$DENV" 2>/dev/null || true)"
  if [ "$env_mode" = "docker-single" ]; then
    echo "env '$DENV' declares agent.env_mode: docker-single — the whole env is one container owned by bdocker (bdocker -e $DENV up); the host launcher refuses it" >&2
    exit 1
  fi
  # The configured dockerized secagent's user name — probed even
  # under --no-secagent so bring-up can skip it while a full teardown
  # still removes a stale container.
  DOCKER_SECAGENT="$("$BSEC" docker secagent --env "$DENV" 2>/dev/null \
    | grep -E '^[A-Za-z0-9_-]+$' || true)"
  # agent.secretary.runtime: docker — the director container
  # replaces the host agent window.
  "$BSEC" docker secretary --env "$DENV" >/dev/null 2>&1 && \
    DOCKER_DIRECTOR=1
  local users_args=(--env "$DENV")
  [ "$NO_SECAGENT" = 1 ] && users_args+=(--no-secagent)
  DOCKER_USERS="$("$BSEC" docker users "${users_args[@]}" 2>/dev/null \
    | grep -E '^[A-Za-z0-9_-]+$' | tr '\n' ' ' || true)"
  DOCKER_USERS="${DOCKER_USERS% }"
  # A dockerized secagent lives in its container — no host window;
  # `bsec docker up` (docker_bringup) publishes its keeper port.
  if [ -n "$DOCKER_SECAGENT" ]; then
    RUN_SECAGENT=0
  fi
  if [ -n "$DOCKER_DIRECTOR" ]; then
    RUN_AGENT=0
  fi
  # Any docker runtime puts the env's client containers in docker too
  # (telegram + sms) — bare-metal envs get the host windows instead.
  if [ -n "$DOCKER_USERS" ] || [ -n "$DOCKER_SECAGENT" ] \
      || [ -n "$DOCKER_DIRECTOR" ]; then
    DOCKER_TELEGRAM=1
    DOCKER_SMS=1
  fi
  if [ -n "$DOCKER_SECAGENT" ] || [ -n "$DOCKER_DIRECTOR" ]; then
    # `bsec docker home` resolves the same bind-mount path `up`
    # uses (config > env > launch profile) — align the host windows'
    # cwd with it when --home wasn't given explicitly.
    local dhome
    dhome="$("$BSEC" docker home --env "$DENV" 2>/dev/null \
      | grep -E '^/' || true)"
    if [ -n "$dhome" ] && [ "$HOME_EXPLICIT" != 1 ]; then
      HOME_DIR="$dhome"
    fi
  fi
}

# Containers up, fail-fast — runs after ensure_port_keeper (bsec
# registers the containers' published ports through it) and before any
# window exists. Also resolves BLUEDIRECTOR_DOCKER_SIDECARS when the
# launcher didn't (keeper must be answering).
docker_bringup() {
  if [ -n "$DOCKER_USERS" ] && [ -z "$DOCKER_DIRECTOR" ] && [ -z "${BLUEDIRECTOR_DOCKER_SIDECARS:-}" ]; then
    export BLUEDIRECTOR_DOCKER_SIDECARS
    BLUEDIRECTOR_DOCKER_SIDECARS="$("$BSEC" docker urls --env "$DENV" 2>/dev/null || true)"
    [ -z "$BLUEDIRECTOR_DOCKER_SIDECARS" ] && \
      echo "warning: docker sidecar URL resolution failed — docker users fall back to their config sidecar_url" >&2
  fi
  if [ -n "$DOCKER_USERS" ] || [ -n "$DOCKER_DIRECTOR" ] \
      || { [ -n "$DOCKER_SECAGENT" ] && [ "$NO_SECAGENT" = 0 ]; }; then
    local up_args=(--env "$DENV")
    # The secagent/director containers bind-mount the secretary home
    # same-path.
    { { [ -n "$DOCKER_SECAGENT" ] && [ "$NO_SECAGENT" = 0 ]; } \
        || [ -n "$DOCKER_DIRECTOR" ]; } \
      && [ -n "$HOME_DIR" ] && up_args+=(--home "$HOME_DIR")
    [ "$NO_SECAGENT" = 1 ] && up_args+=(--no-secagent)
    [ "$ECHO" = 1 ] && up_args+=(--echo)
    [ "$DOCKER_UP_BUILD" = 1 ] && up_args+=(--build)
    [ -n "${BLUEDIRECTOR_NO_AUTH:-}" ] && up_args+=(--no-auth)
    "$BSEC" docker up "${up_args[@]}" || {
      echo "docker agent containers failed to come up — aborting before screens" >&2
      return 1
    }
  fi
  # The envs' sidecar clients — their own compose projects; reconciles
  # here so a manual `smsclient|telegram down` self-heals on the next
  # bring-up. Only when the env already uses docker — a docker-less
  # env runs them as host windows instead and doesn't want colima
  # started just for a client.
  if [ -n "$DOCKER_USERS" ] || [ -n "$DOCKER_DIRECTOR" ] \
      || [ -n "$DOCKER_SECAGENT" ]; then
    # The env's SMS client is opt-in: only an env whose
    # <env>.sms-client.yaml exists gets one (`bsec smsclient up --env`
    # seeds it = the opt-in). An env_services member counts as the
    # opt-in too.
    if sms_configured || env_services_has smsclient; then
      "$BSEC" smsclient up --env "$DENV" || \
        echo "warning: blue-sms-$DENV failed to come up — SMS path down" >&2
    fi
    # The env's Telegram client — its own compose project; reconciles
    # here so a manual `telegram down` self-heals. It self-skips until
    # the env's TELEGRAM_BOT_TOKEN keeper secret exists.
    "$BSEC" telegram up --env "$DENV" || \
      echo "warning: blue-telegram-$DENV failed to come up — Telegram path down" >&2
  fi
}

# Down BEFORE the port sweep — docker's published-port forwarders
# answer the env's ports and must not be TERM'd out from under live
# containers.
docker_teardown() {
  if [ -n "$DOCKER_USERS" ] || [ -n "$DOCKER_SECAGENT" ] \
      || [ -n "$DOCKER_DIRECTOR" ]; then
    "$BSEC" docker down --env "$DENV" || true
  fi
}

# Every docker-run service of the env (the `dk` service):
# agent-user containers + dockerized secagent/director.
docker_container_names() {
  local u
  for u in $DOCKER_USERS; do
    [ "$u" = "$DOCKER_SECAGENT" ] && continue
    echo "blue-agent-$DENV-$u"
  done
  [ -n "$DOCKER_SECAGENT" ]  && echo "blue-secagent-$DENV"
  [ -n "$DOCKER_DIRECTOR" ]  && echo "blue-director-$DENV"
  [ -n "$DOCKER_TELEGRAM" ]  && echo "blue-telegram-$DENV"
  [ -n "$DOCKER_SMS" ]       && echo "blue-sms-$DENV"
}

docker_container_exists() { docker inspect "$1" >/dev/null 2>&1; }
docker_container_running() {
  [ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" = true ]
}

# start|restart|stop the docker set. Missing containers fall back to
# `bsec docker up` (idempotent reconcile); `docker restart` doubles as
# the start for stopped ones.
docker_svc_op() {
  local op="$1" c rc=0 any=0
  if [ -z "$(docker_container_names)" ]; then
    echo "docker: no docker runtimes configured for env '$DENV'" >&2
    return 1
  fi
  case "$op" in
    start) docker_bringup || rc=1 ;;
    stop)  docker_teardown ;;
    restart)
      for c in $(docker_container_names); do
        if docker_container_exists "$c"; then
          any=1
          echo "docker: restarting container '$c'"
          docker restart "$c" >/dev/null || rc=1
        fi
      done
      # Nothing exists yet — a restart is also a start.
      [ "$any" = 0 ] && { docker_bringup || rc=1; } ;;
    status)
      docker ps -a --filter "name=blue-" \
        --format '  {{.Names}}\t{{.Status}}\t{{.Ports}}' 2>/dev/null || true ;;
  esac
  return "$rc"
}

# ----------------------------------------------------------------------
# Shared services — session-level start/stop
# ----------------------------------------------------------------------

# Port Keeper daemon — required stack service (the secretary agent
# user resolves ports through it; registry.yaml is owner-private). Runs
# as a shared 'port-keeper' screen session reused across envs, like the
# shared sidecar — -k env never touches it.
ensure_port_keeper() {
  if shared_service_healthy "http://127.0.0.1:$PKEEPER_PORT/healthz"; then
    echo "port-keeper answering on :$PKEEPER_PORT — reusing"
    return 0
  fi
  # A client install must never start a keeper of its own — it would
  # serve this user's (non-authoritative) registry.yaml on :3000.
  if pk_client_mode; then
    echo "port-keeper not answering on :$PKEEPER_PORT — client install; start the keeper as its owner" >&2
    return 0
  fi
  "$PKEEPER_DIR/scripts/run_port_keeper_server.sh" \
    -p "$PKEEPER_PORT" -d "$PKEEPER_DIR"
}

stop_pkeeper_session() {
  local script="$PKEEPER_DIR/scripts/run_port_keeper_server.sh"
  [ -x "$script" ] || { echo "pkeeper launcher not found: $script" >&2; return 1; }
  echo "pkeeper: stopping shared 'port-keeper' (affects every env)"
  "$script" -k -p "$PKEEPER_PORT" -d "$PKEEPER_DIR"
}

# Port Keeper daemon restart — its own launcher owns the session (and
# its own screen-stack run dir), so restart = its -k + start; a
# stopped keeper just starts (a restart is also a start).
restart_port_keeper() {
  local script="$PKEEPER_DIR/scripts/run_port_keeper_server.sh" kind
  kind="$(SCREEN_STACK_RUN_DIR="$HOME/.cache/screen-stack/run"; screen_stack_session_kind port-keeper)"
  if [ -z "$kind" ]; then
    if screen_stack_port_open "$PKEEPER_PORT"; then
      echo "pkeeper: :$PKEEPER_PORT answers but there's no own 'port-keeper' session — another user's keeper; restart it as that user" >&2
      return 1
    fi
    [ -x "$script" ] || { echo "pkeeper: launcher not found: $script (pass --pkeeper-dir)" >&2; return 1; }
    echo "pkeeper: not running — starting 'port-keeper' (:$PKEEPER_PORT)"
    "$script" -p "$PKEEPER_PORT" -d "$PKEEPER_DIR" || return 1
    restart_wait_up pkeeper "$PKEEPER_PORT" /healthz
    return $?
  fi
  if ! screen_stack_port_owned "$PKEEPER_PORT"; then
    echo "pkeeper: session 'port-keeper' exists but nothing of ours listens on :$PKEEPER_PORT — not running; start it with $script" >&2
    return 1
  fi
  [ -x "$script" ] || { echo "pkeeper: launcher not found: $script (pass --pkeeper-dir)" >&2; return 1; }
  echo "pkeeper: restarting 'port-keeper' ($kind, :$PKEEPER_PORT)"
  "$script" -k -p "$PKEEPER_PORT" -d "$PKEEPER_DIR" || return 1
  "$script" -p "$PKEEPER_PORT" -d "$PKEEPER_DIR" --supervisor "$kind" || return 1
  restart_wait_up pkeeper "$PKEEPER_PORT" /healthz
}

start_gitserver()  { echo "gitserver: bringing shared 'blue-gitserver' up"; "$BSEC" gitserver up; }
stop_gitserver()   { echo "gitserver: stopping shared 'blue-gitserver' (repos store kept)"; "$BSEC" gitserver down || true; }
# The env's SMS client is env-scope like telegram — container ops go
# through svc_docker_container, the bare-metal path is a window.
# `bsec smsclient --env` owns the compose project; `bsec android` the
# shared adb-reverse supervisor (down never stops it — other envs
# may consume it).

# Reinstall the port-keeper package + ~/.local/bin shim from this
# env's checkout — beta stacks run their own pkeeper code instead of
# whichever env's shim was last installed.
pkeeper_reinstall() {
  local pkbin="$HOME/.local/bin/pkeeper"
  if [ -e "$pkbin" ] && [ ! -L "$pkbin" ]; then
    echo "refusing to replace a non-symlink: $pkbin" >&2
    exit 1
  fi
  uv tool install --reinstall-package port-keeper "$PKEEPER_DIR"
  mkdir -p "$HOME/.local/bin"
  ln -sfn "$PKEEPER_DIR/scripts/pkeeper" "$pkbin"
  echo "pkeeper: package + shim reinstalled from $PKEEPER_DIR"
}

# ----------------------------------------------------------------------
# Setup steps
# ----------------------------------------------------------------------
parse_args() {
  local tok key
  while [ $# -gt 0 ]; do
    case "$1" in
      -e|--env|--environment)
                            ENV="${2:?'--env' needs a name}"; shift ;;
      -p|--ports)           parse_ports "${2:?'--ports' needs svc=port pairs}"; shift ;;
      --sidecar-dir)        SIDECAR_DIR="${2:?'--sidecar-dir' needs a directory}"; shift ;;
      --pkeeper-dir)        PKEEPER_DIR="${2:?'--pkeeper-dir' needs a directory}"; shift ;;
      --sidecar)            SIDECAR_MODE="${2:?'--sidecar' needs shared|private}"; shift ;;
      --home)               HOME_DIR="${2:?'--home' needs a directory}"; HOME_EXPLICIT=1; shift ;;
      --single-user)        SINGLE_USER=1 ;;
      --multi-user)         SINGLE_USER=0 ;;
      --stt-reuse-only)     STT_REUSE_ONLY=1 ;;
      --no-seed-grants)     SEED_GRANTS=0 ;;
      --ts-port)            TS_PORT="${2:?'--ts-port' needs a port}"; shift ;;
      --reload)             RELOAD=1 ;;
      --echo)               ECHO=1 ;;
      --preview)            CLIENT_PREVIEW=1 ;;
      --kill-window)        KILL_WINDOW=1 ;;
      --pkeeper-reinstall)  PK_REINSTALL=1 ;;
      --docker)             ;;  # deprecated — docker runtimes are auto-detected from agent_config.yaml
      -x|--attach)          ATTACH=1 ;;
      -br|--browser)        OPEN_BROWSER=1 ;;
      --supervisor)         SUPERVISOR="${2:?'--supervisor' needs auto|screen|daemon}"; shift ;;
      -v|--version)         print_version; exit 0 ;;
      -ls|--list-services)  list_services; exit 0 ;;
      -h|--help)            usage; exit 0 ;;
      -s|--start)           ops_list_add START "${2:?'-s|--start' needs a service list (e.g. -s web,hud or -s env)}"; shift ;;
      -b|--build)           ops_list_add BUILD "${2:?'-b|--build' needs a service list (e.g. -b web,hud or -b dk)}"; shift ;;
      -r|--restart)         ops_list_add RESTART "${2:?'-r|--restart' needs a service list (e.g. -r dr,web or -r env)}"; shift ;;
      -k|--kill|--stop)     ops_list_add KILL "${2:?'-k|--kill' needs a service list — e.g. -k web, -k env (whole stack), -k all}"; shift ;;
      -S|--status)
        if [ $# -ge 2 ] && [ "${2#-}" = "$2" ]; then
          ops_list_add STATUS "$2"; shift
        else
          STATUS_IMPLICIT_ALL=1
        fi ;;
      *)
        echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
    esac
    shift
  done
}

# Accumulate a comma-separated service list into OPS_<ACTION>_KEYS /
# _GROUPS — groups stay tokens until --sidecar is final.
ops_list_add() {
  local tok key
  for tok in $(printf '%s' "$2" | tr ',' ' '); do
    case "$tok" in env|shared|all)
      # Status keeps one flat token list — no explicit/group gating.
      [ "$1" = STATUS ] && ops_add OPS_STATUS "$tok" \
                        || ops_add "OPS_$1_GROUPS" "$tok" ;;
      *) key="$(svc_lookup "$tok")"
         [ -n "$key" ] || { echo "$2: unknown service '$tok' (known: $(svc_known_list), env, shared, all)" >&2; exit 1; }
         [ "$1" = STATUS ] && ops_add OPS_STATUS "$key" \
                           || ops_add "OPS_$1_KEYS" "$key" ;;
    esac
  done
}

# -p web=5177,vo=8765 — per-service port assignment (keys/aliases/roles).
parse_ports() {
  local pair tok key port
  for pair in $(printf '%s' "$1" | tr ',' ' '); do
    tok="${pair%%=*}"; port="${pair#*=}"
    key="$(svc_lookup "$tok")"
    [ -n "$key" ] || { echo "-p: unknown service '$tok' (known: $(svc_known_list))" >&2; exit 1; }
    [ "$(svc_field "$key" 6)" != - ] || { echo "-p: '$tok' has no port" >&2; exit 1; }
    # Inline check — screen_stack.sh isn't sourced until after parse.
    { [[ "$port" =~ ^[0-9]+$ ]] && [ "$port" -ge 1 ] && [ "$port" -le 65535 ]; } \
      || { echo "-p: invalid port '$port' in '$pair' (expected 1-65535)" >&2; exit 1; }
    printf -v "$(svc_field "$key" 6)" '%s' "$port"
  done
}

validate_options() {
  local p
  # Attach is exclusive — it execs screen and never runs ops.
  if [ "$ATTACH" = 1 ] && { ops_any || [ -n "$OPS_STATUS" ] || [ "$STATUS_IMPLICIT_ALL" = 1 ]; }; then
    echo "--attach|-x can't be combined with service ops (-s/-b/-r/-k/-S)" >&2
    exit 1
  fi
  for p in "$VOICE_PORT" "$AGENT_PORT" "$SIDECAR_PORT" "$SECAGENT_PORT" \
           "$CLIENT_PORT" "$HUD_PORT" "$STT_PORT" "$SMS_PORT" \
           ${TS_PORT:+"$TS_PORT"}; do
    screen_stack_is_port "$p" || { echo "Invalid port '$p' (expected 1-65535)" >&2; exit 1; }
  done
  # Voice is an optional satellite — the director's /transcribe
  # intake calls the shared STT service itself, so RUN_STT stands
  # on its own (Linux still defaults it off above).

  # The secretary home holds the runtime state and becomes the
  # servers' cwd; configs live in ~/.config/blue-secretary/ (env
  # selects the <env>.-prefixed files). Default: <repo>/secretary-home
  # while the home still lives inside the repo.
  [ -z "$HOME_DIR" ] && HOME_DIR="$ROOT/secretary-home"
  HOME_DIR="$(cd "$HOME_DIR" 2>/dev/null && pwd)" \
    || { echo "--home not found: $HOME_DIR" >&2; exit 1; }
  PORTS_DIR="$HOME/.cache/blue-secretary/screen-sessions"

  if [ -n "$ENV" ]; then
    case "$ENV" in e2e) ENV=dev_e2e ;; esac
    [[ "$ENV" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "Invalid --env '$ENV' (allowed: A-Z a-z 0-9 _ -)" >&2; exit 1; }
    SESSION="bluebutton-$ENV"
  fi
  if [ -n "$SUPERVISOR" ]; then
    case "$SUPERVISOR" in auto|screen|daemon) ;; *)
      echo "Invalid --supervisor '$SUPERVISOR' (expected auto|screen|daemon)" >&2; exit 1 ;;
    esac
    # Exported: the port-keeper launcher honours the same choice.
    export SCREEN_STACK_BACKEND="$SUPERVISOR"
    unset SCREEN_STACK_BACKEND_RESOLVED
  fi
  case "$SIDECAR_MODE" in shared|private) ;; *)
    echo "Invalid --sidecar '$SIDECAR_MODE' (expected shared|private)" >&2; exit 1 ;;
  esac
}

# Validate repos/dirs only when the work ahead needs them.
validate_dirs() {
  local needs_sidecar=0 needs_pkeeper=0 wants="$1" svc
  for svc in $wants; do
    case "$svc" in
      sidecar|secagent) needs_sidecar=1 ;;
      env|shared|all)   needs_sidecar=1 needs_pkeeper=1 ;;
      tail)             ;;  # pure tailscaled control — no repos needed
      *)                needs_pkeeper=1 ;;
    esac
  done
  if [ "$needs_sidecar" = 1 ] && [ ! -d "$SIDECAR_DIR" ]; then
    echo "sidecar repo not found: $SIDECAR_DIR" >&2; exit 1
  fi
  # Only needed when we may have to start the keeper ourselves.
  if [ "$needs_pkeeper" = 1 ] && [ ! -d "$PKEEPER_DIR" ] && ! shared_service_healthy \
      "http://127.0.0.1:$PKEEPER_PORT/healthz"; then
    echo "port-keeper repo not found: $PKEEPER_DIR" >&2; exit 1
  fi
}

# Copy home-skel/scripts into the home when they differ — the install
# syncs them once, but the launch is where staleness actually hurts
# (e.g. a tool copy predating the Bearer-token auth). cmp-gated so an
# unchanged file is never rewritten.
sync_home_tools() {
  local src="$ROOT/home-skel/scripts" dst="$HOME_DIR/scripts" f name
  [ -d "$src" ] || return 0
  mkdir -p "$dst"
  for f in "$src"/*; do
    [ -f "$f" ] || continue
    name="$(basename "$f")"
    if ! cmp -s "$f" "$dst/$name"; then
      cp "$f" "$dst/$name"
      echo "home: synced scripts/$name"
    fi
  done
}

# Per-developer secrets — owner-private XDG path wins; the in-home
# .local.env is a deprecated fallback (the agent home is shared).
load_local_env() {
  local xdg="$HOME/.config/blue-secretary/local.env"
  if [ -f "$xdg" ]; then
    set -a
    . "$xdg"
    set +a
  elif [ -f "$HOME_DIR/.local.env" ]; then
    echo "note: $HOME_DIR/.local.env is deprecated — move it to $xdg" >&2
    set -a
    . "$HOME_DIR/.local.env"
    set +a
  fi
}

# Per-service PortKeeper identities — minted through the launcher's
# mint key ($PKEEPER_MASTER_KEY or `master_key:` in the launcher's own
# port_keeper.yaml — either the keeper's master key or a scoped
# minter identity covering these roles, e.g. blue-secretary/dev/*)
# and injected into each service window as
# PKEEPER_IDENTITY (group/env/role) + PKEEPER_IDENTITY_KEY. The mint
# key itself never enters a service process. Empty vars → the service
# refuses to boot / the sidecars answer 401 (authentication is
# mandatory; only an explicit BLUEDIRECTOR_NO_AUTH=1 opens the gates).
IDENT_VOICE="" IDENT_AGENT="" IDENT_SIDECAR="" IDENT_SECAGENT="" IDENT_STT=""
IDENT_TELEGRAM="" IDENT_SMSCLIENT=""
SIDECAR_IDENT_ENV=""

mint_identities() {
  # Explicit open mode covers every server the launcher starts: the
  # blue-agent gates fail closed without a token, so the director's
  # opt-out extends to the sidecar windows (inherited env).
  case "${BLUEDIRECTOR_NO_AUTH:-}" in
    1|true|yes) export BLUE_AGENT_NO_AUTH=1 ;;
  esac
  command -v pkeeper >/dev/null 2>&1 || return 0
  local g=blue-secretary env="${ENV:-dev}"
  SIDECAR_IDENT_ENV="$env"
  [ "$SIDECAR_MODE" = shared ] && SIDECAR_IDENT_ENV=dev
  IDENT_VOICE=$(pkeeper identity "$g" "$env" voice-server 2>/dev/null) || true
  IDENT_AGENT=$(pkeeper identity "$g" "$env" blue-director 2>/dev/null) || true
  IDENT_SIDECAR=$(pkeeper identity "$g" "$SIDECAR_IDENT_ENV" blue-agent 2>/dev/null) || true
  IDENT_SECAGENT=$(pkeeper identity "$g" "$env" blue-agent-secretary 2>/dev/null) || true
  IDENT_STT=$(pkeeper identity "$g" shared stt-server 2>/dev/null) || true
  # The env's Telegram client — its identity reads the bot token and
  # the peer tokens it presents (director, shared STT) at launch.
  IDENT_TELEGRAM=$(pkeeper identity "$g" "$env" blue-telegram-client 2>/dev/null) || true
  # The env's SMS client — its identity reads the director's access
  # token it presents on the bus at launch.
  IDENT_SMSCLIENT=$(pkeeper identity "$g" "$env" blue-sms-client 2>/dev/null) || true
  if [ -z "$IDENT_AGENT" ]; then
    echo "note: PortKeeper identity mint failed — services will refuse to boot" >&2
  fi
  # The mint key is the launcher's alone: an exported
  # PKEEPER_MASTER_KEY (bdev passes the ephemeral env's minter this
  # way) must not leak into the service windows or the agent sessions
  # they spawn — each service presents its own identity key.
  unset PKEEPER_MASTER_KEY
}

# pk_id_env ROLE ENV KEY → "PKEEPER_IDENTITY=… PKEEPER_IDENTITY_KEY=…"
# prefix for a service window, or "" without a minted key.
pk_id_env() {
  [ -z "$3" ] && return 0
  printf "PKEEPER_IDENTITY='blue-secretary/%s/%s' PKEEPER_IDENTITY_KEY='%s' PKEEPER_SERVER_URL='http://127.0.0.1:%s' " \
    "$2" "$1" "$3" "$PKEEPER_PORT"
}

# Cross-role reads the stack relies on (access tokens only — each
# role's own named secrets are self-readable). Idempotent; skipped
# silently when this user can't write the registry — multi-user
# (host-multi) installs seed grants once as the keeper owner.
seed_grants() {
  [ "$SEED_GRANTS" = 1 ] || return 0
  # Client installs can't write the keeper's registry — grants are
  # seeded once by the registry owner (--no-seed-grants covers the
  # keeper-provisioned envs).
  pk_client_mode && return 0
  [ -d "$PKEEPER_DIR" ] || return 0
  local g=blue-secretary env="${ENV:-dev}"
  local pairs=(
    "$g/$env/voice-server $g/$env/blue-director"
    "$g/$env/voice-server $g/shared/stt-server"
    # The director owns the uploaded-take intake — it calls the
    # shared STT service itself (detect-speech + transcribe).
    "$g/$env/blue-director $g/shared/stt-server"
    "$g/$env/blue-director $g/$SIDECAR_IDENT_ENV/blue-agent"
    "$g/$env/blue-director $g/$env/blue-agent-secretary"
    # The env's Telegram client presents these peer tokens — the
    # director on the bus, the shared STT on /transcribe.
    "$g/$env/blue-telegram-client $g/$env/blue-director"
    "$g/$env/blue-telegram-client $g/shared/stt-server"
    # The env's SMS client presents the director's access token on
    # the bus leg at launch.
    "$g/$env/blue-sms-client $g/$env/blue-director"
    # Canonical shared secrets (API keys, CLI tokens) on the `shared`
    # mirror of each role — services fall back to them when their own
    # role has no such secret (see docs/operations/ephemeral-dev-envs.md).
    "$g/$env/voice-server $g/shared/voice-server:*"
    "$g/$env/blue-director $g/shared/blue-director:*"
    "$g/$SIDECAR_IDENT_ENV/blue-agent $g/shared/blue-agent:*"
    "$g/$env/blue-agent-secretary $g/shared/blue-agent:*"
  )
  local pair
  for pair in "${pairs[@]}"; do
    uv run --project "$PKEEPER_DIR" -q port-keeper grant $pair \
      >/dev/null 2>&1 || true
  done
  # The env's secrets UI brokers writes through the director — on
  # the env's own roles only, never the shared mirror.
  uv run --project "$PKEEPER_DIR" -q port-keeper grant \
    "$g/$env/blue-director" "$g/$env/*:*" \
    -a create -a update -a delete >/dev/null 2>&1 || true
}

# Commands the upcoming work needs: curl lsof always (ops probe
# ports/processes), uv for the python services, npm/pnpm for the web
# windows, docker for container ops, screen when the resolved backend
# wants it.
require_commands() {
  local cmd needed="curl lsof" svc
  for svc in $1; do
    case "$svc" in
      # ffmpeg: uploaded-take decode lives on the director now; the
      # voice satellite still decodes HUD/local blobs through the
      # same Transcriber path.
      voice|agent) needed="$needed uv ffmpeg" ;;
      sidecar|secagent|stt|pkeeper|telegram|smsclient) needed="$needed uv" ;;
      client) needed="$needed npm" ;;
      hud)    needed="$needed pnpm" ;;
      docker) needed="$needed docker" ;;
      env|shared|all) needed="$needed uv npm docker" ;;
    esac
  done
  needed="$(printf '%s\n' $needed | sort -u | tr '\n' ' ')"
  for cmd in $needed; do
    command -v "$cmd" >/dev/null 2>&1 || { echo "Missing required command: $cmd" >&2; exit 1; }
  done
  # Supervisor: screen when forced or when the auto probe finds it
  # working, else the detached daemon backend.
  screen_stack_resolve_backend || exit 1
  if [ "$SCREEN_STACK_BACKEND_RESOLVED" = screen ] \
      && ! command -v screen >/dev/null 2>&1; then
    echo "Missing required command: screen (or run with --supervisor daemon)" >&2
    exit 1
  fi
  echo "supervisor: $SCREEN_STACK_BACKEND_RESOLVED"
}

# npm install for the client, then LIST pending install-script
# approvals — npm 11+ silently skips lifecycle scripts not covered by
# allowScripts (esbuild's postinstall, ...); approving stays a
# deliberate user choice, never automatic.
client_install_deps() {
  (cd "$ROOT/blueclient" && npm install) || return 1
  local pending
  pending="$(cd "$ROOT/blueclient" && npm install-scripts ls 2>/dev/null || true)"
  if printf '%s\n' "$pending" | grep -q "not yet covered"; then
    echo "warning: dependency install scripts skipped pending approval (in $ROOT/blueclient):" >&2
    printf '%s\n' "$pending" | sed 's/^/  /' >&2
  fi
}

hud_install_deps() { (cd "$ROOT/blue-hud" && pnpm install); }

# First launch only: uv run self-syncs the python envs; the web
# windows need node_modules once. -b covers the forced installs.
ensure_installed() {
  local wants="$1"
  case " $wants " in
    *" client "*|*" env "*|*" all "*)
      [ -d "$ROOT/blueclient/node_modules" ] || {
        echo "blueclient deps — npm install"; client_install_deps; } ;;
  esac
  case " $wants " in
    *" hud "*)
      [ -d "$ROOT/blue-hud/node_modules" ] || {
        echo "blue-hud deps — pnpm install"; hud_install_deps; } ;;
  esac
}

# ----------------------------------------------------------------------
# Window commands — one builder per service; boot and the start op
# build identical commands. Every env window command first records
# its own PGID (<session>-<title>.pgid next to the .hist) so a later
# op can find the window — the shell survives a stopped server and a
# start can relaunch in place.
# ----------------------------------------------------------------------
WINMARK='ps -o pgid= -p $$ 2>/dev/null | tr -d " " > '

# Shared prelude the builders interpolate — computed once per
# invocation by window_env.
WIN_PK_ENV="" WIN_REPO_ENV="" WIN_SIDECAR_REPO_ENV="" WIN_STT_ENV="" \
WIN_DOCKER_SC_ENV="" WIN_RELOAD_FLAG="" WIN_BACKEND_FLAG=""

window_env() {
  local reload_flag="" backend="" stt_env=""
  [ "$RELOAD" = 1 ] && reload_flag=" --reload"
  [ "$ECHO" = 1 ] && backend=" --echo"
  WIN_RELOAD_FLAG="$reload_flag" WIN_BACKEND_FLAG="$backend"
  # PKEEPER_* lets tools spawned inside a window resolve ports via Port
  # Keeper without config plumbing (secretary-tools defaults
  # group/role; only env varies per stack). Deliberately absent from
  # the shared sidecar — it is env-agnostic and canonical-dev.
  WIN_PK_ENV="PKEEPER_GROUP=blue-secretary PKEEPER_ENV='${ENV:-dev}'"
  # BLUE_REPO_*: the checkout each window's code comes from — $ROOT
  # for the bluedirector services and vite, $SIDECAR_DIR for the
  # blue-agent sidecars (a separate repo).
  WIN_REPO_ENV="$(repo_version_env "$ROOT")"
  WIN_SIDECAR_REPO_ENV="$(repo_version_env "$SIDECAR_DIR")"
  # With the shared service running the voice window points at it via
  # BLUEBUTTON_STT_URL; without it the var stays unset — a config.yaml
  # stt.service_url can still point somewhere, else only the groq
  # fallback transcribes (there is no in-process whisper any more).
  [ "$RUN_STT" = 1 ] && stt_env="BLUEBUTTON_STT_URL='http://127.0.0.1:$STT_PORT'"
  WIN_STT_ENV="$stt_env"
  # Docker agent_users' sidecar URLs (JSON user→url), resolved by
  # bdirector via `bsec docker urls` — the secretary routes each
  # docker user's sidecar by this map instead of a config sidecar_url.
  WIN_DOCKER_SC_ENV=""
  [ -n "${BLUEDIRECTOR_DOCKER_SIDECARS:-}" ] && \
    WIN_DOCKER_SC_ENV="BLUEDIRECTOR_DOCKER_SIDECARS='$BLUEDIRECTOR_DOCKER_SIDECARS'"
}

build_cmd_voice() {
  echo "$WINMARK'$(win_marker "$SESSION" "$PORTS_DIR" "$(svc_title voice)")'; umask 002 && cd '$HOME_DIR' && $WIN_PK_ENV $(pk_id_env voice-server "${ENV:-dev}" "$IDENT_VOICE")$WIN_REPO_ENV BLUEDIRECTOR_ENV='$ENV' BLUEBUTTON_AGENT_URL='http://127.0.0.1:$AGENT_PORT' $WIN_STT_ENV VOICE_SERVER_ALLOW_ORIGIN='${VOICE_SERVER_ALLOW_ORIGIN:-}' BLUE_PARENT_PID=\$\$ PYTHONPATH='$ROOT' uv run --project '$ROOT' python -m bluedirector voice serve --port $VOICE_PORT$WIN_RELOAD_FLAG"
}

build_cmd_agent() {
  echo "$WINMARK'$(win_marker "$SESSION" "$PORTS_DIR" "$(svc_title agent)")'; umask 002 && cd '$HOME_DIR' && $WIN_PK_ENV $(pk_id_env blue-director "${ENV:-dev}" "$IDENT_AGENT")$WIN_REPO_ENV BLUEDIRECTOR_ENV='$ENV' BLUEBUTTON_RUNNER_URL='http://127.0.0.1:$SIDECAR_PORT' BLUEBUTTON_SECAGENT_URL='http://127.0.0.1:$SECAGENT_PORT' $WIN_STT_ENV $WIN_DOCKER_SC_ENV BLUE_DIRECTOR_ALLOW_ORIGIN='${BLUE_DIRECTOR_ALLOW_ORIGIN:-}' BLUE_PARENT_PID=\$\$ PYTHONPATH='$ROOT' uv run --project '$ROOT' python -m bluedirector serve --port $AGENT_PORT$WIN_BACKEND_FLAG$WIN_RELOAD_FLAG"
}

build_cmd_sidecar() {
  echo "$WINMARK'$(win_marker "$SESSION" "$PORTS_DIR" "$(svc_title sidecar)")'; cd '$SIDECAR_DIR' && $WIN_PK_ENV $(pk_id_env blue-agent "${SIDECAR_IDENT_ENV:-${ENV:-dev}}" "$IDENT_SIDECAR")$WIN_SIDECAR_REPO_ENV BLUE_PARENT_PID=\$\$ uv run --extra server python -m blue_agent.cli serve --port $SIDECAR_PORT"
}

# Secretary sidecar — agent_users mode, one secretary-<env> user per
# env; sessions spawn via `sudo -n -u` into the home clone. The
# runner JSON is generated from the env's agent_config.yaml
# (agent.secretary.user) at boot; the state index stays per-home.
build_cmd_secagent() {
  echo "$WINMARK'$(win_marker "$SESSION" "$PORTS_DIR" "$(svc_title secagent)")'; cd '$SIDECAR_DIR' && $WIN_PK_ENV $(pk_id_env blue-agent-secretary "${ENV:-dev}" "$IDENT_SECAGENT")$WIN_SIDECAR_REPO_ENV BLUE_AGENT_STATE_DIR='$HOME_DIR/.blue_agent/state' BLUE_PARENT_PID=\$\$ uv run --extra server python -m blue_agent.cli serve --port $SECAGENT_PORT --config '$HOME_DIR/temp/secagent-config.json'"
}

web_client_env() {
  echo "$WIN_PK_ENV $WIN_REPO_ENV BLUEBUTTON_ENV='$ENV' BLUEBUTTON_VOICE_PORT=$VOICE_PORT BLUEBUTTON_AGENT_PORT=$AGENT_PORT BLUE_WEB_CLIENT_ALLOW_HOST='${BLUE_WEB_CLIENT_ALLOW_HOST:-}'"
}

build_cmd_client() {
  echo "$WINMARK'$(win_marker "$SESSION" "$PORTS_DIR" "$(svc_title client)")'; cd '$ROOT/blueclient' && $(web_client_env) npm run dev -- --port $CLIENT_PORT --strictPort"
}

# Preview mode — the built bundle instead of `npm run dev`.
# BLUEBUTTON_* is inlined into the bundle at build time (envPrefix in
# vite.config.ts) and the preview server reads the proxy targets /
# allowed hosts from process.env when it loads the config.
build_cmd_client_preview() {
  local e; e="$(web_client_env)"
  echo "$WINMARK'$(win_marker "$SESSION" "$PORTS_DIR" "$(svc_title client)")'; cd '$ROOT/blueclient' && $e npm run build && $e npm run preview -- --port $CLIENT_PORT --strictPort"
}

build_cmd_hud() {
  # pnpm forwards args after the script name verbatim — a `--` separator
  # (npm convention) reaches vite literally and kills option parsing,
  # so the port flag is ignored and vite.config's 5178 wins.
  echo "$WINMARK'$(win_marker "$SESSION" "$PORTS_DIR" "$(svc_title hud)")'; cd '$ROOT/blue-hud' && $WIN_PK_ENV $WIN_REPO_ENV BLUEBUTTON_ENV='$ENV' BLUEBUTTON_VOICE_PORT=$VOICE_PORT BLUEBUTTON_AGENT_PORT=$AGENT_PORT BLUE_WEB_CLIENT_ALLOW_HOST='${BLUE_WEB_CLIENT_ALLOW_HOST:-}' pnpm dev --port $HUD_PORT --strictPort"
}

build_cmd_docker_tail() {
  echo "docker logs -f --tail 200 '$1'"
}

build_cmd_shared_sidecar() {
  echo "cd '$SIDECAR_DIR' && $(pk_id_env blue-agent dev "$IDENT_SIDECAR")$WIN_SIDECAR_REPO_ENV BLUE_PARENT_PID=\$\$ uv run --extra server python -m blue_agent.cli serve --port $SIDECAR_PORT"
}

build_cmd_shared_stt() {
  echo "cd '$HOME_DIR' && $(pk_id_env stt-server shared "$IDENT_STT")$WIN_REPO_ENV BLUE_PARENT_PID=\$\$ PYTHONPATH='$ROOT' uv run --project '$ROOT' python -m bluedirector voice stt --port $STT_PORT"
}

# ----------------------------------------------------------------------
# The env's Telegram client — its wiring resolves from Port Keeper at
# launch (never config): the bot token lives on the env's
# blue-telegram-client role; the director + shared-STT peer tokens are
# read under that same identity (the grants seed_grants adds), with a
# self-read fallback via the targets' own identities.
TG_RESOLVED="" TG_TOKEN="" TG_DIR_TOKEN="" TG_STT_TOKEN="" TG_CONFIG=""

resolve_telegram_env() {
  [ -n "$TG_RESOLVED" ] && return 0
  TG_RESOLVED=1
  local g=blue-secretary env="${ENV:-dev}"
  TG_CONFIG="$HOME/.config/blue-secretary/${env}.telegram-client.yaml"
  command -v pkeeper >/dev/null 2>&1 || return 0
  local id="$IDENT_TELEGRAM"
  [ -z "$id" ] && \
    id="$(pkeeper identity "$g" "$env" blue-telegram-client 2>/dev/null)"
  if [ -n "$id" ]; then
    TG_TOKEN="$(PKEEPER_IDENTITY_KEY="$id" pkeeper credential "$g" "$env" blue-telegram-client TELEGRAM_BOT_TOKEN 2>/dev/null)"
    TG_DIR_TOKEN="$(PKEEPER_IDENTITY_KEY="$id" pkeeper credential "$g" "$env" blue-director 2>/dev/null)"
    TG_STT_TOKEN="$(PKEEPER_IDENTITY_KEY="$id" pkeeper credential "$g" shared stt-server 2>/dev/null)"
  fi
  # Self-read fallbacks — they work even without the seeded grants.
  [ -z "$TG_DIR_TOKEN" ] && [ -n "$IDENT_AGENT" ] && \
    TG_DIR_TOKEN="$(PKEEPER_IDENTITY_KEY="$IDENT_AGENT" pkeeper credential "$g" "$env" blue-director 2>/dev/null)"
  [ -z "$TG_STT_TOKEN" ] && [ -n "$IDENT_STT" ] && \
    TG_STT_TOKEN="$(PKEEPER_IDENTITY_KEY="$IDENT_STT" pkeeper credential "$g" shared stt-server 2>/dev/null)"
  # Keeper-less escape hatch — the host env wins otherwise.
  TG_TOKEN="${TG_TOKEN:-${TELEGRAM_BOT_TOKEN:-}}"
}

# Does this env have a bot token to run a client with? Resolves once
# per invocation (cached) — the participation gate for group ops and
# the boot decision.
telegram_configured() {
  resolve_telegram_env
  [ -n "$TG_TOKEN" ]
}

seed_telegram_config() {
  mkdir -p "$(dirname "$TG_CONFIG")"
  if [ ! -f "$TG_CONFIG" ] && [ -f "$ROOT/blue-telegram/client/config.example.yaml" ]; then
    cp "$ROOT/blue-telegram/client/config.example.yaml" "$TG_CONFIG"
    echo "telegram: seeded $TG_CONFIG"
  fi
}

build_cmd_telegram() {
  resolve_telegram_env
  if [ -z "$TG_TOKEN" ]; then
    echo "telegram: no TELEGRAM_BOT_TOKEN for env '${ENV:-dev}' — store it: port-keeper secret set blue-secretary/${ENV:-dev}/blue-telegram-client TELEGRAM_BOT_TOKEN; window skipped" >&2
    return 0
  fi
  seed_telegram_config
  local stt_env=""
  [ "$RUN_STT" = 1 ] && \
    stt_env="BLUE_TELEGRAM_STT_URL='http://127.0.0.1:$STT_PORT' PKEEPER_TOKEN_STT_SERVER='$TG_STT_TOKEN'"
  echo "$WINMARK'$(win_marker "$SESSION" "$PORTS_DIR" "$(svc_title telegram)")'; cd '$ROOT/blue-telegram/client' && $WIN_PK_ENV TELEGRAM_BOT_TOKEN='$TG_TOKEN' BLUE_TELEGRAM_DIRECTOR_URL='http://127.0.0.1:$AGENT_PORT' PKEEPER_TOKEN_BLUE_DIRECTOR='$TG_DIR_TOKEN' $stt_env PYTHONPATH='$ROOT' uv run --project '$ROOT' python client.py --config '$TG_CONFIG'"
}

# ----------------------------------------------------------------------
# The env's SMS client — same dual-mode shape as the Telegram client
# (host window on bare-metal envs, the blue-sms-<env> container when
# the env dockerizes), but it DOES listen: the phone app connects to
# the env's keeper port (`--port` records it in .hist so restarts can
# find the listener). Its wiring resolves from Port Keeper at launch
# (never config): the director's access token is read under the
# client's own identity (the grant seed_grants adds), with a self-read
# fallback via the director's identity. The URL + token ride env vars
# the client overlays on its config's director: block.
SMS_RESOLVED="" SMS_CONFIG="" SMS_DIR_TOKEN=""

resolve_sms_env() {
  [ -n "$SMS_RESOLVED" ] && return 0
  SMS_RESOLVED=1
  local g=blue-secretary env="${ENV:-dev}"
  SMS_CONFIG="$HOME/.config/blue-secretary/${env}.sms-client.yaml"
  command -v pkeeper >/dev/null 2>&1 || return 0
  local id="$IDENT_SMSCLIENT"
  [ -z "$id" ] && \
    id="$(pkeeper identity "$g" "$env" blue-sms-client 2>/dev/null)"
  [ -n "$id" ] && \
    SMS_DIR_TOKEN="$(PKEEPER_IDENTITY_KEY="$id" pkeeper credential "$g" "$env" blue-director 2>/dev/null)"
  # Self-read fallback — works even without the seeded grant.
  [ -z "$SMS_DIR_TOKEN" ] && [ -n "$IDENT_AGENT" ] && \
    SMS_DIR_TOKEN="$(PKEEPER_IDENTITY_KEY="$IDENT_AGENT" pkeeper credential "$g" "$env" blue-director 2>/dev/null)"
}

# Is this env opted into an SMS client? The config file's existence is
# the gate — `bsec smsclient up --env` or an explicit -s sms seeds it.
# The port is keeper-eager (bdirector registers it either way).
sms_configured() {
  resolve_sms_env
  [ -n "$SMS_CONFIG" ] && [ -f "$SMS_CONFIG" ]
}

seed_sms_config() {
  mkdir -p "$(dirname "$SMS_CONFIG")"
  # The retired shared config migrates onto the first env that opts in.
  if [ ! -f "$SMS_CONFIG" ]; then
    local legacy
    for legacy in "$HOME/.config/blue-secretary/sms-client.yaml" \
                  "$HOME/.config/blue-secretary/sms-gateway.yaml"; do
      if [ -f "$legacy" ]; then
        cp "$legacy" "$SMS_CONFIG"
        echo "smsclient: migrated $(basename "$legacy") -> $(basename "$SMS_CONFIG")"
        break
      fi
    done
  fi
  if [ ! -f "$SMS_CONFIG" ] && [ -f "$ROOT/blue-sms/client/config.example.yaml" ]; then
    cp "$ROOT/blue-sms/client/config.example.yaml" "$SMS_CONFIG"
    echo "smsclient: seeded $SMS_CONFIG"
  fi
}

build_cmd_smsclient() {
  resolve_sms_env
  seed_sms_config
  echo "$WINMARK'$(win_marker "$SESSION" "$PORTS_DIR" "$(svc_title smsclient)")'; cd '$ROOT/blue-sms/client' && $WIN_PK_ENV $WIN_REPO_ENV BLUE_SMS_DIRECTOR_URL='http://127.0.0.1:$AGENT_PORT' PKEEPER_TOKEN_BLUE_DIRECTOR='$SMS_DIR_TOKEN' PYTHONPATH='$ROOT' uv run --project '$ROOT' python client.py --config '$SMS_CONFIG' --port $SMS_PORT --bind 127.0.0.1"
}

# build_cmd KEY → the launch command ("" for table-driven specials).
build_cmd() {
  case "$1" in
    voice)    build_cmd_voice ;;
    agent)    build_cmd_agent ;;
    sidecar)  build_cmd_sidecar ;;
    secagent) build_cmd_secagent ;;
    client)   if [ "$CLIENT_PREVIEW" = 1 ]; then build_cmd_client_preview; else build_cmd_client; fi ;;
    hud)      build_cmd_hud ;;
    smsclient) build_cmd_smsclient ;;
    telegram) build_cmd_telegram ;;
    *)        echo "" ;;
  esac
}

# ----------------------------------------------------------------------
# Window mechanics — find a window's process group, launch inside a
# living window shell or a fresh window, kill just the service.
# ----------------------------------------------------------------------

# Live PGID recorded for a window ("" when the marker is gone or the
# group is dead). The marker is written by the window command itself,
# so it covers both backends: for a screen window it's the window
# shell's group, for a daemon window its own.
win_live_pgid() {
  local marker="$1" pg
  pg="$(cat "$marker" 2>/dev/null || true)"
  [ -n "$pg" ] || return 0
  pgrep -g "$pg" >/dev/null 2>&1 || return 0
  printf '%s' "$pg"
}

# PGID only when the marker's leader is still a window of SESSION —
# a stale marker could name a recycled pid group.
win_session_pgid() {
  local session="$1" marker="$2" pg dpid
  pg="$(win_live_pgid "$marker")"
  [ -n "$pg" ] || return 0
  if screen_stack_screen_session_exists "$session"; then
    case " $(screen_stack_session_windows "$session" | tr '\n' ' ')" in
      *" $pg "*) printf '%s' "$pg" ;;
    esac
  else
    # Daemon backend: the leader must be the recorded window process.
    [ "$pg" = "$(screen_stack_daemon_window_pid "$session" "$3")" ] && printf '%s' "$pg"
  fi
}

# Last `--port N` of a launch command.
restart_cmd_port() {
  printf '%s\n' "$1" | grep -oE -- '--port[ =][0-9]+' | tail -1 | grep -oE '[0-9]+$' || true
}

# Wait until PORT answers PATH again; report either way (never fatal —
# a slow uv sync / vite boot is still a successful relaunch).
restart_wait_up() {
  local svc="$1" port="$2" path="$3" i
  [ -n "$port" ] && [ "$path" != - ] || return 0
  for i in $(seq 1 $((RESTART_WAIT * 2))); do
    if curl -sf --max-time 2 -o /dev/null "http://127.0.0.1:$port$path" 2>/dev/null; then
      echo "$svc → up on :$port"
      return 0
    fi
    sleep 0.5
  done
  echo "$svc → relaunched, :$port not answering yet after ${RESTART_WAIT}s — check -S / the window" >&2
}

# TERM → grace → KILL one window's process group (PGID $1), bounded by
# its port ($2) — screen_stack_kill's escalation, scoped to a single
# service. Strays (setsid escapes, `--port N` survivors) are swept too.
# With $3=keep-leader the group leader (the window's interactive
# shell) is spared — it drops to a prompt a later start relaunches in.
restart_kill_group() {
  local pg="$1" port="$2" keep_leader="${3:-}" self_pgid pids pid i stubborn members
  self_pgid="$(ps -o pgid= -p $$ | tr -d ' ')"
  pids="$pg $(screen_stack_descendants "$pg" | tr '\n' ' ')"
  if [ -n "$keep_leader" ]; then
    members="$(pgrep -g "$pg" 2>/dev/null | grep -vx "$pg" || true)"
    for pid in $members; do kill -TERM "$pid" 2>/dev/null || true; done
  else
    pkill -TERM -g "$pg" 2>/dev/null || true
  fi
  for pid in $(screen_stack_port_listeners "$port"); do kill -TERM "$pid" 2>/dev/null || true; done
  for i in $(seq 1 $((SCREEN_STACK_KILL_GRACE * 10))); do
    if kill_group_dead "$pg" "$port" "$keep_leader"; then break; fi
    sleep 0.1
  done
  stubborn="$(screen_stack_live_pids $(pgrep -g "$pg" 2>/dev/null; screen_stack_port_listeners "$port") \
    | { [ -n "$keep_leader" ] && grep -vx "$pg" || cat; } \
    | sort -u | tr '\n' ' ')"
  if [ -n "${stubborn// /}" ]; then
    for pid in $stubborn; do kill -KILL "$pid" 2>/dev/null || true; done
    echo "SIGKILL'd stubborn process(es):$stubborn"
  fi
  screen_stack_sweep_strays "$pids" "$self_pgid" "$port"
}

# Group members besides an optional spared leader gone + no listener.
kill_group_dead() {
  local pg="$1" port="$2" keep_leader="$3" live
  live="$(screen_stack_live_pids $(pgrep -g "$pg" 2>/dev/null) || true)"
  [ -n "$keep_leader" ] && live="$(printf '%s\n' $live | grep -vx "$pg" || true)"
  [ -n "${live// /}" ] && return 1
  [ -z "$(screen_stack_port_listeners "$port")" ]
}

# Send Ctrl+C to a titled screen window — the same signal a human
# Ctrl+A gives it: the server dies, the wrapper drops to a shell.
win_ctrl_c() {
  local ref
  ref="$(screen_stack_session_ref "$1")"
  [ -n "$ref" ] || return 1
  screen -S "$ref" -p "$2" -X stuff "$3"
}

# Relaunch CMD inside the window's living shell (screen backend).
win_stuff_cmd() {
  local ref
  ref="$(screen_stack_session_ref "$1")"
  [ -n "$ref" ] || return 1
  screen -S "$ref" -p "$2" -X stuff "$3$(printf '\r')"
}

# ----------------------------------------------------------------------
# Service ops — start / stop / restart / build / status for one key.
# ----------------------------------------------------------------------

# up | wedged | shell | down for an env-window service. 'up' = own
# listener on the port; 'wedged' = the window's service process lives
# but the port is unbound; 'shell' = only the window shell is left
# (a stopped service); 'down' = no window at all.
svc_env_state() {
  local key="$1" port marker pg nonleader kind
  port="$(svc_port "$key")"
  marker="$(win_marker "$SESSION" "$PORTS_DIR" "$(svc_title "$key")")"
  pg="$(win_live_pgid "$marker")"
  kind="$(screen_stack_session_kind "$SESSION")"
  if [ -z "$port" ]; then
    # Portless service (telegram): the window's own process IS the
    # service — a live group means up, shell-only means stopped.
    if [ -n "$pg" ]; then
      if [ "$kind" = daemon ]; then
        echo up
      else
        nonleader="$(pgrep -g "$pg" 2>/dev/null | grep -vx "$pg" || true)"
        if [ -n "$nonleader" ]; then echo up; else echo shell; fi
      fi
    elif [ "$kind" = daemon ] \
        && [ -n "$(screen_stack_daemon_window_pid "$SESSION" "$(svc_title "$key")")" ]; then
      echo up
    else
      echo down
    fi
    return
  fi
  [ -n "$(screen_stack_port_listeners "$port")" ] && { echo up; return; }
  if [ -n "$pg" ]; then
    if [ "$kind" = daemon ]; then
      # The daemon window IS the service — alive but unbound = wedged.
      echo wedged
    else
      nonleader="$(pgrep -g "$pg" 2>/dev/null | grep -vx "$pg" || true)"
      if [ -n "$nonleader" ]; then echo wedged; else echo shell; fi
    fi
  elif [ "$kind" = daemon ] \
      && [ -n "$(screen_stack_daemon_window_pid "$SESSION" "$(svc_title "$key")")" ]; then
    echo wedged
  else
    echo down
  fi
}

# A port held by someone we can't see is never ours to touch.
svc_foreign_port() {
  local port="$1"
  [ -n "$port" ] && screen_stack_port_open "$port" \
      && [ -z "$(screen_stack_port_listeners "$port")" ]
}

# Container standing in for a dockerized env service ("" if host).
svc_docker_container() {
  case "$1" in
    secagent)  [ -n "$DOCKER_SECAGENT" ] && echo "blue-secagent-$DENV" ;;
    agent)     [ -n "$DOCKER_DIRECTOR" ] && echo "blue-director-$DENV" ;;
    telegram)  [ -n "$DOCKER_TELEGRAM" ] && echo "blue-telegram-$DENV" ;;
    smsclient) [ -n "$DOCKER_SMS" ] && echo "blue-sms-$DENV" ;;
  esac
}

svc_start() {
  local key="$1" scope port container state cmd hist marker pg kind
  scope="$(svc_scope "$key")"
  port="$(svc_port "$key")"

  case "$key" in
    pkeeper)    ensure_port_keeper; return $? ;;
    gitserver)  start_gitserver; return $? ;;
    android)    "$BSEC" android up; return $? ;;
    docker)     docker_svc_op start; return $? ;;
    tail)       svc_tail_op start; return $? ;;
    stt)        svc_start_shared_window "$key" "$STT_SESSION" stt "$STT_PORT" /health "$(build_cmd_shared_stt)" "$(stt_ports_file)"; return $? ;;
    sidecar)
      if [ "$scope" = shared ]; then
        svc_start_shared_window "$key" "$SHARED_SESSION" serve "$SIDECAR_PORT" /docs "$(build_cmd_shared_sidecar)" "$(shared_ports_file)"
        return $?
      fi ;;
  esac

  container="$(svc_docker_container "$key")"
  if [ -n "$container" ]; then
    if docker_container_running "$container"; then
      echo "$key: container '$container' already running — nothing to do"
    elif docker_container_exists "$container"; then
      echo "$key: starting container '$container'"
      docker start "$container" >/dev/null || return 1
      restart_wait_up "$key" "$port" "$(svc_health "$key")"
    else
      # The clients' own compose projects opt in per env — `bsec
      # smsclient up --env` seeds the config + creates the container,
      # where a generic docker_bringup would skip an unconfigured env.
      if [ "$key" = smsclient ]; then
        echo "$key: no '$container' container — bsec smsclient up --env $DENV"
        "$BSEC" smsclient up --env "$DENV" || return 1
      else
        echo "$key: no '$container' container — bsec docker up"
        docker_bringup || return 1
      fi
      restart_wait_up "$key" "$port" "$(svc_health "$key")"
    fi
    [ -n "$port" ] && ports_file_set "$key" "$port"
    return 0
  fi

  state="$(svc_env_state "$key")"
  case "$state" in
    up)     echo "$key: already running${port:+ on :$port}"; return 0 ;;
    wedged) echo "$key: process alive but :$port unbound — use -r $key to bounce it" >&2; return 1 ;;
  esac
  # The env's SMS client is opt-in: a group-derived start (-s env,
  # launch top-up) skips an env that never opted in — an explicit
  # -s sms IS the opt-in (it seeds <env>.sms-client.yaml, which then
  # keeps the env configured). An env_services member counts as
  # explicit intent too.
  if [ "$key" = smsclient ] && ! sms_configured \
      && ! op_list_has smsclient "$OPS_START_KEYS $OPS_RESTART_KEYS" \
      && ! env_services_has smsclient; then
    return 0
  fi
  if svc_foreign_port "$port"; then
    echo "$key: :$port is held by another user's process — not ours to start over" >&2
    return 1
  fi

  hist="$(win_hist "$SESSION" "$PORTS_DIR" "$(svc_title "$key")")"
  # Starts always build the command fresh from this invocation's
  # ports/env/flags — replaying a recorded .hist here would relaunch
  # stale parameters. The record stays authoritative only for -r,
  # where it matches what the running service is actually running.
  cmd="${2:-}"
  if [ -z "$cmd" ]; then
    cmd="$(build_cmd "$key")"
    if [ -z "$cmd" ]; then
      # A portless service without a launch command is just not
      # configured (telegram keeps itself off until the env's bot
      # token exists) — skip, don't fail.
      [ -z "$port" ] && return 0
      echo "$key: no launch command available" >&2
      return 1
    fi
  fi

  mkdir -p "$PORTS_DIR"
  marker="$(win_marker "$SESSION" "$PORTS_DIR" "$(svc_title "$key")")"
  pg="$(win_session_pgid "$SESSION" "$marker" "$(svc_title "$key")")"
  kind="$(screen_stack_session_kind "$SESSION")"
  if [ -n "$pg" ] && [ "$kind" = screen ]; then
    echo "$key: relaunching in its window${port:+ (:$port)}"
    # `stuff` crosses the same ~1KB screen -X limit as new_window —
    # record the fresh command and send the file; the shell runs it.
    printf '%s\n' "$cmd" > "$hist"
    win_stuff_cmd "$SESSION" "$(svc_title "$key")" "bash '$hist'" || return 1
  else
    # First window of a fresh screen session is the placeholder shell —
    # its map doubles as the session index. Daemon backend has no
    # shells, so no placeholder.
    if ! screen_stack_session_exists "$SESSION" \
        && [ "$SCREEN_STACK_BACKEND_RESOLVED" = screen ]; then
      create_shell_window
    fi
    echo "$key: launching window${port:+ (:$port)}"
    screen_stack_new_window "$SESSION" "$(svc_title "$key")" "$cmd" "$hist"
  fi
  [ -n "$port" ] && ports_file_set "$key" "$port"
  restart_wait_up "$key" "$port" "$(svc_health "$key")"
}

# Shared single-window service (stt, shared sidecar): reuse when it
# already answers, launch the session when the port is free, refuse a
# foreign listener.
svc_start_shared_window() {
  local key="$1" session="$2" title="$3" port="$4" health="$5" cmd="$6" ports_file="$7"
  if screen_stack_session_exists "$session"; then
    local recorded
    recorded="$(cat "$ports_file" 2>/dev/null || true)"
    if [ -n "$recorded" ] && [ "$recorded" != "$port" ]; then
      echo "$key: shared '$session' runs on :$recorded but :$port was requested — stop it first (-k $key) or match the port" >&2
      return 1
    fi
    echo "$key: shared '$session' already running — reusing"
    return 0
  fi
  if shared_service_healthy "http://127.0.0.1:$port$health"; then
    echo "$key: answering on :$port (not our session) — reusing"
    return 0
  fi
  if [ "$key" = stt ] && [ "$STT_REUSE_ONLY" = 1 ]; then
    echo "warning: shared stt not answering on :$port — not starting it (--stt-reuse-only); take transcription fails until it is up" >&2
    return 0
  fi
  if screen_stack_port_in_use "$port"; then
    echo "port $port is already listening but no '$session' session — pick another port or stop the other process" >&2
    return 1
  fi
  mkdir -p "$SHARED_PORTS_DIR"
  echo "$port" > "$ports_file"
  screen_stack_new_window "$session" "$title" "$cmd" \
    "$(win_hist "$session" "$SHARED_PORTS_DIR" "$title")"
  echo "$key → session '$session' (port=$port)"
}

# Stop one env service: Ctrl+C-equivalent inside its window — the
# server dies, the interactive shell stays (--kill-window takes the
# shell too). A dead service with a live shell is already stopped;
# the port record updates either way.
svc_stop() {
  local key="$1" scope port container state session title marker pg kind self_pgid pids
  scope="$(svc_scope "$key")"
  port="$(svc_port "$key")"

  # Shared services warn — they serve every env.
  if [ "$scope" = shared ]; then
    echo "warning: $key is shared across envs — stopping it affects every env using it${ENV:+ (-e $ENV ignored)}" >&2
  fi

  case "$key" in
    pkeeper)    stop_pkeeper_session; return $? ;;
    gitserver)  stop_gitserver; return $? ;;
    android)    "$BSEC" android down; return $? ;;
    docker)     docker_svc_op stop; return $? ;;
    tail)       svc_tail_op stop; return $? ;;
    stt)        stop_stt_session; return $? ;;
    sidecar)
      if [ "$scope" = shared ]; then stop_sidecar_session; return $?; fi ;;
  esac

  container="$(svc_docker_container "$key")"
  if [ -n "$container" ]; then
    if docker_container_running "$container"; then
      echo "$key: stopping container '$container'"
      docker stop "$container" >/dev/null || return 1
    else
      echo "$key: container '$container' not running"
    fi
    ports_file_del "$key"
    return 0
  fi

  state="$(svc_env_state "$key")"
  session="$SESSION" title="$(svc_title "$key")"
  marker="$(win_marker "$session" "$PORTS_DIR" "$title")"
  pg="$(win_session_pgid "$session" "$marker" "$title")"
  kind="$(screen_stack_session_kind "$session")"

  # Locate the window's group: marker first (covers a stopped service
  # with a live shell), then the port listener (pre-marker services).
  if [ -z "$pg" ] && [ -n "$port" ]; then
    local lpid
    lpid="$(screen_stack_port_listeners "$port" | head -1)"
    [ -n "$lpid" ] && pg="$(ps -o pgid= -p "$lpid" 2>/dev/null | tr -d ' ')"
  fi
  # A portless daemon window's pidfile holds its leader (pid == pgid
  # under setsid).
  if [ -z "$pg" ] && [ -z "$port" ] && [ "$kind" = daemon ]; then
    pg="$(screen_stack_daemon_window_pid "$session" "$title")"
  fi
  if [ -z "$pg" ]; then
    echo "$key: not running${state:+ (state: $state)}"
    ports_file_del "$key"
    return 0
  fi

  if [ "$kind" = daemon ]; then
    # No shell to keep — the window IS the service process.
    echo "$key: stopping daemon window${port:+ (:$port)}"
    restart_kill_group "$pg" "$port"
    rm -f "$(screen_stack_daemon_pidfile "$session" "$title")" "$marker"
  elif [ "$KILL_WINDOW" = 1 ]; then
    echo "$key: killing window + shell${port:+ (:$port)}"
    restart_kill_group "$pg" "$port"
    rm -f "$marker"
  else
    # Ctrl+C into the window first — mirrors the hand-driven path so
    # INT-handling servers shut down cleanly; the wrapper drops to a
    # shell when its foreground command exits.
    if [ "$state" != shell ]; then
      echo "$key: stopping in place${port:+ (:$port)} — window shell stays"
      win_ctrl_c "$session" "$title" "$(printf '\003')" || true
    fi
    # Escalate on whatever outlived the grace: everything in the group
    # except the leader (the shell).
    restart_kill_group "$pg" "$port" keep-leader
  fi
  ports_file_del "$key"
}

# Whole shared-session teardowns (single-window sessions owned by
# this launcher).
stop_sidecar_session() {
  screen_stack_kill "$SHARED_SESSION" $(cat "$(shared_ports_file)" 2>/dev/null || true)
  rm -f "$(shared_ports_file)" "$SHARED_PORTS_DIR/$SHARED_SESSION"-*.hist \
    "$SHARED_PORTS_DIR/$SHARED_SESSION"-*.pgid 2>/dev/null || true
}

stop_stt_session() {
  screen_stack_kill "$STT_SESSION" $(cat "$(stt_ports_file)" 2>/dev/null || true)
  rm -f "$(stt_ports_file)" "$SHARED_PORTS_DIR/$STT_SESSION"-*.hist \
    "$SHARED_PORTS_DIR/$STT_SESSION"-*.pgid 2>/dev/null || true
}

svc_restart() {
  local key="$1" scope port container state
  scope="$(svc_scope "$key")"
  port="$(svc_port "$key")"

  # Shared services warn — they serve every env.
  if [ "$scope" = shared ]; then
    echo "warning: $key is shared across envs — restarting it affects every env using it${ENV:+ (-e $ENV ignored)}" >&2
  fi

  case "$key" in
    pkeeper)    restart_port_keeper; return $? ;;
    gitserver)  stop_gitserver; start_gitserver; return $? ;;
    android)    "$BSEC" android down >/dev/null 2>&1 || true
                "$BSEC" android up; return $? ;;
    docker)     docker_svc_op restart; return $? ;;
    tail)       svc_tail_op restart; return $? ;;
  esac

  container="$(svc_docker_container "$key")"
  if [ -n "$container" ]; then
    if docker_container_exists "$container"; then
      echo "$key: restarting container '$container'"
      docker restart "$container" >/dev/null || return 1
      restart_wait_up "$key" "$port" "$(svc_health "$key")"
      return $?
    fi
    svc_start "$key"
    return $?
  fi

  state="$(svc_env_state "$key")"
  if [ "$state" = wedged ] || { [ -z "$port" ] && [ "$state" != down ]; }; then
    # Bounce the window's group first — a bare start refuses wedged,
    # and a portless service (telegram) has no listener for
    # restart_service to locate: killing non-leader members drops it
    # back to its shell and the start path relaunches it there.
    local marker pg title kind
    title="$(svc_title "$key")"
    marker="$(win_marker "$SESSION" "$PORTS_DIR" "$title")"
    pg="$(win_session_pgid "$SESSION" "$marker" "$title")"
    kind="$(screen_stack_session_kind "$SESSION")"
    [ -z "$pg" ] && [ "$kind" = daemon ] \
      && pg="$(screen_stack_daemon_window_pid "$SESSION" "$title")"
    if [ -n "$pg" ]; then
      if [ "$kind" = daemon ]; then
        restart_kill_group "$pg" "$port"
        rm -f "$(screen_stack_daemon_pidfile "$SESSION" "$title")" "$marker"
      else
        restart_kill_group "$pg" "$port" keep-leader
      fi
    fi
  fi
  if [ "$(svc_env_state "$key")" != up ]; then
    # A restart is also a start — stopped, shell-only or missing all
    # take the start path.
    svc_start "$key"
    return $?
  fi

  restart_service "$key"
}

# restart_service — the in-place restart for a RUNNING service:
# TERM → grace → KILL the window's process group, then relaunch a
# freshly built command (current ports/env/flags — stateless, like
# -s). The recorded .hist only locates what's running: its port names
# the listener to kill, never the command to relaunch.
restart_service() {
  local svc="$1" scope health session title hist shared=0
  scope="$(svc_scope "$svc")"
  health="$(svc_health "$svc")"
  if [ "$scope" = shared ]; then shared=1; fi

  case "$svc" in
    stt)     session="$STT_SESSION" title=stt ;;
    sidecar)
      if [ "$shared" = 1 ]; then session="$SHARED_SESSION" title=serve; fi ;;
  esac
  if [ "$shared" = 1 ]; then
    hist="$(win_hist "$session" "$SHARED_PORTS_DIR" "$title")"
  else
    session="$SESSION" title="$(svc_title "$svc")"
    hist="$(win_hist "$session" "$PORTS_DIR" "$title")"
  fi

  local cmd="" recorded="" port kind
  [ -f "$hist" ] && recorded="$(cat "$hist")"
  port="$(restart_cmd_port "$recorded")"
  kind="$(screen_stack_session_kind "$session")"

  if [ -z "$kind" ]; then
    # Another user's session keeps its .hist in their own $HOME — probe
    # the configured port instead (bdirector passes the keeper's).
    local probe="$port"
    if [ -z "$probe" ]; then
      probe="$(svc_port "$svc")"
    fi
    if [ -n "$probe" ] && screen_stack_port_open "$probe"; then
      echo "$svc: :$probe answers but there's no own '$session' session — another user's service; restart it as that user" >&2
    else
      echo "$svc: no '$session' session — nothing to restart" >&2
    fi
    return 1
  fi
  if [ -z "$port" ]; then
    echo "$svc: no launch record in $hist — can't locate the running window (never launched, or under another --sidecar mode?)" >&2
    return 1
  fi

  # The window's process group, found through its listener and checked
  # against the session — never signal a group outside it.
  local lpid pg allowed=""
  lpid="$(screen_stack_port_listeners "$port" | head -1)"
  if [ -z "$lpid" ]; then
    if screen_stack_port_open "$port"; then
      echo "$svc: :$port is held by another user's process — not ours to restart" >&2
    else
      echo "$svc: not running (:$port free) — nothing to restart; Ctrl+A into the window or relaunch the stack" >&2
    fi
    return 1
  fi
  if [ "$kind" = daemon ]; then
    # The setsid leader's PID is the window's PGID — still valid when
    # the leader died and left the server orphaned in its group.
    allowed="$(sed -n 1p "$(screen_stack_daemon_pidfile "$session" "$title")" 2>/dev/null || true)"
  else
    allowed="$(screen_stack_session_pgroups "$session" "$(ps -o pgid= -p $$ | tr -d ' ')")"
  fi
  # The listener must descend from a window of the session — servers
  # like pnpm re-group their script shells, so its own pgid is often
  # not the window's group. Walk the ancestor chain and kill the first
  # group that is a window of the session (the port listeners still
  # get their own TERM inside restart_kill_group).
  local apid apg
  pg=""
  apid="$lpid"
  while [ -n "$apid" ] && [ "$apid" != 1 ] && [ "$apid" != 0 ]; do
    apg="$(ps -o pgid= -p "$apid" 2>/dev/null | tr -d ' ')"
    case " $(printf '%s ' $allowed)" in
      *" $apg "*) pg="$apg"; break ;;
    esac
    apid="$(ps -o ppid= -p "$apid" 2>/dev/null | tr -d ' ')"
  done
  if [ -z "$pg" ]; then
    echo "$svc: :$port listener (pid $lpid) doesn't descend from a window of '$session' — refusing to kill it" >&2
    return 1
  fi

  echo "$svc: restarting in '$session' ($kind, :$port)"
  restart_kill_group "$pg" "$port"
  if [ "$kind" = daemon ]; then
    rm -f "$(screen_stack_daemon_pidfile "$session" "$title")"
  elif [ "$shared" = 1 ]; then
    # Single-window shared session: its last window just exited — let
    # screen finish tearing it down so new_window recreates it (-dmS)
    # instead of adding a window to a dying session.
    local i
    for i in $(seq 1 30); do
      screen_stack_screen_session_exists "$session" || break
      sleep 0.1
    done
  fi

  # Relaunch a freshly built command on the backend that hosted it —
  # a single-window shared session may be gone now; new_window
  # recreates it and rewrites the record. An explicit override (the
  # -b web preview) wins over the per-service builder.
  local want
  want="$(svc_port "$svc")"
  [ -n "$want" ] || want="$port"
  cmd="${2:-}"
  if [ -z "$cmd" ]; then
    case "$svc" in
      stt)     cmd="$(build_cmd_shared_stt)" ;;
      sidecar)
        if [ "$shared" = 1 ]; then
          cmd="$(build_cmd_shared_sidecar)"
        else
          cmd="$(build_cmd "$svc")"
        fi ;;
      *)       cmd="$(build_cmd "$svc")" ;;
    esac
  fi
  [ -n "$cmd" ] || { echo "$svc: no launch command available" >&2; return 1; }
  SCREEN_STACK_BACKEND_RESOLVED="$kind"
  screen_stack_new_window "$session" "$title" "$cmd" "$hist"
  restart_wait_up "$svc" "$want" "$health"
}

svc_build() {
  local key="$1" build
  build="$(svc_field "$1" 7)"
  case "$key" in
    client)
      echo "client: npm install + bundle build"
      client_install_deps || return 1
      (cd "$ROOT/blueclient" && npm run build) || return 1
      # Preview mode is explicit in this invocation: the relaunch
      # carries the preview command as an override, and --preview
      # makes any later start/rebuild pick it too. A plain -s/-r web
      # without the flag returns to `npm run dev`.
      if [ "$(svc_env_state client)" = up ]; then
        restart_service client "$(build_cmd_client_preview)"
      else
        svc_start client "$(build_cmd_client_preview)"
      fi ;;
    hud)
      echo "hud: pnpm install"
      hud_install_deps ;;
    docker)
      DOCKER_UP_BUILD=1
      docker_svc_op restart ;;
    *)
      echo "$key: nothing to build" ;;
  esac
}

# ----------------------------------------------------------------------
# Ops dispatcher — kills → restarts → builds/starts, service-table
# order inside each phase.
# ----------------------------------------------------------------------
op_list_has() { case " $2 " in *" $1 "*) return 0 ;; esac; return 1; }

# Does the service take part in this stack? Group-driven restarts only
# touch participating services — a restart never boots an optional
# service the stack never had (hud, an unconfigured docker runtime).
svc_participates() {
  local key="$1" scope
  scope="$(svc_scope "$key")"
  [ "$scope" = shared ] && return 0
  [ -n "$(svc_docker_container "$key")" ] && return 0
  [ "$(svc_env_state "$key")" != down ] && return 0
  [ -n "$(ports_file_get "$key")" ] && return 0
  # env_services members are declared intent — `-r env` reconciles to
  # the configured set even when a window was never launched.
  env_services_has "$key" && return 0
  [ -n "$(svc_field "$key" 7)" ] && [ "$(svc_field "$key" 7)" != - ] && return 1
  # The standard boot set always participates; hud is opt-in only.
  # Telegram participates only while it can actually run — a tokenless
  # env's `-r env`/`-s env` must not boot a bot-less window. Same for
  # the SMS client — an env that never opted in has no
  # <env>.sms-client.yaml.
  case "$key" in
    hud)       return 1 ;;
    telegram)  telegram_configured || return 1 ;;
    smsclient) sms_configured || return 1 ;;
  esac
  return 0
}

run_kill_ops() {
  local key rc=0 all_env=1
  # Killing every env service IS the whole-session teardown — same as
  # -k env: tailscale off, containers down, all window trees killed.
  for key in $(svc_group env); do
    op_list_has "$key" "$OPS_KILL" || all_env=0
  done
  [ "$all_env" = 1 ] && { stop_stack || rc=1; }
  for key in $(printf '%s\n' "$SVC_TABLE" | awk 'NF { print $1 }'); do
    op_list_has "$key" "$OPS_KILL" || continue
    [ "$all_env" = 1 ] && [ "$(svc_scope "$key")" = env ] && continue
    # env_services's shared members ride UP with the env — `env`
    # teardown stays shared-safe: they stop only when named explicitly
    # or reached through the shared/all groups.
    if [ "$(svc_scope "$key")" = shared ] \
        && ! op_list_has "$key" "$OPS_KILL_KEYS" \
        && ! op_list_has shared "$OPS_KILL_GROUPS" \
        && ! op_list_has all "$OPS_KILL_GROUPS"; then
      continue
    fi
    svc_stop "$key" || rc=1
  done
  return "$rc"
}

run_restart_ops() {
  local key rc=0
  for key in $(printf '%s\n' "$SVC_TABLE" | awk 'NF { print $1 }'); do
    op_list_has "$key" "$OPS_RESTART" || continue
    # env_services's shared members ride UP only — `-r env` leaves
    # them alone; `-r and`, `-r shared`, `-r all` still bounce them.
    if [ "$(svc_scope "$key")" = shared ] \
        && op_list_has env "$OPS_RESTART_GROUPS" \
        && ! op_list_has "$key" "$OPS_RESTART_KEYS" \
        && ! op_list_has shared "$OPS_RESTART_GROUPS" \
        && ! op_list_has all "$OPS_RESTART_GROUPS"; then
      continue
    fi
    # Group-derived members only restart when already in the stack —
    # `-r env` never boots an opt-in service (hud) the stack lacks.
    if ! op_list_has "$key" "$OPS_RESTART_KEYS"; then
      svc_participates "$key" || continue
    fi
    svc_restart "$key" || rc=1
  done
  return "$rc"
}

run_start_build_ops() {
  local key rc=0
  for key in $(printf '%s\n' "$SVC_TABLE" | awk 'NF { print $1 }'); do
    op_list_has "$key" "$OPS_BUILD" && { svc_build "$key" || rc=1; }
    op_list_has "$key" "$OPS_START" && { svc_start "$key" || rc=1; }
  done
  return "$rc"
}

# Prerequisites the start/restart/build paths share — the ops
# counterpart of the boot block in start_session.
ops_prereqs() {
  local wants="$1" svc needs_docker=0 needs_config=0 needs_ident=0
  # Kill-only ops need nothing — a teardown must never block on the
  # keeper, the secagent config or identity minting.
  [ -n "${wants// /}" ] || return 0
  for svc in $wants; do
    case "$svc" in
      docker) needs_docker=1 ;;
      secagent) needs_docker=1; needs_ident=1 ;;
      agent) needs_docker=1; needs_ident=1 ;;
      sidecar|voice|stt|telegram|smsclient) needs_ident=1 ;;
      client|hud|pkeeper|gitserver|android) ;;
    esac
  done
  # A dockerized host service only needs bring-up when its container
  # is the target.
  if [ "$needs_docker" = 0 ]; then
    case " $wants " in *" env "*|*" all "*) needs_docker=1 ;; esac
  fi
  [ "$PK_REINSTALL" = 1 ] && pkeeper_reinstall
  ensure_port_keeper
  [ "$needs_docker" = 1 ] && docker_bringup
  # Resolve the secagent's runner config from the env's
  # agent_config.yaml (agent.secretary.user → broker JSON). Starting
  # the secagent (or any host-single boot) regenerates it.
  case " $wants " in
    *" secagent "*|*" env "*|*" all "*) needs_config=1 ;;
  esac
  [ "$SINGLE_USER" = 1 ] && needs_config=1
  if [ "$needs_config" = 1 ]; then
    mkdir -p "$HOME_DIR/temp"
    local env_args=()
    [ -n "$ENV" ] && env_args=(--env "$ENV")
    [ "$SINGLE_USER" = 0 ] || env_args+=(--single-user)
    if ! "$ROOT/scripts/bsec" config --for secagent "${env_args[@]}" \
        -o "$HOME_DIR/temp/secagent-config.json"; then
      echo "secagent config generation failed — review ~/.config/blue-secretary/${ENV:+$ENV.}agent_config.yaml" >&2
      echo "Host-single mode (--single-user) requires a config without isolated accounts; otherwise declare agent.secretary.user." >&2
      exit 1
    fi
  fi
  case " $wants " in
    *" voice "*|*" agent "*|*" sidecar "*|*" secagent "*|*" stt "*|*" env "*|*" all "*)
      sync_home_tools; needs_ident=1 ;;
  esac
  if [ "$needs_ident" = 1 ]; then
    mint_identities
    seed_grants
  fi
  window_env
}

run_ops() {
  local wants
  # Expand groups now that --sidecar is final.
  OPS_KILL="$(svc_expand $OPS_KILL_KEYS $OPS_KILL_GROUPS)"
  OPS_RESTART="$(svc_expand $OPS_RESTART_KEYS $OPS_RESTART_GROUPS)"
  OPS_START="$(svc_expand $OPS_START_KEYS $OPS_START_GROUPS)"
  OPS_BUILD="$(svc_expand $OPS_BUILD_KEYS $OPS_BUILD_GROUPS)"
  wants="$OPS_KILL $OPS_RESTART $OPS_START $OPS_BUILD"
  # A wanted set without secagent means the user doesn't want one —
  # a dockerized secagent's bring-up must not create the container.
  case " $OPS_RESTART $OPS_START $OPS_BUILD " in
    *" secagent "*) ;; *) NO_SECAGENT=1 ;;
  esac
  # A tail-only op is pure tailscaled control — no keeper/docker/config
  # prereqs apply (concatenated keys hold a single service name).
  if [ "${OPS_KILL}${OPS_RESTART}${OPS_START}${OPS_BUILD}" != tail ]; then
    require_commands "$OPS_RESTART $OPS_START $OPS_BUILD"
    ops_prereqs "$OPS_RESTART $OPS_START $OPS_BUILD"
  fi
  local rc=0
  [ -n "$OPS_KILL" ] && { run_kill_ops || rc=1; }
  [ -n "$OPS_RESTART" ] && { run_restart_ops || rc=1; }
  [ -n "$OPS_START$OPS_BUILD" ] && { run_start_build_ops || rc=1; }
  return "$rc"
}

# ----------------------------------------------------------------------
# Status
# ----------------------------------------------------------------------

# PID listening on a TCP port, if any — ours only (unprivileged lsof
# can't see other users' processes; see service_status).
svc_pid() { lsof -tiTCP:"$1" -sTCP:LISTEN 2>/dev/null | head -1 || true; }

# Health probe for a shared service that may run under another user.
shared_service_healthy() { curl -sf --max-time 2 -o /dev/null "$1" 2>/dev/null; }

# One aligned line per service. State is 'up' only when the port is
# listening AND the health URL answers — a live process that never
# bound its port (wedged) or a listener that stopped responding both
# count as not-up. Returns 1 for that case, but only when the service
# was expected to run.
service_status() {
  local name="$1" port="$2" url="$3" pattern="$4" expected="$5"
  local win="${6:-}" pid wpid dpid proc="" rc=0
  # Daemon backend: the window's own process, from its pidfile.
  if [ -n "$win" ]; then
    dpid="$(screen_stack_daemon_window_pid "${win%% *}" "${win#* }")"
    [ -n "$dpid" ] && proc=" · proc $dpid"
  fi
  pid="$(svc_pid "$port")"
  # Listening but not ours (another user's process) — lsof can't see
  # it; the connect probe can.
  if [ -z "$pid" ] && screen_stack_port_open "$port"; then
    pid="? (other user)"
  fi
  if [ -n "$pid" ]; then
    if curl -sf --max-time 2 -o /dev/null "$url" 2>/dev/null; then
      printf '  %-10s :%-5s up      pid %s · ok%s\n' "$name" "$port" "$pid" "$proc"
    else
      printf '  %-10s :%-5s up      pid %s · health FAIL%s\n' "$name" "$port" "$pid" "$proc"
      rc=1
    fi
  else
    wpid="$(pgrep -f "$pattern" 2>/dev/null | head -1 || true)"
    [ -n "$wpid" ] || wpid="$dpid"
    if [ -n "$wpid" ]; then
      printf '  %-10s :%-5s wedged?  pid %s · alive, :%s not listening\n' \
        "$name" "$port" "$wpid" "$port"
    else
      printf '  %-10s :%-5s down\n' "$name" "$port"
    fi
    rc=1
  fi
  [ "$expected" = 1 ] || rc=0
  return "$rc"
}

svc_status() {
  local key="$1" expected="${2:-1}" scope port url pat win sidecar_win container
  scope="$(svc_scope "$key")"
  port="$(svc_port "$key")"
  sidecar_win="$SESSION $(svc_title sidecar)"
  [ "$SIDECAR_MODE" = shared ] && sidecar_win="$SHARED_SESSION serve"
  container="$(svc_docker_container "$key")"
  if [ -n "$container" ]; then
    if docker_container_running "$container"; then
      printf '  %-10s :%-5s up      container %s\n' "$key" "$port" "$container"
      return 0
    fi
    printf '  %-10s :%-5s down     container %s\n' "$key" "$port" "$container"
    [ "$expected" = 1 ] && return 1 || return 0
  fi
  case "$key" in
    voice)    pat="bluedirector voice serve --port $port"; url="http://127.0.0.1:$port/health"; win="$SESSION $(svc_title voice)" ;;
    agent)    pat="bluedirector serve --port $port"; url="http://127.0.0.1:$port/health"; win="$SESSION $(svc_title agent)" ;;
    sidecar)  pat="blue_agent.cli serve --port $port"; url="http://127.0.0.1:$port/docs"; win="$sidecar_win" ;;
    secagent) pat="blue_agent.cli serve --port $port"; url="http://127.0.0.1:$port/docs"; win="$SESSION $(svc_title secagent)" ;;
    client)   pat="vite.*--port $port"; url="http://127.0.0.1:$port/"; win="$SESSION $(svc_title client)" ;;
    hud)      pat="vite.*--port $port"; url="http://127.0.0.1:$port/"; win="$SESSION $(svc_title hud)" ;;
    stt)      pat="bluedirector voice stt --port $port"; url="http://127.0.0.1:$port/health"; win="$STT_SESSION stt" ;;
    pkeeper)  pat="port-keeper serve --port $port"; url="http://127.0.0.1:$port/healthz"; win="" ;;
    gitserver) "$BSEC" gitserver status 2>/dev/null || true; return 0 ;;
    android)   "$BSEC" android status 2>/dev/null || true; return 0 ;;
    smsclient)
      # The app listener answers GET /health — the same readiness
      # probe restart_wait_up uses.
      if [ -n "$port" ] && shared_service_healthy \
          "http://127.0.0.1:$port/health"; then
        local spid; spid="$(svc_pid "$port")"
        printf '  %-10s :%-5s up      pid %s · ok\n' \
          "$key" "$port" "${spid:-? (other user)}"
        return 0
      fi
      local st; st="$(svc_env_state "$key")"
      case "$st" in
        shell)
          printf '  %-10s :%-5s down     window %s idle — start: -s %s\n' \
            "$key" "$port" "$(svc_title "$key")" "$key" ;;
        wedged)
          printf '  %-10s :%-5s wedged?  alive, :%s not listening\n' \
            "$key" "$port" "$port" ;;
        *) printf '  %-10s :%-5s down\n' "$key" "$port" ;;
      esac
      [ "$expected" = 1 ] && return 1 || return 0 ;;
    docker)   docker_svc_op status; return 0 ;;
    tail)     svc_tail_op status; return $? ;;
  esac
  if [ -z "$port" ]; then
    # Portless window service (telegram): report the window's state —
    # there is no listener to probe.
    local st; st="$(svc_env_state "$key")"
    case "$st" in
      up)
        printf '  %-10s :%-5s up      window %s\n' "$key" "-" "$(svc_title "$key")"
        return 0 ;;
      shell)
        printf '  %-10s :%-5s down     window %s idle — start: -s %s\n' \
          "$key" "-" "$(svc_title "$key")" "$key" ;;
      *) printf '  %-10s :%-5s down\n' "$key" "-" ;;
    esac
    [ "$expected" = 1 ] && return 1 || return 0
  fi
  service_status "$key" "$port" "$url" "$pat" "$expected" "$win"
}

status_services() {
  local list="$1" implicit_all="$2" rc=0 svc expected=0
  echo "$SESSION — status"
  echo "  folder $ROOT  home $HOME_DIR"

  local s sessions="$SESSION" line=""
  [ "$SIDECAR_MODE" = shared ] && sessions="$sessions $SHARED_SESSION"
  [ "$RUN_STT" = 1 ] && sessions="$sessions $STT_SESSION"
  local kind
  for s in $sessions; do
    kind="$(screen_stack_session_kind "$s")"
    if [ -n "$kind" ]; then
      line="$line $s=up($kind)"
    elif [ "$s" = "$SHARED_SESSION" ] && screen_stack_port_open "$SIDECAR_PORT"; then
      line="$line $s=external"
    elif [ "$s" = "$STT_SESSION" ] && screen_stack_port_open "$STT_PORT"; then
      line="$line $s=external"
    else
      line="$line $s=down"
    fi
  done
  echo "  sessions:$line"
  echo

  for svc in $list; do
    expected=1
    # Voice is an optional satellite — a bare -S reports it as down
    # without failing the stack; `-S voice` still marks it expected.
    if [ "$svc" = voice ] && [ "$implicit_all" = 1 ] \
        && [ "$RUN_VOICE" != 1 ]; then
      expected=0
    fi
    # Same for the env's Telegram client: report it, but a tokenless
    # env's `-S` doesn't fail on a bot that was never configured.
    if [ "$svc" = telegram ] && [ "$implicit_all" = 1 ] \
        && ! telegram_configured; then
      expected=0
    fi
    # And the opt-in SMS client — report it, but an env that never
    # seeded <env>.sms-client.yaml doesn't fail on it.
    if [ "$svc" = smsclient ] && [ "$implicit_all" = 1 ] \
        && ! sms_configured; then
      expected=0
    fi
    svc_status "$svc" "$expected" || rc=1
  done

  # `-S tail` already printed the detailed mount report — don't repeat
  # the one-line summary under it.
  case " $list " in
    *" tail "*) ;;
    *) ts_serve_status || rc=1 ;;
  esac

  if [ "$implicit_all" = 1 ] \
      && { [ -n "$DOCKER_USERS" ] || [ -n "$DOCKER_SECAGENT" ]; }; then
    echo
    docker_svc_op status
  fi

  [ "$SIDECAR_MODE" = shared ] && echo "  (sidecar: shared 'blue-agent' session)"
  [ "$RUN_STT" = 1 ] && echo "  (stt: shared 'blue-stt' session)"
  return "$rc"
}

run_status() {
  local list
  if [ "$STATUS_IMPLICIT_ALL" = 1 ]; then
    # The old full report: the env's enabled set + the shared probes.
    list="voice agent sidecar secagent client telegram smsclient"
    [ "$RUN_HUD" = 1 ] && list="$list hud"
    list="$list pkeeper stt"
    # env_services: the configured set IS the env — report it plus the
    # standard shared probes (its own shared members are already inside).
    env_services_resolve
    if [ -n "$ENV_SERVICES_RESOLVED" ]; then
      list="$(printf '%s\n' $ENV_SERVICES_RESOLVED telegram smsclient \
        pkeeper stt | awk '!seen[$1]++' | tr '\n' ' ')"
    fi
    case " $(ports_file_svcs | tr '\n' ' ')" in
      *" hud "*)
        case " $list " in *" hud "*) ;; *) list="$list hud" ;; esac ;;
    esac
    status_services "$list" 1
  else
    OPS_STATUS="$(svc_expand $OPS_STATUS)"
    status_services "$OPS_STATUS" 0
  fi
}

# ----------------------------------------------------------------------
# Tailscale Serve — remote access to this env's stack (see header)
#
# `tail` is a control service, not a window: `tailscale serve --bg`
# stores the mounts inside tailscaled, so there is nothing to attach
# to and no port of its own. Ops are pure control:
#   -s tail   publish this env's mounts (idempotent — re-mounts replace)
#   -r tail   unpublish + republish
#   -k tail   unpublish this env's :$TS_PORT mounts (other ports stay)
#   -S tail   mounts, per-backend reachability and the public URL
# The key joins the `env` group only while TS_PORT is set (svc_group),
# so `-k env` always unpublishes and tailnet-less envs (dev_e2e, Linux,
# --no-tailscale) never list it.
TS_WARN=""            # publish warnings collected for the launch summary
# ----------------------------------------------------------------------
ts_cli() {
  if command -v tailscale >/dev/null 2>&1; then
    command -v tailscale
  elif [ -x /Applications/Tailscale.app/Contents/MacOS/Tailscale ]; then
    echo /Applications/Tailscale.app/Contents/MacOS/Tailscale
  fi
}

# Run a tailscale command with a time limit: `serve` waits on a prompt
# when HTTPS certificates aren't enabled for the tailnet yet.
ts_run() {
  local limit=20 pid waited=0
  "$@" >"$TS_LOG" 2>&1 &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    if [ "$waited" -ge "$limit" ]; then
      kill "$pid" 2>/dev/null
      wait "$pid" 2>/dev/null
      return 124
    fi
    sleep 1
    waited=$((waited + 1))
  done
  wait "$pid"
}

# The machine's tailnet URL for this env's port, resolved from the live
# serve config; TAILNET_NAME (the launcher's export) is the fallback.
ts_url() {
  local ts="$1" url
  url="$("$ts" serve status 2>/dev/null | awk -v want="$TS_PORT" '
    /^https:\/\// {
      host=$1; sub("^https://", "", host)
      p=host; if (!index(p, ":")) p="443"; else sub(".*:", "", p)
      if (p == want) { print $1; exit }
    }')"
  if [ -n "$url" ]; then
    printf '%s' "$url"
  elif [ -n "${TAILNET_NAME:-}" ]; then
    printf 'https://%s:%s' "$TAILNET_NAME" "$TS_PORT"
  else
    printf 'https://<machine>.ts.net:%s' "$TS_PORT"
  fi
}

# `path backend-port` pairs of this env's :$TS_PORT block, parsed from
# `tailscale serve status` text output:
#   https://<host>[:<port>] (tailnet only)
#   |-- /agent proxy http://127.0.0.1:8766
ts_serve_mounts() {
  "$1" serve status 2>/dev/null | awk -v want="$TS_PORT" '
    /^https:\/\// {
      host=$1; sub("^https://", "", host)
      p=host; if (!index(p, ":")) p="443"; else sub(".*:", "", p)
      cur = (p == want)
    }
    cur && index($0, " proxy ") {
      for (i = 1; i <= NF; i++)
        if ($i == "proxy" && i + 1 <= NF) {
          t=$(i+1); sub(".*:", "", t); print $(i-1), t
        }
    }'
}

# Publish this env's mounts. A service mounts when this run launches it
# (RUN_* window flag) OR its backend port already answers — the second
# case covers docker runtimes: the container publishes the keeper port
# on loopback while the RUN_* window flag is 0. Secagent stays internal
# (never mounted). Failures are loud — a launch that expects to be
# published and can't is a real problem, so the rc propagates to the op
# exit code and TS_WARN surfaces in the launch summary.
ts_serve_apply() {
  [ -n "$TS_PORT" ] || return 0
  local ts
  ts="$(ts_cli)"
  if [ -z "$ts" ]; then
    TS_WARN="tailscale CLI not found — install tailscale or open Tailscale.app, then republish: -s tail"
    echo "tailscale → $TS_WARN" >&2
    return 1
  fi
  TS_LOG="$(mktemp "${TMPDIR:-/tmp}/bluebutton-ts.XXXXXX")"
  if ! ts_run "$ts" status; then
    TS_WARN="tailscaled unreachable ($(head -1 "$TS_LOG")) — open Tailscale.app, then republish: -s tail"
    echo "tailscale → $TS_WARN" >&2
    rm -f "$TS_LOG"; TS_LOG=/dev/null
    return 1
  fi
  local url spec path port run skipped="" failed=""
  url="$(ts_url "$ts")"
  for spec in "/:$CLIENT_PORT:$RUN_CLIENT" "/agent:$AGENT_PORT:$RUN_AGENT" \
              "/voice:$VOICE_PORT:$RUN_VOICE"; do
    path="${spec%%:*}"; port="${spec#*:}"; run="${port#*:}"; port="${port%%:*}"
    if [ "$run" != 1 ] && ! screen_stack_port_open "$port"; then
      skipped="$skipped $path"
      continue
    fi
    if [ "$path" = / ]; then
      ts_run "$ts" serve --bg --https="$TS_PORT" "http://127.0.0.1:$port"
    else
      ts_run "$ts" serve --bg --https="$TS_PORT" --set-path "$path" \
        "http://127.0.0.1:$port"
    fi && continue
    echo "tailscale → could not publish $path on :$TS_PORT:" >&2
    sed 's/^/    /' "$TS_LOG" >&2
    failed="$failed $path"
  done
  rm -f "$TS_LOG"; TS_LOG=/dev/null
  if [ -n "$skipped" ]; then
    echo "tailscale → skipped mount(s):$skipped — no backend listening" >&2
  fi
  if [ -n "$failed" ]; then
    TS_WARN="tailscale mount(s) failed:$failed — env not fully published on $url (republish: -s tail)"
    echo "tailscale → $TS_WARN" >&2
    return 1
  fi
  if [ -n "$skipped" ]; then
    TS_WARN="tailscale published on $url — skipped mounts with no listener:$skipped (republish: -s tail)"
  fi
  echo "tailscale → published on $url"
  return 0
}

# Remove this env's mounts only — other ports' config stays. The mounts
# live in tailscaled, so a missing CLI leaves stale mounts behind.
ts_serve_remove() {
  [ -n "$TS_PORT" ] || return 0
  local ts path rc=0
  ts="$(ts_cli)"
  if [ -z "$ts" ]; then
    echo "tailscale → CLI not found — :$TS_PORT mounts (if any) stay in tailscaled; remove later with -k tail" >&2
    return 1
  fi
  TS_LOG="$(mktemp "${TMPDIR:-/tmp}/bluebutton-ts.XXXXXX")"
  for path in /agent /voice; do
    ts_run "$ts" serve --https="$TS_PORT" --set-path "$path" off || rc=1
  done
  ts_run "$ts" serve --https="$TS_PORT" off || rc=1
  if [ "$rc" = 0 ]; then
    echo "tailscale → unpublished :$TS_PORT"
  else
    echo "tailscale → could not remove :$TS_PORT mounts:" >&2
    sed 's/^/    /' "$TS_LOG" >&2
  fi
  rm -f "$TS_LOG"; TS_LOG=/dev/null
  return "$rc"
}

# One status line in the whole-stack report ("published / not published
# / CLI not found / backends down"), or — with an argument — the -S tail
# detail: the URL plus every mount's backend reachability. rc=1 means
# the env is not in its declared published state.
ts_serve_status() {
  local detail="${1:-}"
  if [ -z "$TS_PORT" ]; then
    [ -n "$detail" ] && \
      printf '  %-10s %-5s  not enabled — this env has no tailnet port (pass --ts-port, or launch via bdirector/bdocker defaults)\n' tailnet "-"
    return 0
  fi
  local ts mounts path tport url rc=0 bad="" list=""
  ts="$(ts_cli)"
  if [ -z "$ts" ]; then
    printf '  %-10s :%-5s FAIL — tailscale CLI not found (install tailscale or open Tailscale.app)\n' tailnet "$TS_PORT"
    return 1
  fi
  mounts="$(ts_serve_mounts "$ts")"
  if [ -z "$mounts" ]; then
    printf '  %-10s :%-5s not published — republish with -s tail\n' tailnet "$TS_PORT"
    return 1
  fi
  url="$(ts_url "$ts")"
  [ -n "$detail" ] && \
    printf '  %-10s :%-5s published — %s\n' tailnet "$TS_PORT" "$url"
  while read -r path tport; do
    [ -n "$path" ] || continue
    list="$list $path"
    if screen_stack_port_open "$tport"; then
      [ -n "$detail" ] && printf '    %-8s → 127.0.0.1:%-6s ok\n' "$path" "$tport"
    else
      [ -n "$detail" ] && printf '    %-8s → 127.0.0.1:%-6s BACKEND DOWN\n' "$path" "$tport"
      bad="$bad $path"; rc=1
    fi
  done <<<"$mounts"
  if [ -z "$detail" ]; then
    if [ "$rc" = 0 ]; then
      printf '  %-10s :%-5s published (%s) — %s\n' tailnet "$TS_PORT" "${list# }" "$url"
    else
      printf '  %-10s :%-5s published, backend(s) down:%s — %s\n' tailnet "$TS_PORT" "$bad" "$url"
    fi
  fi
  return "$rc"
}

# The `tail` control service — no window, no port column, no .hist; ops
# map straight onto this env's Tailscale Serve mount set.
svc_tail_op() {
  case "$1" in
    start)
      [ -n "$TS_PORT" ] || { echo "tail: this env has no tailnet port (no --ts-port) — nothing to publish"; return 0; }
      ts_serve_apply ;;
    restart)
      [ -n "$TS_PORT" ] || { echo "tail: this env has no tailnet port (no --ts-port) — nothing to republish"; return 0; }
      ts_serve_remove || true
      ts_serve_apply ;;
    stop)
      [ -n "$TS_PORT" ] || { echo "tail: this env has no tailnet port (no --ts-port) — nothing to unpublish"; return 0; }
      ts_serve_remove ;;
    status)
      ts_serve_status detail ;;
  esac
}

# Version stamp — captured once at boot so the windows report the
# checkout their code actually came from even if it moves afterwards.
# Prints the BLUE_REPO_* assignments for one repo dir; empty output
# (no git, not a repo) is fine — GET /version falls back to asking
# git itself.
repo_version_env() {
  local dir="$1" sha branch date dirty
  sha="$(git -C "$dir" rev-parse HEAD 2>/dev/null || true)"
  [ -n "$sha" ] || return 0
  branch="$(git -C "$dir" symbolic-ref --short HEAD 2>/dev/null || true)"
  date="$(git -C "$dir" show -s --format=%cI HEAD 2>/dev/null || true)"
  if [ -n "$(git -C "$dir" status --porcelain 2>/dev/null)" ]; then
    dirty=1
  else
    dirty=0
  fi
  printf "BLUE_REPO_SHA='%s' BLUE_REPO_BRANCH='%s' BLUE_REPO_DATE='%s' BLUE_REPO_DIRTY='%s'" \
    "$sha" "${branch:-unknown}" "${date:-unknown}" "$dirty"
}

# ----------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------
attach_session() {
  local ref
  ref="$(screen_stack_session_ref "$SESSION")"
  if [ -n "$ref" ]; then
    # -x (multi-display) attaches even when the session is attached
    # elsewhere; exec so the script doesn't linger under the session.
    # PID-qualified — a bare name prefix-matches sibling env sessions.
    exec screen -x "$ref"
  fi
  if screen_stack_daemon_session_exists "$SESSION"; then
    screen_stack_print_logs_hint "$SESSION" >&2
    screen_stack_session_logs "$SESSION" | sed 's/^/  /' >&2
    exit 1
  fi
  echo "no '$SESSION' session — start it first" >&2
  exit 1
}

# Full env teardown — the -k env / -k all path: tailscale mounts off,
# docker containers down, then TERM → grace → KILL every window's
# process group and sweep strays by the recorded ports.
stop_stack() {
  ts_serve_remove || true   # a failed unpublish must not abort teardown
  docker_teardown
  screen_stack_kill "$SESSION" $(ports_file_ports | tr '\n' ' ')
  rm -f "$(env_ports_file)" "$PORTS_DIR/$SESSION"-*.hist \
    "$PORTS_DIR/$SESSION"-*.pgid "$PORTS_DIR/$SESSION"@*.pid 2>/dev/null || true
}

# The placeholder shell window's map text — kept fresh by
# refresh_shell_map when ops change the running set.
shell_map_text() {
  local map="0=shell" svc
  for svc in voice agent sidecar secagent client hud smsclient; do
    ports_file_get "$svc" >/dev/null 2>&1 || continue
    local p; p="$(ports_file_get "$svc")"
    [ -n "$p" ] && map="$map $svc:$p"
  done
  for svc in $DOCKER_USERS; do
    [ "$svc" = "$DOCKER_SECAGENT" ] && continue
    map="$map docker-$svc"
  done
  # Portless env windows (telegram) list by their live marker.
  [ -n "$(win_live_pgid "$(win_marker "$SESSION" "$PORTS_DIR" "$(svc_title telegram)")")" ] \
    && map="$map telegram"
  printf '%s' "$map"
}

# Window 0 lists the live service map so Ctrl+A <n> navigation
# survives partial stacks — restuffed after start/stop ops.
refresh_shell_map() {
  [ "$(screen_stack_session_kind "$SESSION")" = screen ] || return 0
  local title="shell${ENV:+:$ENV}" marker pg
  marker="$(win_marker "$SESSION" "$PORTS_DIR" "$title")"
  pg="$(win_session_pgid "$SESSION" "$marker" "$title")"
  [ -n "$pg" ] || return 0
  win_stuff_cmd "$SESSION" "$title" \
    "clear; echo '$SESSION — windows: $(shell_map_text)'"
}

create_shell_window() {
  local title="shell${ENV:+:$ENV}" marker
  marker="$(win_marker "$SESSION" "$PORTS_DIR" "$title")"
  new_window "$title" \
    "$WINMARK'$marker'; echo '$SESSION — windows: $(shell_map_text)'; exec bash"
}

new_window() {
  # screen_stack_new_window shields the window's shell from the
  # Ctrl+C that kills its server, then execs an interactive bash —
  # a dead server never takes the window (or the session) down.
  # Each window gets a dedicated HISTFILE seeded with its launch
  # command: Ctrl+C the server, then ↑ + Enter restarts it. The name
  # carries $SESSION so parallel envs never share history.
  local hist
  hist="$(win_hist "$SESSION" "$PORTS_DIR" "$1")"
  screen_stack_new_window "$SESSION" "$1" "$2" "$hist"
}

# Boot-time window creation — the docker log tails ride the same
# window plumbing (their "service" is the container).
create_docker_windows() {
  local du title
  for du in $DOCKER_USERS; do
    [ "$du" = "$DOCKER_SECAGENT" ] && continue
    title="docker-$du${ENV:+:$ENV}"
    new_window "$title" "$(build_cmd_docker_tail "blue-agent-$DENV-$du")"
    echo "docker-$du → container log tail (blue-agent-$DENV-$du)"
  done
  if [ -n "$DOCKER_SECAGENT" ]; then
    title="docker-secagent${ENV:+:$ENV}"
    new_window "$title" "$(build_cmd_docker_tail "blue-secagent-$DENV")"
    echo "docker-secagent → container log tail (blue-secagent-$DENV)"
  fi
  if [ -n "$DOCKER_DIRECTOR" ]; then
    title="docker-director${ENV:+:$ENV}"
    new_window "$title" "$(build_cmd_docker_tail "blue-director-$DENV")"
    echo "docker-director → container log tail (blue-director-$DENV)"
  fi
}

# Bare-launch wiring for env_services: the configured set — not the
# built-in defaults — decides which windows the stack boots (the same
# `env` expansion the ops paths honor). Docker runtimes stay
# config-driven (agent.*.runtime in agent_config.yaml): env_services
# picks the windows, docker_detect() already claimed the containers.
apply_env_services_launch() {
  env_services_resolve
  [ -n "$ENV_SERVICES_RESOLVED" ] || return 0
  local key
  RUN_VOICE=0 RUN_AGENT=0 RUN_SIDECAR=0 RUN_SECAGENT=0 RUN_CLIENT=0 \
    RUN_HUD=0 RUN_STT=0
  for key in $ENV_SERVICES_RESOLVED; do
    case "$key" in
      voice)    RUN_VOICE=1 ;;
      agent)    RUN_AGENT=1 ;;
      sidecar)  RUN_SIDECAR=1 ;;
      secagent) RUN_SECAGENT=1 ;;
      client)   RUN_CLIENT=1 ;;
      hud)      RUN_HUD=1 ;;
      stt)      RUN_STT=1 ;;
      gitserver) RUN_GIT=1 ;;
      android)  RUN_ANDROID=1 ;;
    esac
  done
  # Containerized services keep their containers — a dockerized
  # director/secagent is not a host window even when listed.
  [ -n "$DOCKER_DIRECTOR" ] && RUN_AGENT=0
  [ -n "$DOCKER_SECAGENT" ] && RUN_SECAGENT=0
  # A configured set without secagent skips the dockerized one too.
  env_services_has secagent || NO_SECAGENT=1
  # Hard prerequisite — a declared `docker` service needs a configured
  # docker runtime; it is never silently dropped.
  if env_services_has docker && [ -z "$(docker_container_names)" ]; then
    echo "env_services: 'docker' selected but the env has no docker runtimes —" \
      "set runtime: docker on agent_users/agent.secretary in ${ENV:+$ENV.}agent_config.yaml" >&2
    exit 1
  fi
  echo "env_services: launching $ENV_SERVICES_RESOLVED"
}

# ----------------------------------------------------------------------
# Full launch — boot or top-up.
# ----------------------------------------------------------------------
launch_stack() {
  # Ports of the services this run actually starts — recorded for
  # -k env and checked for duplicates/foreign listeners. In shared
  # mode the sidecar port joins the dup check (it isn't recorded in
  # this session's file — the shared file owns it).
  local enabled="" check_ports="" dups
  [ "$RUN_VOICE" = 1 ] && enabled="$enabled voice=$VOICE_PORT"
  [ "$RUN_AGENT" = 1 ] && enabled="$enabled agent=$AGENT_PORT"
  if [ "$RUN_SIDECAR" = 1 ] && [ "$SIDECAR_MODE" = private ]; then
    enabled="$enabled sidecar=$SIDECAR_PORT"
  fi
  [ "$RUN_SECAGENT" = 1 ] && enabled="$enabled secagent=$SECAGENT_PORT"
  [ "$RUN_CLIENT" = 1 ] && enabled="$enabled client=$CLIENT_PORT"
  [ "$RUN_HUD" = 1 ] && enabled="$enabled hud=$HUD_PORT"
  enabled="${enabled# }"
  check_ports="$(printf '%s\n' $enabled | cut -d= -f2 | tr '\n' ' ')"
  if [ "$RUN_SIDECAR" = 1 ] && [ "$SIDECAR_MODE" = shared ]; then
    check_ports="$check_ports $SIDECAR_PORT"
  fi

  # Keeper first: containers' published ports are keeper-registered,
  # so `bsec docker up` needs it answering. Then docker bring-up —
  # fail-fast before a single window exists; containers from a
  # previous launch are reused (idempotent `up`).
  [ "$PK_REINSTALL" = 1 ] && pkeeper_reinstall
  ensure_port_keeper
  docker_bringup

  local session_existed=0 to_start=""
  if screen_stack_session_exists "$SESSION"; then
    session_existed=1
    # A live session is reused when its recorded ports match this
    # run's — a stale record (other -p values) would keep proxying to
    # the wrong ports. Services absent from the record (stopped or
    # never launched) are topped up instead of erroring.
    local pair svc port recorded
    for pair in $enabled; do
      svc="${pair%%=*}"; port="${pair#*=}"
      recorded="$(ports_file_get "$svc")"
      if [ -z "$recorded" ]; then
        # Legacy bare-port file: the svc counts as recorded when its
        # port is listed.
        ports_file_ports | grep -qx "$port" && recorded="$port"
      fi
      if [ -n "$recorded" ]; then
        if [ "$recorded" != "$port" ]; then
          echo "session '$SESSION' holds $svc on :$recorded but this run wants :$port — kill it first: $0 -k env${ENV:+ -e $ENV}" >&2
          exit 1
        fi
      else
        to_start="$to_start $svc"
      fi
    done
    if [ -z "$to_start" ]; then
      echo "session '$SESSION' already running ($(screen_stack_session_kind "$SESSION")) — attach: $0 -x${ENV:+ -e $ENV}"
      ts_serve_apply || true
      [ -n "$TS_WARN" ] && echo "WARNING: $TS_WARN" >&2
      return 0
    fi
    to_start="${to_start# }"
    echo "session '$SESSION' is up — topping up:$to_start"
  else
    to_start="$(printf '%s\n' $enabled | cut -d= -f1 | tr '\n' ' ')"
  fi

  dups="$(printf '%s\n' $check_ports | sort -n | uniq -d)"
  if [ -n "$dups" ]; then
    echo "duplicate port(s) requested: $dups — each service needs its own port" >&2
    exit 1
  fi

  # A port we're about to claim that's already listening belongs to a
  # foreign server — abort rather than silently reuse it. (Services
  # still recorded in the session file aren't in to_start; their
  # listeners are ours.)
  local pair svc port
  for pair in $enabled; do
    svc="${pair%%=*}"; port="${pair#*=}"
    case " $to_start " in *" $svc "*) ;; *) continue ;; esac
    if screen_stack_port_in_use "$port"; then
      echo "port $port is already listening — pick another port or stop the other process" >&2
      exit 1
    fi
  done

  # Resolve the secagent's runner config from the env's
  # agent_config.yaml (agent.secretary.user → broker JSON). Fails the
  # boot when the block is missing/invalid — the secagent would
  # otherwise spawn sessions as the main user.
  if [ "$RUN_SECAGENT" = 1 ] || [ "$SINGLE_USER" = 1 ]; then
    mkdir -p "$HOME_DIR/temp"
    env_args=()
    [ -n "$ENV" ] && env_args=(--env "$ENV")
    [ "$SINGLE_USER" = 0 ] || env_args+=(--single-user)
    if ! "$ROOT/scripts/bsec" config --for secagent "${env_args[@]}" \
        -o "$HOME_DIR/temp/secagent-config.json"; then
      echo "secagent config generation failed — review ~/.config/blue-secretary/${ENV:+$ENV.}agent_config.yaml" >&2
      echo "Host-single mode (--single-user) requires a config without isolated accounts; otherwise declare agent.secretary.user." >&2
      exit 1
    fi
  fi

  # Home tools: the home keeps a *copy* of home-skel/scripts (they run
  # with the home as cwd). Refresh on every launch — a stale copy is
  # a silent auth/protocol drift, as the tool set tracks the servers.
  sync_home_tools

  # The keeper must answer before identities mint; the shared
  # sidecar/STT windows then launch with their own key injected.
  mint_identities
  seed_grants
  if [ "$RUN_SIDECAR" = 1 ] && [ "$SIDECAR_MODE" = shared ]; then
    svc_start sidecar
  fi
  [ "$RUN_STT" = 1 ] && svc_start stt
  # env_services-declared shared plumbing rides up with the env —
  # shared-safe: env teardown still never stops it. Failures abort:
  # a declared service never drops silently (bsec prints the concrete
  # reason, e.g. the platform-tools hint when adb is missing).
  [ "$RUN_GIT" = 1 ] && { svc_start gitserver || exit 1; }
  [ "$RUN_ANDROID" = 1 ] && { svc_start android || exit 1; }

  mkdir -p "$PORTS_DIR"
  window_env

  # Window 0 is a placeholder shell; its text lists the real map so
  # Ctrl+A <n> navigation survives partial stacks. Daemon backend: no
  # windows to navigate, so no placeholder.
  if [ "$session_existed" = 0 ]; then
    if [ "$SCREEN_STACK_BACKEND_RESOLVED" = screen ] \
        || screen_stack_screen_session_exists "$SESSION"; then
      # Record env ports first — the map reads them.
      local pair
      for pair in $enabled; do
        ports_file_set "${pair%%=*}" "${pair#*=}"
      done
      create_shell_window
    else
      local pair
      for pair in $enabled; do
        ports_file_set "${pair%%=*}" "${pair#*=}"
      done
    fi
  else
    local pair
    for pair in $enabled; do
      ports_file_set "${pair%%=*}" "${pair#*=}"
    done
    refresh_shell_map
  fi

  local svc
  for svc in $to_start; do
    svc_start "$svc"
  done
  # The env's Telegram client — a host window on bare-metal envs (the
  # blue-telegram-<env> container rode docker_bringup when the env
  # dockerizes). Joins quietly only when a bot token exists.
  if [ -z "$(svc_docker_container telegram)" ] && telegram_configured; then
    svc_start telegram \
      || echo "warning: telegram window failed to launch" >&2
  fi
  # The env's SMS client — same dual-mode shape (container on docker
  # envs), but it joins only for an opted-in env — the
  # <env>.sms-client.yaml config is the opt-in marker (an env_services
  # member is the opt-in too — svc_start seeds it).
  if [ -z "$(svc_docker_container smsclient)" ] \
      && { sms_configured || env_services_has smsclient; }; then
    svc_start smsclient \
      || echo "warning: smsclient window failed to launch" >&2
  fi
  [ "$session_existed" = 0 ] && create_docker_windows
  ts_serve_apply || true
  if [ "$(screen_stack_session_kind "$SESSION")" = daemon ]; then
    echo "session up (daemon) — logs: tail -f $SCREEN_STACK_LOG_DIR/$SESSION-*.log · stop: ./scripts/run_blue_director.sh -k env${ENV:+ -e $ENV}"
  else
    echo "session up — attach: screen -r $SESSION · stop: ./scripts/run_blue_director.sh -k env${ENV:+ -e $ENV}"
  fi
  [ -n "$TS_WARN" ] && echo "WARNING: $TS_WARN" >&2
}

open_browser() {
  # The client discovers voice/agent through the vite proxy env, so
  # the opened URL stays clean.
  local url="http://localhost:$CLIENT_PORT"
  for _ in $(seq 1 60); do
    curl -sf "$url" >/dev/null 2>&1 && break
    sleep 0.5
  done
  if [ "$(uname -s)" = Darwin ]; then
    open -a "Google Chrome" "$url" 2>/dev/null || open "$url"
  elif command -v xdg-open >/dev/null 2>&1 && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    xdg-open "$url" >/dev/null 2>&1 || echo "Open $url in your browser."
  else
    echo "Open $url in your browser (no desktop browser detected)."
  fi
}

# ----------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------
main() {
  parse_args "$@"

  # Shared screen-session lifecycle (probes, window plumbing, the
  # TERM→grace→KILL teardown) — sourced lazily so -h and -v work
  # without it. Canonical: port-keeper/scripts/screen_stack.sh in this
  # repo (linked into ~/.local/lib by scripts/install).
  . "$HOME/.local/lib/screen_stack.sh" || {
    echo "missing ~/.local/lib/screen_stack.sh — symlink it from port-keeper/scripts/screen_stack.sh (or run scripts/install)" >&2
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

  if ! declare -F screen_stack_resolve_backend >/dev/null; then
    echo "~/.local/lib/screen_stack.sh predates the daemon backend — relink it to port-keeper/scripts/screen_stack.sh (or run scripts/install)" >&2
    exit 1
  fi

  validate_options
  load_local_env
  docker_detect

  if [ "$ATTACH" = 1 ]; then attach_session; fi
  if ops_any || [ -n "$OPS_STATUS" ] || [ "$STATUS_IMPLICIT_ALL" = 1 ]; then
    local rc=0 wants
    if ops_any; then
      # Dirs/installs follow the start-ish wants — a pure teardown
      # needs neither.
      wants="$(svc_expand $OPS_RESTART_KEYS $OPS_RESTART_GROUPS \
        $OPS_START_KEYS $OPS_START_GROUPS $OPS_BUILD_KEYS $OPS_BUILD_GROUPS)"
      validate_dirs "$wants"
      ensure_installed "$wants"
      run_ops || rc=1
      refresh_shell_map
    fi
    if [ -n "$OPS_STATUS" ] || [ "$STATUS_IMPLICIT_ALL" = 1 ]; then
      run_status || rc=1
    fi
    [ "$OPEN_BROWSER" = 1 ] && open_browser
    exit "$rc"
  fi

  # env_services (agent_config.yaml root key) replaces the built-in
  # boot set — applied after docker_detect so containerized services
  # still land in docker, not windows.
  apply_env_services_launch
  local bootwants="${ENV_SERVICES_RESOLVED:-env}"
  validate_dirs "$bootwants"
  ensure_installed "$bootwants"
  require_commands "$bootwants"

  launch_stack
  if [ "$OPEN_BROWSER" = 1 ] && [ "$RUN_CLIENT" = 1 ]; then open_browser; fi
}

main "$@"
