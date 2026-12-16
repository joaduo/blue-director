#!/usr/bin/env bash
# stack.sh — the docker-single stack orchestrator: one disposable fat
# container that IS a Linux host for env <env>, running the real
# install + blauncher against the bind-mounted checkout. Shared
# machinery: `bdocker -e <env>` drives it for envs declaring
# `agent.env_mode: docker-single`; scripts/e2e/e2e-docker-single.sh is
# a thin lane pinning env `leg`. See
# docs/operations/docker-single-testbed.md.
#
#   docker/docker-single/stack.sh --env NAME [opts] <command> [args]
#
#   --env NAME       env name (container blue-ds-NAME, inner env NAME)
#   --context NAME   docker context (default: the active one)
#   --publish H:P    publish the inner web client on the host
#                    (default: the container's own 5177 mapping —
#                    required for `up`)
#   --inner-users M  single | multi  (inner lane; --multi = multi)
#   --multi          shortcut for --inner-users multi
#   --git MODE       gitserver | local | shared — the inner canonical
#                    git store (default gitserver: an in-container
#                    sshd + git-serve; `local` seeds plain repos under
#                    /root/src; `shared` rewrites repo: URLs at the
#                    host's shared gitserver — needs --git-port +
#                    --ssh-identity)
#   --git-port N     shared lane: the host gitserver's keeper port
#   --seed FILE      host agent_config.yaml carrying the
#                    agent.docker_single seed (secretary/users) —
#                    mounted read-only at /outer-config/
#   --ssh-identity F shared lane: private key enrolled on the shared
#                    store, mounted read-only
#
#   build        build the blue-docker-single image (cached layers)
#   up           create the container, provision, boot the env, wait
#                for director /health (builds the image when missing)
#   smoke        gate — director /health, web client answers on the
#                published port, one echo-backend turn completes (+
#                ssh banner when the gitserver lane is provisioned)
#   smoke-multi  smoke + assert the echo session ran as the declared
#                agent uid (<env>-secretary, not root) — the host-multi
#                isolation proof
#   reload       restart the stack in place (state persists; the
#                provisioned lane is kept — docker-single.env)
#   reset        recreate the container — fresh seeded state;
#                toolchain cache volumes are kept (clean drops them)
#   down         kill the env + docker rm the container (never touches
#                the image or the cache volumes)
#   clean        down + remove the image and every blue-<env>-ds-*
#                volume
#   shell        interactive bash inside the container
#   exec CMD...  run an arbitrary command inside the container
#   status       container state + inner -S (-S prints `? (other
#                user)` for ports held by other-uid procs it can't
#                attribute — on the multi lane root sees all)
#   logs [SVC]   follow the daemon-backend window logs — all windows,
#                or one service (agent|secagent|sidecar|client|voice)
#
# The DS_* environment variables are the same knobs in env form —
# flags win over DS_ENV / DS_CONTEXT / DS_PUBLISH / DS_GIT /
# DS_GIT_PORT / DS_SEED_CONFIG / DS_SSH_IDENTITY / DS_INNER_USERS
# (bdocker passes flags; they are just plumbing).
#
# Requires a HOST-side agent environment (docker on this machine —
# colima or any reachable daemon; dockerized workers have no socket).
# No DinD inside: the inner modes are host-single / host-multi
# (in-container useradd) — never `runtime: docker`.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DS_DIR="$ROOT/docker/docker-single"
IMAGE="blue-docker-single"
MIN_VM_MEM=$((4 * 1024 * 1024 * 1024))   # 4 GiB — see preflight_vm

ENV="${DS_ENV:-}"
CONTEXT="${DS_CONTEXT:-}"
PUBLISH="${DS_PUBLISH:-}"
GIT_MODE="${DS_GIT:-gitserver}"
GIT_PORT="${DS_GIT_PORT:-}"
SEED_CONFIG="${DS_SEED_CONFIG:-}"
SSH_IDENTITY="${DS_SSH_IDENTITY:-}"
INNER="${DS_INNER_USERS:-single}"

