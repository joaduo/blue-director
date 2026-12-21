#!/usr/bin/env bash
# release-e2e.sh — MANUAL end-to-end harness for the release image
# (docker/release/): boots a throwaway container on mktemp state/config
# dirs, then proves the deployment end-to-end through real HTTP turns —
# auth, the secretary tool surface, project creation, dispatch, the
# gitserver ssh lane, and restart resilience. Never wired into CI or
# `stack.sh smoke` — it is the deep gate agents run by hand when they
# touch release/deploy code. See docs/operations/release-image.md.
#
#   scripts/e2e/release-e2e.sh [opts] fast   # zero credentials — the
#                                          # echo backend driven through
#                                          # __cmd: secretary-tool calls
#   scripts/e2e/release-e2e.sh [opts] live   # real credentials — a real
#                                          # secretary agent creates +
#                                          # dispatches (slow)
#
#   --name NAME      container name   (default blue-rel-e2e-<lane>)
#   --image IMG      image ref        (default blue-director:local)
#   --context NAME   docker context   (default: active)
#   --env NAME       inner env        (default release-e2e — 'e2e' is
#                    reserved: the launcher rewrites it to dev_e2e)
#   --dev            boot via `stack.sh dev` instead of `up` — the
#                    checkout mounts at /opt/blue and the env runs the
#                    LIVE source (toolchain cache volumes keep it fast)
#   --keep           keep the container + temp state dirs on exit
#                    (debugging — print their paths, skip teardown)
#
# Credentials (live lane only): DEVIN_API_KEY is required;
# GROQ_API_KEY, GITHUB_TOKEN_DIRECTOR and GH_TOKEN_SECRETARY are
# optional (destination-scoped entry-point names — they map onto the
# GITHUB_TOKEN / GH_TOKEN keeper slots). Read from the environment, or
# from a gitignored .env.release-e2e at the repo root (KEY=value lines
# — never committed).
#
# Temp dirs live under ${BLUE_RELEASE_E2E_TMP:-$HOME/.cache} — NOT
# /tmp: bind-mount sources resolve on the docker DAEMON's filesystem,
# and /tmp is not host-shared on Docker Desktop / colima (the VM
# would silently autocreate its own empty dirs, and stale state would
# leak between runs).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
STACK="$ROOT/docker/release/stack.sh"

LANE=""
NAME=""
IMAGE="blue-director:local"
CONTEXT=""
ENV_NAME="release-e2e"
KEEP=0
DEV=0

die()  { echo "release-e2e: $*" >&2; exit 1; }
warn() { echo "release-e2e: $*" >&2; }
say()  { echo "release-e2e: $*"; }
step() { echo; echo "== $* =="; }

while [ $# -gt 0 ]; do
  case "$1" in
    --name)    NAME="${2:?}"; shift ;;
    --image)   IMAGE="${2:?}"; shift ;;
    --context) CONTEXT="${2:?}"; shift ;;
    --env)     ENV_NAME="${2:?}"; shift ;;
    --dev)     DEV=1 ;;
    --keep)    KEEP=1 ;;
    -h|--help) sed -n '2,27p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    fast|live) [ -z "$LANE" ] || die "two lanes given"; LANE="$1" ;;
    *)         die "unknown option '$1'" ;;
  esac
  shift
done
[ -n "$LANE" ] || die "a lane is required: fast | live"
NAME="${NAME:-blue-rel-e2e-$LANE}"
ENV_FILE="$ROOT/.env.release-e2e"

docker_cmd=(docker)
[ -z "$CONTEXT" ] || docker_cmd=(docker --context "$CONTEXT")

# Container-side exec. `-i` because several call sites feed heredocs /
# piped input; E2E_AUTH is exported so `chat` needs no credential args.
dexec() {
  "${docker_cmd[@]}" exec -i ${E2E_AUTH:+-e "E2E_AUTH=$E2E_AUTH"} \
    "$NAME" "$@"
}
# dexec_svc — same, but as the in-container service account: the whole
# service tree runs as `blue`, so state-mutating ops (vault writes,
# git ops on blue-owned checkouts) run under it or files land
# root-owned / git's dubious-ownership guard trips. `docker exec -u`
# doesn't set HOME/USER/PATH — pass them explicitly.
dexec_svc() {
  "${docker_cmd[@]}" exec -i -u blue \
    -e HOME=/var/lib/blue -e USER=blue -e LOGNAME=blue \
    -e PATH=/var/lib/blue/.local/bin:/usr/local/bin:/usr/bin:/bin \
    ${E2E_AUTH:+-e "E2E_AUTH=$E2E_AUTH"} \
    "$NAME" "$@"
}

container_state() {
  "${docker_cmd[@]}" inspect "$NAME" --format '{{.State.Status}}' 2>/dev/null || true
}

STATE_DIR="" CONFIG_DIR="" E2E_AUTH=""

cleanup() {
  local rc=$?
  if [ "$KEEP" = 1 ]; then
    warn "--keep: container '$NAME' + state kept"
    warn "  state  $STATE_DIR"
    warn "  config $CONFIG_DIR"
    warn "  down:  $STACK --name $NAME --state-dir $STATE_DIR --config-dir $CONFIG_DIR down"
  else
    if [ -n "$(container_state)" ]; then
      "$STACK" --name "$NAME" ${CONTEXT:+--context "$CONTEXT"} \
        --env "$ENV_NAME" --state-dir "$STATE_DIR" \
        --config-dir "$CONFIG_DIR" --no-volume down >/dev/null 2>&1 || true
    fi
    [ -z "$STATE_DIR" ]  || rm -rf "$STATE_DIR"
    [ -z "$CONFIG_DIR" ] || rm -rf "$CONFIG_DIR"
  fi
  exit "$rc"
}
trap cleanup EXIT

# ---------------------------------------------------------------------
# Boot + auth — shared by both lanes.
# ---------------------------------------------------------------------
boot() {
  "${docker_cmd[@]}" info >/dev/null 2>&1 \
    || die "docker daemon unreachable — start it first"
  [ -z "$(container_state)" ] \
    || die "container '$NAME' already exists — docker rm -f $NAME, or --name/--keep"

  local tmpbase="${BLUE_RELEASE_E2E_TMP:-$HOME/.cache}"
  mkdir -p "$tmpbase"
  STATE_DIR="$(mktemp -d "$tmpbase/release-e2e-state.XXXXXX")"
  CONFIG_DIR="$(mktemp -d "$tmpbase/release-e2e-config.XXXXXX")"
  chmod 700 "$STATE_DIR" "$CONFIG_DIR"

  say "booting $NAME (image $IMAGE, env $ENV_NAME)"
  say "  state  $STATE_DIR"
  say "  config $CONFIG_DIR"
  # --no-volume + mktemp state/config binds: the vault, env home and
  # store live in the two throwaway dirs — `down` + rm leaves nothing.
  # The web client publishes on an ephemeral host port (5177 must be
  # bound; the runner asserts it via the resolved mapping). --dev boots
  # `stack.sh dev`: the live checkout mounts at /opt/blue.
  local boot_cmd=up
  [ "$DEV" = 1 ] && boot_cmd=dev
  "$STACK" --name "$NAME" ${CONTEXT:+--context "$CONTEXT"} \
    --env "$ENV_NAME" --image "$IMAGE" \
    --state-dir "$STATE_DIR" --config-dir "$CONFIG_DIR" \
    --no-volume --publish 127.0.0.1:0:5177 "$boot_cmd"

  say "waiting for the full env (secagent + sidecar + client)"
  wait_services

  say "enrolling throwaway web-login client"
  E2E_AUTH="$(dexec_svc bash -c '
    set -e
    h1=$(echo release-e2e-pass | port-keeper client hash release-e2e)
    echo "$h1" | port-keeper client set release-e2e >/dev/null
    echo "release-e2e:$h1"
  ' | tail -1)" || die "client enrollment failed"
  [ -n "$E2E_AUTH" ] || die "client enrollment produced no credential"

  say "creating the conversation"
  dexec curl -sf --max-time 60 -u "$E2E_AUTH" \
    -X POST http://127.0.0.1:8766/conversations/new \
    -H 'content-type: application/json' -d '{}' >/dev/null \
    || die "conversation create failed (auth rejected?)"
}