CMD=""
CMDARGS=()

usage() { sed -n '2,64p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

die() { echo "docker-single: $*" >&2; exit 1; }
warn() { echo "docker-single: $*" >&2; }

while [ $# -gt 0 ]; do
  case "$1" in
    -e|--env)         ENV="${2:?--env needs a name}"; shift ;;
    --context)        CONTEXT="${2:?--context needs a docker context}"; shift ;;
    --publish)        PUBLISH="${2:?--publish needs HOST:PORT}"; shift ;;
    --inner-users)    INNER="${2:?--inner-users needs single|multi}"; shift ;;
    --multi)          INNER=multi ;;
    --git)            GIT_MODE="${2:?--git needs gitserver|local|shared}"; shift ;;
    --git-port)       GIT_PORT="${2:?--git-port needs a port}"; shift ;;
    --seed)           SEED_CONFIG="${2:?--seed needs a file}"; shift ;;
    --ssh-identity)   SSH_IDENTITY="${2:?--ssh-identity needs a file}"; shift ;;
    -h|--help)        usage; exit 0 ;;
    -*)               die "unknown option '$1'" ;;
    *)
      if [ -z "$CMD" ]; then CMD="$1"; else CMDARGS+=("$1"); fi ;;
  esac
  shift
done
[ -n "$CMD" ] || { usage; exit 1; }
[ -n "$ENV" ] || die "--env required"
[[ "$ENV" =~ ^[a-z][a-z0-9_-]{0,39}$ ]] || die "invalid env name '$ENV'"
case "$INNER" in
  single|multi) ;;
  *) die "--inner-users: expected single|multi, got '$INNER'" ;;
esac
case "$GIT_MODE" in
  gitserver|local|shared) ;;
  *) die "--git: expected gitserver|local|shared, got '$GIT_MODE'" ;;
esac
if [ "$GIT_MODE" = shared ] && [ -z "$GIT_PORT" ]; then
  die "--git shared needs --git-port (the host gitserver's keeper port)"
fi
if [ "$GIT_MODE" = shared ] && [ -n "$SSH_IDENTITY" ] && [ ! -f "$SSH_IDENTITY" ]; then
  die "--ssh-identity not found: $SSH_IDENTITY"
fi
if [ -n "$SEED_CONFIG" ] && [ ! -f "$SEED_CONFIG" ]; then
  die "--seed not found: $SEED_CONFIG"
fi

NAME="blue-ds-$ENV"
IN_HOME="/root/.local/share/blue-secretary/$ENV"
# The store port as seen from inside the container: the in-container
# gitserver lane pins a fixed 8011; `shared` rides host.docker.internal
# to the host's keeper port.
GIT_HOST=127.0.0.1
case "$GIT_MODE" in
  shared)    GIT_HOST=host.docker.internal ;;
  gitserver) GIT_PORT="${GIT_PORT:-8011}" ;;
esac

docker_cmd=(docker)
[ -z "$CONTEXT" ] || docker_cmd=(docker --context "$CONTEXT")

# Named toolchain volumes — caches, not env state: they shadow the
# bind mount's .venv/node_modules so a Linux toolchain never clobbers
# the host checkout, and survive `reset` (clean removes them).
VOLUME_MAP=(
  "blue-$ENV-ds-venv:/src/.venv"
  "blue-$ENV-ds-venv-agent:/src/blue-agent/.venv"
  "blue-$ENV-ds-venv-pkeeper:/src/port-keeper/.venv"
  "blue-$ENV-ds-node-modules:/src/blueclient/node_modules"
  "blue-$ENV-ds-uv:/root/.local/share/uv"
  "blue-$ENV-ds-uvcache:/root/.cache/uv"
  "blue-$ENV-ds-npm:/root/.npm"
)
volume_names() { for v in "${VOLUME_MAP[@]}"; do echo "${v%%:*}"; done; }

dexec() {
  "${docker_cmd[@]}" exec \
    -e DS_ENV="$ENV" -e DS_GIT="$GIT_MODE" \
    -e DS_GIT_HOST="$GIT_HOST" -e DS_GIT_PORT="${GIT_PORT:-8011}" \
    -e DS_INNER_USERS="$INNER" \
    "$NAME" "$@"
}
dexec_it() {
  "${docker_cmd[@]}" exec -it \
    -e DS_ENV="$ENV" -e DS_GIT="$GIT_MODE" \
    -e DS_GIT_HOST="$GIT_HOST" -e DS_GIT_PORT="${GIT_PORT:-8011}" \
    -e DS_INNER_USERS="$INNER" \
    "$NAME" "$@"
}

container_state() {
  "${docker_cmd[@]}" inspect "$NAME" --format '{{.State.Status}}' 2>/dev/null || true
}

# The published web client: the --publish value, else the container's
# live 5177 mapping (so smoke/status work standalone).
resolve_publish() {
  [ -n "$PUBLISH" ] && { echo "$PUBLISH"; return 0; }
  "${docker_cmd[@]}" port "$NAME" 5177/tcp 2>/dev/null \
    | sed -n 's/.*-> //p' | head -1
}

# ----------------------------------------------------------------------
# Preflight — a reachable daemon + the colima VM memory floor.
# ----------------------------------------------------------------------
preflight() {
  if [ -n "$CONTEXT" ]; then
    "${docker_cmd[@]}" context inspect "$CONTEXT" >/dev/null 2>&1 \
      || die "docker context '$CONTEXT' does not exist (docker context ls)"
  fi
  "${docker_cmd[@]}" info >/dev/null 2>&1 \
    || die "docker daemon unreachable${CONTEXT:+ on context '$CONTEXT'} — start it (e.g. colima start) first"
  preflight_vm
}

# The context's VM needs real headroom (uv sync + npm ci + uvicorn +
# vite). Under 4 GiB print the resize command — warning, not fatal.
preflight_vm() {
  command -v colima >/dev/null 2>&1 || return 0
  local ctx profile mem
  ctx="$("${docker_cmd[@]}" context show 2>/dev/null || true)"
  case "$ctx" in
    colima)      profile="default" ;;
    colima-*)    profile="${ctx#colima-}" ;;
    *)           return 0 ;;
  esac
  mem="$(colima list --json 2>/dev/null \
    | { jq -r --arg p "$profile" '.[] | select(.name==$p) | .memory' 2>/dev/null || true; })"
  [ -n "$mem" ] || return 0
  if [ "$mem" -lt "$MIN_VM_MEM" ]; then
    warn "colima profile '$profile' has $((mem / 1024 / 1024 / 1024)) GiB — the testbed wants >= 4"
    warn "resize: colima stop -p $profile && colima start -p $profile --cpu 4 --memory 8 --disk 60"
  fi
}

wait_health() {
  local i
  for i in $(seq 1 240); do
    if dexec curl -sf --max-time 2 http://127.0.0.1:8766/health >/dev/null 2>&1; then
      echo "docker-single: director healthy (env $ENV, http://$(resolve_publish)/)"
      return 0
    fi
    [ "$((i % 20))" = 0 ] && echo "docker-single: waiting for director /health (${i}s)..."
    sleep 1
  done
  warn "director /health never answered — logs: $0 logs · status: $0 status"
  return 1
}

lane_var() {
  dexec bash -c \
    ". /root/.config/blue-secretary/docker-single.env 2>/dev/null; echo \"\${$1:-}\""
}

# ----------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------
cmd_build() {
  "${docker_cmd[@]}" build -t "$IMAGE" -f "$DS_DIR/Dockerfile" "$DS_DIR"
}