wait_health() {
  local i
  for i in $(seq 1 300); do
    if dexec curl -sf --max-time 2 http://127.0.0.1:8766/health \
        >/dev/null 2>&1; then
      say "director healthy again (${i}s)"
      return 0
    fi
    sleep 1
  done
  die "director /health never came back — docker logs $NAME"
}

# chat TEXT — one /chat turn on the active conversation; prints the
# reply field verbatim (a tool JSON dump for __cmd: prompts), or the
# raw body when it isn't JSON (500 pages).
chat() {
  dexec bash -s -- "$1" <<'EOS'
    set -e
    payload="$(jq -nc --arg t "$1" '{text:$t}')"
    body="$(curl -sS --max-time 900 -u "$E2E_AUTH" \
      -X POST http://127.0.0.1:8766/chat \
      -H 'content-type: application/json' -d "$payload")"
    printf '%s' "$body" | jq -r '.reply // .' 2>/dev/null \
      || printf '%s' "$body"
EOS
}

# wait_services — every declared env service healthy (-S env probes
# ports + health endpoints; the bare /health gate covers the director
# only).
wait_services() {
  local i
  for i in $(seq 1 120); do
    dexec blue-launch -S env >/dev/null 2>&1 && return 0
    sleep 2
  done
  die "env services never came up — docker logs $NAME"
}

# jget JSON EXPR — jq inside the container (jq is baked into the
# image; the host is not assumed to have it).
jget() { printf '%s' "$1" | dexec jq -r "$2"; }

contains() {
  grep -q -- "$1" <<<"$2" \
    || die "reply missing '$1': $(head -c 400 <<<"$2")"
}

no_error() {
  ! grep -q '"error"' <<<"$1" \
    || die "tool call failed: $(head -c 600 <<<"$1")"
}

# tools ARGS... — the secretary tools client, run directly (live-lane
# assertions; the env home holds the script + .service-token). Runs as
# the service account — the env home + token file are blue-owned.
TOOLS=/data/home/$ENV_NAME/scripts/secretary-tools
tools() { dexec_svc "$TOOLS" "$@"; }