cmd_up() {
  preflight
  local state
  state="$(container_state)"
  case "$state" in
    "")        ;;
    running)   die "container already running — use reload (in place), reset (fresh), or down" ;;
    *)         die "container exists ($state) — use reset or: docker rm $NAME" ;;
  esac
  [ -n "$PUBLISH" ] || die "--publish HOST:PORT required (the host-side web client publication)"
  "${docker_cmd[@]}" image inspect "$IMAGE" >/dev/null 2>&1 || cmd_build

  local run_args=(run -d --init --name "$NAME" --hostname "ds-$ENV"
    -v "$ROOT:/src"
    -p "$PUBLISH:5177"
    -e BLUE_WEB_CLIENT_BIND=0.0.0.0)
  local v
  for v in "${VOLUME_MAP[@]}"; do run_args+=(-v "$v"); done
  if [ -n "$SEED_CONFIG" ]; then
    run_args+=(-v "$SEED_CONFIG:/outer-config/agent_config.yaml:ro")
  fi
  if [ "$GIT_MODE" = shared ]; then
    run_args+=(--add-host host.docker.internal:host-gateway)
    if [ -n "$SSH_IDENTITY" ]; then
      run_args+=(-v "$SSH_IDENTITY:/outer-config/ssh_identity:ro")
    fi
  fi
  run_args+=("$IMAGE")
  "${docker_cmd[@]}" "${run_args[@]}" >/dev/null

  dexec bash /src/docker/docker-single/provision.sh
  if [ "$INNER" = multi ]; then
    dexec bash /src/docker/docker-single/provision-multi.sh
  fi
  dexec bash /src/docker/docker-single/launch.sh
  wait_health
}

cmd_smoke() {
  [ "$(container_state)" = running ] || die "no running container — 'up' first"
  echo "smoke: director /health"
  dexec curl -sf --max-time 10 http://127.0.0.1:8766/health | grep -q '"ok":true' \
    || die "director /health failed"
  local pub
  pub="$(resolve_publish)"
  [ -n "$pub" ] || die "no 5177 publication on $NAME"
  echo "smoke: web client answers on http://$pub/"
  curl -sf --max-time 10 "http://$pub/" | grep -q '<div id="app">' \
    || die "web client not answering on $pub"
  echo "smoke: echo turn"
  local marker reply
  marker="docker-single-smoke-$(date +%s)"
  dexec curl -sf --max-time 60 -X POST http://127.0.0.1:8766/conversations/new \
    -H 'content-type: application/json' -d '{}' >/dev/null \
    || die "conversation create failed"
  reply="$(dexec curl -sf --max-time 120 -X POST http://127.0.0.1:8766/chat \
    -H 'content-type: application/json' -d "{\"text\":\"$marker\"}")" \
    || die "chat turn failed"
  echo "$reply" | grep -q "$marker" \
    || die "echo turn reply missing marker: $reply"
  if [ "$(lane_var DOCKER_SINGLE_GIT)" = gitserver ]; then
    echo "smoke: in-container gitserver ssh banner on :${GIT_PORT:-8011}"
    dexec timeout 5 bash -c \
      "exec 3<>/dev/tcp/127.0.0.1/${GIT_PORT:-8011} && head -n1 <&3" \
      | grep -q '^SSH-' \
      || die "gitserver lane: no ssh banner on :${GIT_PORT:-8011}"
  fi
  echo "smoke: PASS — /health ok, web client answers, echo turn completed (reply echoed $marker)"
}