# ---------------------------------------------------------------------
# fast lane — zero credentials; echo secretary + __cmd: tool calls.
# ---------------------------------------------------------------------
lane_fast() {
  step "tool surface end-to-end (agent_backend, list_projects)"
  local reply
  reply="$(chat '__cmd:agent_backend')"
  contains '"supported"' "$reply"
  reply="$(chat '__cmd:list_projects')"
  contains '"projects"' "$reply"
  say "tool surface reachable"

  step "setup baseline (blue-setup --check, zero credentials)"
  dexec blue-setup --check || die "blue-setup --check failed"

  step "project_create release-e2e (canonical gitserver remote)"
  # github defaults ON for minting — no identity exists in the
  # zero-credential lane, so mint the gitserver-store remote only.
  reply="$(chat '__cmd:project_create {"name":"release-e2e","github":false}')"
  no_error "$reply"
  # ConfigWatcher hot-reloads agent_config.yaml asynchronously —
  # poll until the registration lands in the running server.
  local i
  for i in $(seq 1 30); do
    reply="$(chat '__cmd:list_projects')"
    grep -q 'release-e2e' <<<"$reply" && break
    [ "$i" = 30 ] && die "project never appeared in list_projects: $reply"
    sleep 1
  done
  say "project registered"

  step "plan draft + dispatch_plan (agent: echo)"
  reply="$(chat '__cmd:create_plan_draft {"title":"release e2e probe","body":"Reply with the single word ok.","project":"release-e2e"}')"
  no_error "$reply"
  local plan_path
  plan_path="$(jget "$reply" '.path')"
  [ -n "$plan_path" ] || die "create_plan_draft returned no path: $reply"
  reply="$(chat "__cmd:dispatch_plan {\"plan_path\":\"$plan_path\",\"agent\":\"echo\"}")"
  no_error "$reply"
  contains '"dispatch_id"' "$reply"
  say "dispatched — polling agent_sessions"

  local i state
  for i in $(seq 1 90); do
    reply="$(chat '__cmd:agent_sessions {"project":"release-e2e"}')"
    state="$(jget "$reply" '.sessions[0].state // "none"')"
    case "$state" in
      idle)        break ;;
      error|interrupted)
        die "worker session ended in '$state': $(head -c 400 <<<"$reply")" ;;
    esac
    [ "$i" = 90 ] && die "worker never finished (state '$state')"
    sleep 2
  done
  say "worker turn completed (state idle, ${i}x2s)"

  step "checkout landed on the persistent agent path"
  dexec_svc test -d /home/agent/projects/release-e2e \
    || die "no checkout at /home/agent/projects/release-e2e"
  dexec_svc git -C /home/agent/projects/release-e2e rev-parse --git-dir \
    >/dev/null || die "checkout is not a git repo"
  say "checkout ok"

  step "gitserver ssh lane — ls-remote + clone"
  local git_port
  git_port="$(dexec_svc bash -c \
    '. /var/lib/blue/.config/blue-director/release.env 2>/dev/null; echo "${RELEASE_GIT_PORT:-8011}"' \
    | tail -1)"
  dexec_svc git ls-remote "ssh://git@127.0.0.1:$git_port/release-e2e.git" \
    >/dev/null || die "git ls-remote over ssh failed (enrollment lane broken?)"
  dexec_svc rm -rf /tmp/release-e2e-clone
  dexec_svc git clone -q "ssh://git@127.0.0.1:$git_port/release-e2e.git" \
    /tmp/release-e2e-clone \
    || die "git clone over ssh failed"
  say "ssh clone ok (ssh://git@127.0.0.1:$git_port/release-e2e.git)"

  step "sudo toggle — enable via blue-setup, verified as blue"
  # The documented path: root-invoked blue-setup drops to the service
  # account for the step (lane-key write), then the root wrapper
  # installs the validated drop-in on exit.
  printf 'on\n' | dexec blue-setup --only sudo \
    || die "blue-setup --only sudo (on) failed"
  dexec test -f /etc/sudoers.d/blue \
    || die "sudoers drop-in not installed after toggle"
  dexec bash -c \
    '[ "$(stat -c %U:%G:%a /etc/sudoers.d/blue)" = root:root:440 ]' \
    || die "sudoers drop-in has wrong ownership/mode"
  dexec_svc sudo -n true \
    || die "service account cannot sudo after enabling"

  step "restart resilience — docker restart → /health → blue-launch -r"
  "${docker_cmd[@]}" restart "$NAME" >/dev/null
  wait_health
  # Regression: stale daemon pidfiles in ~/.cache once made -r refuse
  # with "another user's service" after a container restart. The web
  # client re-bundles on start — give the env time before asserting.
  wait_services
  dexec blue-launch -S env \
    || die "post-restart -S env reports unhealthy services"
  dexec blue-launch -r env \
    || die "post-restart 'blue-launch -r env' failed (stale-pidfile regression?)"
  wait_health
  wait_services
  reply="$(chat 'release-e2e-after-restart')"
  contains 'release-e2e-after-restart' "$reply"
  say "post-restart echo turn ok"

  step "sudo persisted across restart — then disable"
  dexec test -f /etc/sudoers.d/blue \
    || die "sudoers drop-in lost across docker restart"
  dexec_svc sudo -n true \
    || die "service-account sudo lost across docker restart"
  printf 'off\n' | dexec blue-setup --only sudo \
    || die "blue-setup --only sudo (off) failed"
  dexec test ! -f /etc/sudoers.d/blue \
    || die "sudoers drop-in not removed after disabling"
  dexec_svc bash -c '! sudo -n true 2>/dev/null' \
    || die "service account can still sudo after disabling"

  step "final blue-setup --check + -S env"
  dexec blue-setup --check || die "final --check failed"
  dexec blue-launch -S env || die "final -S env failed"

  say "fast: PASS — auth, tools, project_create, echo dispatch,"
  say "       ssh clone, docker restart + reload all green"
}