cmd_smoke_multi() {
  [ "$(container_state)" = running ] \
    || die "no running container — 'up --multi' first"
  cmd_smoke
  echo "smoke-multi: session uid attribution"
  local sec_user want uids
  sec_user="$(lane_var DOCKER_SINGLE_SEC_USER)"
  sec_user="${sec_user:-$ENV-secretary}"
  want="$(dexec id -u "$sec_user")" \
    || die "$sec_user missing — is this an --multi container?"
  # The shared echo-acp proc is long-lived, so it survives the turn.
  # Its spawn chain is `sudo -n -u <agent_user> <wrapper> echo-acp acp`:
  # drop the sudo parent (uid 0) and assert the spawned child's uid.
  uids="$(dexec bash -c \
    "ps -eo uid=,args= | grep '[e]cho-acp acp' | grep -v 'sudo -n' \
      | awk '{print \$1}' | sort -u")"
  [ -n "$uids" ] \
    || die "no echo-acp process found after the echo turn"
  [ "$uids" = "$want" ] \
    || die "echo session uid(s) [$uids] — expected $sec_user ($want) (multi lane not in effect?)"
  echo "smoke-multi: echo-acp runs as $sec_user (uid $want), not root"
  # -S env scopes the report to the env's declared env_services — a
  # bare -S also probes shared infra (stt/gitserver/android) that a
  # Linux testbed legitimately never runs.
  echo "smoke-multi: -S env report (expects all env services healthy)"
  dexec bash /src/docker/docker-single/launch.sh -S env \
    || die "-S env reported an unhealthy service"
  echo "smoke-multi: PASS — echo turn ran as $sec_user (uid $want), stack healthy"
}

cmd_reload() {
  [ "$(container_state)" = running ] || die "no running container — 'up' first"
  # In-place restart — the launcher's -r env rebuilds each service's
  # command (current ports/env/flags) inside its window. State persists.
  dexec bash /src/docker/docker-single/launch.sh -r env
  wait_health
}

cmd_reset() {
  preflight
  if [ -n "$(container_state)" ]; then
    dexec bash /src/docker/docker-single/launch.sh -k env 2>/dev/null || true
    "${docker_cmd[@]}" rm -f "$NAME" >/dev/null
  fi
  cmd_up
}

cmd_down() {
  preflight
  [ -n "$(container_state)" ] || { echo "docker-single: no container"; return 0; }
  dexec bash /src/docker/docker-single/launch.sh -k env 2>/dev/null || true
  "${docker_cmd[@]}" rm -f "$NAME" >/dev/null
  echo "docker-single: container removed (image + cache volumes kept; clean drops them)"
}

cmd_clean() {
  cmd_down
  "${docker_cmd[@]}" rmi "$IMAGE" >/dev/null 2>&1 || true
  local vols
  vols="$(volume_names | tr '\n' ' ')"
  # shellcheck disable=SC2086
  "${docker_cmd[@]}" volume rm -f $vols >/dev/null 2>&1 || true
  echo "docker-single: image + volumes removed ($vols)"
}

cmd_status() {
  local state pub
  state="$(container_state)"
  pub="$(resolve_publish)"
  echo "container: ${state:-absent}   image: $IMAGE   publish: ${pub:-none}"
  [ "$state" = running ] || return 0
  dexec bash /src/docker/docker-single/launch.sh -S "$@" || true
}

cmd_logs() {
  [ "$(container_state)" = running ] || die "no running container"
  # Daemon-backend window log: <session>-<stem>.log; the stem is the
  # window title minus its ':<env>' suffix (agent:leg → 'agent').
  local pat="bluebutton-$ENV-*.log"
  if [ $# -gt 0 ]; then
    pat="bluebutton-$ENV-${1%%:*}.log"
  fi
  dexec bash -c "tail -F /root/.cache/blue-secretary/logs/$pat"
}

case "$CMD" in
  build)   cmd_build ;;
  up)      cmd_up ;;
  smoke)   cmd_smoke ;;
  smoke-multi) cmd_smoke_multi ;;
  reload)  cmd_reload ;;
  reset)   cmd_reset ;;
  down)    cmd_down ;;
  clean)   cmd_clean ;;
  shell)   dexec_it bash -l ;;
  exec)    [ "${#CMDARGS[@]}" -gt 0 ] || die "exec needs a command"
           dexec "${CMDARGS[@]}" ;;
  status)  cmd_status "${CMDARGS[@]}" ;;
  logs)    cmd_logs "${CMDARGS[@]}" ;;
  *)       die "unknown command '$CMD' (see --help)" ;;
esac