# ---------------------------------------------------------------------
# live lane — real credentials; natural-language secretary + worker.
# ---------------------------------------------------------------------
lane_live() {
  [ -f "$ENV_FILE" ] && { set -a; . "$ENV_FILE"; set +a; }
  [ -n "${DEVIN_API_KEY:-}" ] \
    || die "live needs DEVIN_API_KEY (env or $ENV_FILE)"

  step "seeding credentials (blue-setup --only devin,groq,github)"
  # Destination-scoped entry-point names win; the legacy names still
  # resolve so existing .env.release-e2e files keep working.
  local gh_director="${GITHUB_TOKEN_DIRECTOR:-${GITHUB_TOKEN:-}}"
  local gh_secretary="${GH_TOKEN_SECRETARY:-${GH_TOKEN:-}}"
  printf '%s\n%s\n%s\n%s\n' \
    "$DEVIN_API_KEY" "${GROQ_API_KEY:-}" "$gh_director" "$gh_secretary" \
    | dexec blue-setup --only devin,groq,github \
    || die "blue-setup credential seeding failed"

  step "switching the secretary agent to devin"
  printf 'devin\n' | dexec blue-setup --only agent \
    || die "agent switch failed"
  # Non-interactive setup only notes the sidecar bounce — do it:
  # the fresh vault creds reach the ACP backends at sidecar boot.
  dexec blue-launch -r sec,wk || die "sidecar restart failed"
  wait_health

  step "blue-setup --check (seeded slots)"
  dexec blue-setup --check || die "--check failed after seeding"

  say "recreating the conversation on the devin agent"
  dexec curl -sf --max-time 60 -u "$E2E_AUTH" \
    -X POST http://127.0.0.1:8766/conversations/new \
    -H 'content-type: application/json' -d '{}' >/dev/null \
    || die "conversation create failed"

  step "live turn: create a project"
  local reply i state
  reply="$(chat 'Please create a new project called release-e2e-live.')"
  say "secretary: $(head -c 200 <<<"$reply")"
  tools list_projects | grep -q 'release-e2e-live' \
    || die "release-e2e-live never registered (secretary reply above)"

  step "live turn: dispatch a trivial plan"
  reply="$(chat 'Draft a tiny plan for release-e2e-live that adds a line to the README saying hello, then dispatch it.')"
  say "secretary: $(head -c 200 <<<"$reply")"
  for i in $(seq 1 150); do
    state="$(tools agent_sessions --arg project=release-e2e-live \
      | dexec jq -r '.sessions[0].state // "none"')"
    case "$state" in
      idle)        break ;;
      error|interrupted)
        die "worker session ended in '$state'" ;;
    esac
    [ "$i" = 150 ] && die "worker never finished (state '$state')"
    sleep 4
  done
  say "worker turn completed (state idle)"

  step "verification (project_status, --check)"
  tools project_status --arg project=release-e2e-live | head -20
  dexec blue-setup --check || die "final --check failed"
  dexec blue-launch -S env || die "final -S env failed"

  say "live: PASS — real secretary created + dispatched on"
  say "       release-e2e-live; worker completed"
}

# ---------------------------------------------------------------------
case "$LANE" in
  fast) boot; lane_fast ;;
  live) boot; lane_live ;;
esac
