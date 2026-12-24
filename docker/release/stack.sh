#!/usr/bin/env bash
# stack.sh — host-side orchestrator for the release image (the
# docker/release/ sibling of docker-single/stack.sh): build, run,
# smoke-gate and lifecycle for the distributable Blue Director image.
#
#   docker/release/stack.sh [opts] <command> [args]
#
#   --name NAME       container name            (default blue-director)
#   --image IMG       image ref                 (default blue-director:local)
#   --base-image REF  base image 'build' passes as the Dockerfile's
#                     BASE_IMAGE build-arg (env BASE_IMAGE; default:
#                     the Dockerfile's own ghcr.io …-base:latest)
#   --context NAME    docker context            (default: active)
#   --env NAME        inner env name            (default prod → BLUE_ENV)
#   --publish H:P     publish the web client    (default 127.0.0.1:8080:5177)
#   --dir DIR         one host dir mounted at /data — THE persistence
#                     flag: fresh dir = clean install, existing dir =
#                     full state reuse (vault, tailnet, repos, homes).
#                     Can't combine with the mount flags below.
#   --volume VOL      /data volume — named vol or host dir
#                     (default blue-director-data)
#   --inner-users M   single | multi            (BLUE_INNER_USERS)
#   --git MODE        gitserver | local         (BLUE_GIT; default gitserver)
#   --git-port H:P    also publish the store sshd (e.g. 2222:8011)
#   --seed FILE       multi-lane account seed, mounted at /seed/users.yaml
#   --no-volume       ephemeral run (no /data mount — state dies with rm)
#   --state-dir DIR   host base for home/git/homes binds
#                     (default ~/.local/share/blue-director,
#                      env BLUE_RELEASE_STATE_DIR)
#   --config-dir DIR  host base for config/ssh/etc-blue/tailscale binds
#                     — holds the vault + secrets, stays 0700
#                     (default ~/.config/blue-director,
#                      env BLUE_RELEASE_CONFIG_DIR)
#   --no-mounts       no host binds — everything on the /data volume
#                     (the classic all-in-volume layout)
#
#   build        docker build the release image
#   up           converge to the requested spec — absent → create +
#                boot; stopped with the same spec → docker start;
#                running or stopped with a different spec (image,
#                publish, mounts incl. --dir/--volume/--state-dir/
#                --config-dir, env flags) → rm + recreate on the SAME
#                image; running with the same spec → no-op. Never
#                rebuilds or pulls — the image is reused as-is; when
#                it is missing entirely it is pulled (registry ref) or
#                built (local ref)
#   update       the only command that touches the image: registry
#                ref → docker pull, local ref → build; then recreates
#                the container (down + up) and waits /health.
#                smoke stays manual
#   dev          like up, but the checkout is mounted at /opt/blue and
#                the toolchain dirs are named cache volumes — the env
#                runs the LIVE source (BLUE_DEV_SOURCE=1); state dirs
#                are throwaway unless --state-dir/--config-dir are given
#   dev-sync [S] blue-sync inside the dev container — stages
#                deps|web|tools|provision|all (default) or check
#   smoke        gate — /health, web client answers, REAL auth round
#                trip (vault client + Basic login + one echo turn),
#                setup --dry-run, secret set/get/del round-trip
#   setup        run the interactive blue-setup inside the container
#   reload       restart the env inside the container (state persists)
#   down         stop + rm the container (volume kept)
#   clean        down + remove the image + the volume
#   shell        interactive bash inside the container
#   exec CMD...  arbitrary command inside the container
#   status       container + inner -S report
#   logs [SVC]   docker logs, or tail the inner window log for SVC
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DS_DIR="$ROOT/docker/release"

NAME="blue-director"
IMAGE="blue-director:local"
BASE_IMAGE="${BASE_IMAGE:-}"
CONTEXT=""
ENV_NAME="prod"
PUBLISH="127.0.0.1:8080:5177"
VOLUME="blue-director-data"
INNER="single"
GIT_MODE="gitserver"
GIT_PUBLISH=""
SEED=""
NO_VOLUME=0
STATE_DIR="${BLUE_RELEASE_STATE_DIR:-$HOME/.local/share/blue-director}"
CONFIG_DIR="${BLUE_RELEASE_CONFIG_DIR:-$HOME/.config/blue-director}"
NO_MOUNTS=0
STATE_SET=0 CONFIG_SET=0 VOLUME_SET=0
DIR_MODE=0 MOUNT_FLAG_GIVEN=0

CMD=""
CMDARGS=()

die()  { echo "release: $*" >&2; exit 1; }
warn() { echo "release: $*" >&2; }

while [ $# -gt 0 ]; do
  case "$1" in
    --name)        NAME="${2:?}"; shift ;;
    --image)       IMAGE="${2:?}"; shift ;;
    --base-image)  BASE_IMAGE="${2:?--base-image needs an image ref}"; shift ;;
    --context)     CONTEXT="${2:?}"; shift ;;
    -e|--env)      ENV_NAME="${2:?}"; shift ;;
    --publish)     PUBLISH="${2:?}"; shift ;;
    --dir)         VOLUME="${2:?--dir needs a dir}"; VOLUME_SET=1
                   NO_MOUNTS=1; DIR_MODE=1; shift ;;
    --volume|-v)   VOLUME="${2:?}"; VOLUME_SET=1; MOUNT_FLAG_GIVEN=1; shift ;;
    --inner-users) INNER="${2:?--inner-users needs single|multi}"; shift ;;
    --multi)       INNER=multi ;;
    --git)         GIT_MODE="${2:?--git needs gitserver|local}"; shift ;;
    --git-port)    GIT_PUBLISH="${2:?--git-port needs HOST:PORT}"; shift ;;
    --seed)        SEED="${2:?--seed needs a file}"; shift ;;
    --no-volume)   NO_VOLUME=1; MOUNT_FLAG_GIVEN=1 ;;
    --state-dir)   STATE_DIR="${2:?--state-dir needs a dir}"; STATE_SET=1
                   MOUNT_FLAG_GIVEN=1; shift ;;
    --config-dir)  CONFIG_DIR="${2:?--config-dir needs a dir}"; CONFIG_SET=1
                   MOUNT_FLAG_GIVEN=1; shift ;;
    --no-mounts)   NO_MOUNTS=1; MOUNT_FLAG_GIVEN=1 ;;
    -h|--help)     sed -n '2,67p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    --)            shift; CMDARGS+=("$@"); break ;;
    -*)            case "$CMD" in
                     # arg-taking commands pass unknown dashes through
                     # (`exec blue-launch -r env`, `dev-sync --check`)
                     exec|dev-sync) CMDARGS+=("$1") ;;
                     *)             die "unknown option '$1'" ;;
                   esac ;;
    *)             if [ -z "$CMD" ]; then CMD="$1"; else CMDARGS+=("$1"); fi ;;
  esac
  shift
done
# --dir IS the mount decision — combining it with the split-mount
# plumbing would be ambiguous (two /data sources, or binds it asked
# not to have).
[ "$DIR_MODE" = 0 ] || [ "$MOUNT_FLAG_GIVEN" = 0 ] \
  || die "--dir can't combine with --volume/--no-volume/--state-dir/--config-dir/--no-mounts"
[ -n "$CMD" ] || { sed -n '2,67p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 1; }

docker_cmd=(docker)
[ -z "$CONTEXT" ] || docker_cmd=(docker --context "$CONTEXT")

dexec()    { "${docker_cmd[@]}" exec    "$NAME" "$@"; }
dexec_it() { "${docker_cmd[@]}" exec -it "$NAME" "$@"; }
# dexec_svc — run a command as the in-container service account. The
# service tree (director, sidecars, keeper daemon, launcher) runs as
# `blue`; state-mutating ops (vault writes, bsec project verbs) must
# run under it or files land root-owned. `docker exec -u` doesn't set
# HOME/USER/PATH — pass them explicitly.
dexec_svc() {
  "${docker_cmd[@]}" exec -u blue \
    -e HOME=/var/lib/blue -e USER=blue -e LOGNAME=blue \
    -e PATH=/var/lib/blue/.local/bin:/usr/local/bin:/usr/bin:/bin \
    "$NAME" "$@"
}

container_state() {
  "${docker_cmd[@]}" inspect "$NAME" --format '{{.State.Status}}' 2>/dev/null || true
}

resolve_publish() {
  # `docker port NAME 5177/tcp` prints either `5177/tcp -> h:p` or a
  # bare `h:p` depending on the daemon version — take the last field.
  "${docker_cmd[@]}" port "$NAME" 5177/tcp 2>/dev/null \
    | awk '{print $NF}' | head -1
}

wait_health() {
  local i limit="${1:-240}"
  for i in $(seq 1 "$limit"); do
    if dexec curl -sf --max-time 2 http://127.0.0.1:8766/health >/dev/null 2>&1; then
      echo "release: director healthy (env $ENV_NAME, http://$(resolve_publish)/)"
      return 0
    fi
    [ "$((i % 20))" = 0 ] && echo "release: waiting for director /health (${i}s)..."
    sleep 1
  done
  warn "director /health never answered — logs: $0 logs · exec: $0 exec bash"
  return 1
}

# ----------------------------------------------------------------------
cmd_build() {
  # Freeze the checkout identity into the image — .git never reaches
  # the context, so /version would otherwise report "unknown".
  local sha branch date dirty
  sha="$(git -C "$ROOT" rev-parse HEAD 2>/dev/null || true)"
  branch="$(git -C "$ROOT" symbolic-ref --short HEAD 2>/dev/null || true)"
  date="$(git -C "$ROOT" show -s --format=%cI HEAD 2>/dev/null || true)"
  dirty="0"; [ -n "$(git -C "$ROOT" status --porcelain 2>/dev/null)" ] && dirty=1
  "${docker_cmd[@]}" build -t "$IMAGE" -f "$DS_DIR/Dockerfile" \
    ${BASE_IMAGE:+--build-arg "BASE_IMAGE=$BASE_IMAGE"} \
    ${sha:+--build-arg "RELEASE_SHA=$sha"} \
    ${branch:+--build-arg "RELEASE_BRANCH=$branch"} \
    ${date:+--build-arg "RELEASE_DATE=$date"} \
    --build-arg "RELEASE_DIRTY=$dirty" \
    "$ROOT"
}

# build_mount_args — the /data volume + the durable-state host binds,
# shared by `up` and `dev`. Fills MOUNT_ARGS.
MOUNT_ARGS=()
build_mount_args() {
  MOUNT_ARGS=()
  if [ "$DIR_MODE" = 1 ]; then
    # --dir is a host bind, never a named volume: mkdir it here (a
    # fresh dir is a clean install) and pin it absolute — a relative
    # -v source would silently become a named volume.
    mkdir -p "$VOLUME"
    VOLUME="$(cd "$VOLUME" && pwd)"
  fi
  [ "$NO_VOLUME" = 1 ] || MOUNT_ARGS+=(-v "$VOLUME:/data")
  if [ "$NO_MOUNTS" = 0 ]; then
    # All durable user state lives on host binds — `docker rmi` + `rm`
    # loses nothing. /data/config holds the keeper vault + the ssh
    # identity + the tailscale node key: keep it owner-only (0700).
    mkdir -p "$STATE_DIR/home" "$STATE_DIR/git" "$STATE_DIR/homes" \
             "$CONFIG_DIR" "$CONFIG_DIR/ssh" "$CONFIG_DIR/etc-blue/sshd" \
             "$CONFIG_DIR/tailscale"
    # etc-blue must stay traversable by the in-container `git` account
    # (its sshd reads authorized_keys + keeps host keys under
    # etc-blue/sshd) even when the bind shows a foreign uid — 755 on
    # the pubkeys dir, 700 on the host-key subdir.
    chmod 700 "$STATE_DIR" "$CONFIG_DIR" "$CONFIG_DIR/ssh" \
              "$CONFIG_DIR/tailscale" "$CONFIG_DIR/etc-blue/sshd"
    chmod 755 "$CONFIG_DIR/etc-blue"
    MOUNT_ARGS+=(
      -v "$STATE_DIR/home:/data/home"
      -v "$STATE_DIR/git:/data/git"
      -v "$STATE_DIR/homes:/data/homes"
      -v "$CONFIG_DIR:/data/config"
      -v "$CONFIG_DIR/ssh:/data/ssh"
      -v "$CONFIG_DIR/etc-blue:/data/etc-blue"
      -v "$CONFIG_DIR/tailscale:/data/tailscale")
  fi
}

# dev_vol_prefix — volume namespace for a dev container. With the
# default name it is `blue-director-dev-*` (never shares the prod
# lane's `blue-director-data`); with a custom --name it is `<name>-*`.
dev_vol_prefix() {
  if [ "$NAME" = blue-director ]; then echo "$NAME-dev"; else echo "$NAME"; fi
}

# dev_volumes — named toolchain caches shadowing the mounted checkout's
# venvs/node_modules/dist, mirroring docker-single's VOLUME_MAP: a Linux
# toolchain never clobbers the host tree, and the caches survive `down`
# (clean drops them) so later dev boots are near-instant. $1 = prefix.
dev_volumes() {
  echo "$1-venv:/opt/blue/.venv"
  echo "$1-venv-pkeeper:/opt/blue/port-keeper/.venv"
  [ -d "$ROOT/blue-agent/.venv" ] \
    && echo "$1-venv-agent:/opt/blue/blue-agent/.venv"
  [ -d "$ROOT/echo-acp/.venv" ] \
    && echo "$1-venv-echo:/opt/blue/echo-acp/.venv"
  echo "$1-node-modules:/opt/blue/blueclient/node_modules"
  echo "$1-dist:/opt/blue/blueclient/dist"
  echo "$1-uvcache:/var/lib/blue/.cache/uv"
  echo "$1-npm:/var/lib/blue/.npm"
}

# is_registry_ref — a first /-component containing '.' or ':' (or
# 'localhost') is a registry host (ghcr.io/…, localhost:5000/…);
# anything else is a local ref ('blue-director:local') or a bare
# docker.io namespace the local build lane owns.
is_registry_ref() {
  local first="${1%%/*}"
  [ "$first" != "$1" ] \
    && { [[ "$first" == *.* ]] || [[ "$first" == *:* ]] \
         || [ "$first" = localhost ]; }
}

# spec_fingerprint — stable, length-independent identity of the
# effective run config, stored as the blue.release.spec label at
# `docker run` time and compared on `up`. Mounts, publishes, env flags
# and the image ref go in — never the image id, so `update` (pull or
# build) doesn't by itself drift the spec.
spec_fingerprint() {
  local conf="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    printf '%s' "$conf" | sha256sum | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    printf '%s' "$conf" | shasum -a 256 | awk '{print $1}'
  else
    printf '%s' "$conf" | openssl dgst -sha256 | awk '{print $NF}'
  fi
}

# ensure_image — `up` never rebuilds or pulls an image that exists;
# a missing one has to come from somewhere: pull a registry ref,
# build a local one.
ensure_image() {
  "${docker_cmd[@]}" image inspect "$IMAGE" >/dev/null 2>&1 && return 0
  if is_registry_ref "$IMAGE"; then
    echo "release: image $IMAGE not local — pulling"
    "${docker_cmd[@]}" pull "$IMAGE"
  else
    cmd_build
  fi
}

cmd_up() {
  "${docker_cmd[@]}" info >/dev/null 2>&1 \
    || die "docker daemon unreachable — start it first"

  local run_args=(run -d --init --name "$NAME" --hostname blue-director
    -p "$PUBLISH"
    -e "BLUE_ENV=$ENV_NAME"
    -e "BLUE_INNER_USERS=$INNER"
    -e "BLUE_GIT=$GIT_MODE")
  build_mount_args
  run_args+=("${MOUNT_ARGS[@]}")
  [ -z "$GIT_PUBLISH" ] || run_args+=(-p "$GIT_PUBLISH:8011")
  if [ -n "$SEED" ]; then
    [ -f "$SEED" ] || die "--seed not found: $SEED"
    run_args+=(-v "$SEED:/seed/users.yaml:ro" -e BLUE_USERS_SEED=/seed/users.yaml)
  fi

  # Fingerprint of the effective run config. Mounts and publishes are
  # frozen at `docker run` time — `docker start` can't change them —
  # so `up` converges: a stopped container with the same spec is
  # `docker start`ed, a running one with the same spec is a no-op, and
  # ANY existing container whose spec drifted (flags moved, or a
  # pre-label container) is rm + recreated on the same image. The
  # image itself is never rebuilt here — that's `update`; all durable
  # state lives on the mounts, so recreating loses nothing.
  local spec
  spec="$(spec_fingerprint \
    "$NAME|$IMAGE|$ENV_NAME|$INNER|$GIT_MODE|$GIT_PUBLISH|$PUBLISH|$SEED|${MOUNT_ARGS[*]}")"

  local state oldspec
  state="$(container_state)"
  case "$state" in
    "") ;;                                   # absent → create below
    paused)
      "${docker_cmd[@]}" unpause "$NAME" >/dev/null
      wait_health
      return 0 ;;
    running|exited|created)
      oldspec="$("${docker_cmd[@]}" inspect "$NAME" \
        --format '{{index .Config.Labels "blue.release.spec"}}' \
        2>/dev/null || true)"
      if [ "$oldspec" != "$spec" ]; then
        echo "release: container spec changed ($state) — rm + recreate" \
          "on the same image"
        cmd_down
      elif [ "$state" = running ]; then
        local pub
        pub="$(resolve_publish)"
        echo "release: $NAME already up with the requested spec" \
          "— nothing to do${pub:+ (http://$pub/)}"
        return 0
      else
        echo "release: reusing stopped container (same spec)"
        "${docker_cmd[@]}" start "$NAME" >/dev/null
        wait_health
        return 0
      fi ;;
    *)  # dead/restarting/removing — not `docker start`-able; recreate
      echo "release: container in state '$state' — rm + recreate"
      cmd_down ;;
  esac

  ensure_image
  "${docker_cmd[@]}" "${run_args[@]}" \
    -l "blue.release.spec=$spec" "$IMAGE" >/dev/null
  wait_health
}

# update — the only command that touches the image: registry refs
# pull, local refs rebuild. The container is then recreated on the
# fresh image with the requested spec (down + the up path) — mounts
# carry every byte of durable state, so recreate is cheap and safe.
cmd_update() {
  "${docker_cmd[@]}" info >/dev/null 2>&1 \
    || die "docker daemon unreachable — start it first"
  if is_registry_ref "$IMAGE"; then
    echo "release: pulling $IMAGE"
    "${docker_cmd[@]}" pull "$IMAGE"
  else
    cmd_build
  fi
  [ -z "$(container_state)" ] || cmd_down
  cmd_up
}

cmd_dev() {
  "${docker_cmd[@]}" info >/dev/null 2>&1 \
    || die "docker daemon unreachable — start it first"
  case "$(container_state)" in
    "")        ;;
    running)   die "container already running — dev-sync, reload, or down first" ;;
    *)         die "container exists ($(container_state)) — down or: docker rm $NAME" ;;
  esac
  "${docker_cmd[@]}" image inspect "$IMAGE" >/dev/null 2>&1 || cmd_build

  # Throwaway state by default — a dev workbench must not touch a real
  # deployment's dirs; --state-dir/--config-dir opt into persistence.
  if [ "$NO_MOUNTS" = 0 ]; then
    local tmpbase="${BLUE_DEV_TMP:-$HOME/.cache}"
    mkdir -p "$tmpbase"
    [ "$STATE_SET" = 1 ] \
      || STATE_DIR="$(mktemp -d "$tmpbase/release-dev-state.XXXXXX")"
    [ "$CONFIG_SET" = 1 ] \
      || CONFIG_DIR="$(mktemp -d "$tmpbase/release-dev-config.XXXXXX")"
  fi
  # A dev /data volume of its own — never shares the prod lane's.
  local vol_prefix
  vol_prefix="$(dev_vol_prefix)"
  { [ "$VOLUME_SET" = 1 ] || [ "$NO_VOLUME" = 1 ]; } \
    || VOLUME="$vol_prefix-data"

  local run_args=(run -d --init --name "$NAME" --hostname blue-director
    --entrypoint /opt/blue/docker/release/entrypoint.sh
    -p "$PUBLISH"
    -e "BLUE_ENV=$ENV_NAME"
    -e "BLUE_INNER_USERS=$INNER"
    -e "BLUE_GIT=$GIT_MODE"
    -e BLUE_DEV_SOURCE=1
    -v "$ROOT:/opt/blue")
  local v
  while IFS= read -r v; do run_args+=(-v "$v"); done \
    < <(dev_volumes "$vol_prefix")
  build_mount_args
  run_args+=("${MOUNT_ARGS[@]}")
  [ -z "$GIT_PUBLISH" ] || run_args+=(-p "$GIT_PUBLISH:8011")
  if [ -n "$SEED" ]; then
    [ -f "$SEED" ] || die "--seed not found: $SEED"
    run_args+=(-v "$SEED:/seed/users.yaml:ro" -e BLUE_USERS_SEED=/seed/users.yaml)
  fi
  run_args+=("$IMAGE")
  "${docker_cmd[@]}" "${run_args[@]}" >/dev/null
  echo "release: dev container — $ROOT mounted at /opt/blue"
  [ "$NO_MOUNTS" = 1 ] || \
    echo "release: throwaway state $STATE_DIR + $CONFIG_DIR (wipe freely)"
  echo "release: iterate with '$0 --name $NAME dev-sync <stage>' + 'exec blue-launch -r <svc>'"
  # First boot populates the toolchain volumes (uv sync + npm ci +
  # vite build inside the entrypoint) — allow real time for it.
  wait_health 900
}

cmd_dev_sync() {
  [ "$(container_state)" = running ] || die "no running container — 'dev' first"
  # By path, not PATH: in dev the mounted twin runs; on an image
  # predating blue-sync this still resolves (the checkout IS the mount).
  dexec bash /opt/blue/docker/release/sync.sh "${CMDARGS[@]:-all}"
}

cmd_smoke() {
  [ "$(container_state)" = running ] || die "no running container — 'up' first"
  echo "smoke: director /health"
  dexec curl -sf --max-time 10 http://127.0.0.1:8766/health | grep -q '"ok":true' \
    || die "director /health failed"

  echo "smoke: services run as the 'blue' service account"
  dexec bash -c '
    set -e
    pid=$(pgrep -f "bluedirector serve" | head -1)
    [ -n "$pid" ] || { echo "no director process" >&2; exit 1; }
    [ "$(stat -c %U "/proc/$pid")" = blue ]
    # Nothing in the service tree may be root — PID1 fixups aside.
    # (grep -vx $$ excludes this probe shell — its own cmdline holds
    # the pattern.)
    pgrep -u root -f \
      "bluedirector serve|blue_agent.cli serve|port-keeper serve|caddy run|tailscaled" \
      | grep -vx "$$" && exit 1 || true
  ' || die "director not running as the 'blue' service account"

  echo "smoke: sudoers drop-in reconciled with lane state"
  dexec bash -c '
    want=off
    for f in /var/lib/blue/.config/blue-director/release.env \
             /var/lib/blue/.config/blue-director/docker-single.env; do
      [ ! -f "$f" ] || . "$f"
    done
    [ "${RELEASE_SUDO:-off}" = on ] && want=on
    if [ "$want" = on ]; then
      [ -f /etc/sudoers.d/blue ]
    else
      [ ! -f /etc/sudoers.d/blue ]
    fi
  ' || die "sudoers drop-in does not match lane RELEASE_SUDO"

  local pub i
  pub="$(resolve_publish)"
  [ -n "$pub" ] || die "no 5177 publication on $NAME"
  echo "smoke: web client answers on http://$pub/"
  # The Caddy client window takes a moment to come up — the director's
  # /health lands first; give the web listener a bounded window.
  for i in $(seq 1 60); do
    curl -sf --max-time 5 "http://$pub/" 2>/dev/null | grep -q '<div id="app">' \
      && break
    [ "$i" = 60 ] && die "web client not answering on $pub"
    sleep 2
  done

  echo "smoke: vault round-trip (secret set/get/del on the shared mirror)"
  dexec_svc bash -c '
    set -e
    id="blue-director/shared/blue-agent"
    echo release-smoke-value | port-keeper secret set "$id" RELEASE_SMOKE >/dev/null
    [ "$(port-keeper secret get "$id" RELEASE_SMOKE)" = release-smoke-value ]
    port-keeper secret del "$id" RELEASE_SMOKE >/dev/null
  ' || die "secret round-trip failed"

  echo "smoke: agent user seeded — project add/rm round-trip"
  local canon=host
  [ "$GIT_MODE" = gitserver ] && canon=gitserver
  dexec_svc bash -c '
    set -e
    ! bsec project list --env '"$ENV_NAME"' | grep -q "no agent_users"
    [ -d /home/agent/projects ]
    bsec project add smoke-probe --env '"$ENV_NAME"' --canonical '"$canon"' >/dev/null
    bsec project list --env '"$ENV_NAME"' | grep -q "user=blue"
    bsec project rm smoke-probe --env '"$ENV_NAME"' >/dev/null
  ' || die "agent user / project round-trip failed"
  # Store/local residue cleanup needs the store owner or root.
  dexec rm -rf /data/git-local/smoke-probe /srv/git/smoke-probe.git \
    2>/dev/null || true

  echo "smoke: real auth — vault client + Basic login + one echo turn"
  # The release image runs REAL auth: mint a throwaway human client in
  # the vault (H1 = client-side sha256 hash), log in over Basic the
  # same way the web client does, then drive one full echo turn.
  dexec_svc bash -c '
    set -e
    h1=$(echo release-smoke-pass | port-keeper client hash smoke-tester)
    echo "$h1" | port-keeper client set smoke-tester >/dev/null
    echo "$h1"
  ' > /tmp/release-smoke-h1.$$ || die "client provisioning failed"
  local h1
  h1="$(tail -1 /tmp/release-smoke-h1.$$)"; rm -f /tmp/release-smoke-h1.$$
  dexec curl -sf --max-time 60 -u "smoke-tester:$h1" \
    -X POST http://127.0.0.1:8766/conversations/new \
    -H 'content-type: application/json' -d '{}' >/dev/null \
    || die "conversation create failed (auth rejected?)"
  local marker reply
  marker="release-smoke-$(date +%s)"
  reply="$(dexec curl -sf --max-time 120 -u "smoke-tester:$h1" \
    -X POST http://127.0.0.1:8766/chat \
    -H 'content-type: application/json' -d "{\"text\":\"$marker\"}")" \
    || die "chat turn failed"
  echo "$reply" | grep -q "$marker" \
    || die "echo turn reply missing marker: $reply"
  dexec_svc bash -c 'port-keeper client del smoke-tester >/dev/null 2>&1 || true'

  echo "smoke: blue-setup --dry-run"
  dexec blue-setup --dry-run </dev/null >/dev/null \
    || die "blue-setup --dry-run failed"

  if [ "$GIT_MODE" = gitserver ]; then
    echo "smoke: in-container gitserver ssh banner on :8011"
    dexec timeout 5 bash -c \
      "exec 3<>/dev/tcp/127.0.0.1/8011 && head -n1 <&3" \
      | grep -q '^SSH-' \
      || die "gitserver: no ssh banner on :8011"
  fi
  echo "smoke: PASS — /health ok, web client answers, vault round-trip ok,"
  echo "       Basic-auth echo turn completed (reply echoed $marker),"
  echo "       setup dry-run ok"
}

cmd_setup() {
  [ "$(container_state)" = running ] || die "no running container — 'up' first"
  # Feed the setup's closing URL screen the host-side publish port —
  # the container can't see the mapping on its own.
  local hp envargs=()
  hp="$(resolve_publish)"; hp="${hp##*:}"
  [ -z "$hp" ] || envargs=(-e "BLUE_SETUP_CLIENT_PORT=$hp")
  "${docker_cmd[@]}" exec -it ${envargs[@]+"${envargs[@]}"} \
    "$NAME" blue-setup
}

cmd_reload() {
  [ "$(container_state)" = running ] || die "no running container — 'up' first"
  dexec blue-launch -r env
  wait_health
}

cmd_down() {
  [ -n "$(container_state)" ] || { echo "release: no container"; return 0; }
  "${docker_cmd[@]}" rm -f "$NAME" >/dev/null
  echo "release: container removed (image + volume kept; clean drops them)"
}

cmd_clean() {
  cmd_down
  "${docker_cmd[@]}" rmi "$IMAGE" >/dev/null 2>&1 || true
  # A --dir path is a host dir, not a docker volume — never deleted here.
  { [ "$NO_VOLUME" = 1 ] || [ "$DIR_MODE" = 1 ]; } || \
    "${docker_cmd[@]}" volume rm -f "$VOLUME" >/dev/null 2>&1 || true
  "${docker_cmd[@]}" volume rm -f "$(dev_vol_prefix)-data" >/dev/null 2>&1 || true
  local dvols
  dvols="$("${docker_cmd[@]}" volume ls -q --filter "name=$(dev_vol_prefix)-" 2>/dev/null || true)"
  # shellcheck disable=SC2086
  [ -z "$dvols" ] || "${docker_cmd[@]}" volume rm -f $dvols >/dev/null 2>&1 || true
  echo "release: image + volume removed"
  if [ "$DIR_MODE" = 1 ]; then
    echo "release: host dir kept — $VOLUME (delete by hand to wipe)"
  elif [ "$NO_MOUNTS" = 0 ]; then
    echo "release: host state kept — $STATE_DIR, $CONFIG_DIR (delete by hand to wipe)"
  fi
}

cmd_status() {
  local state pub
  state="$(container_state)"
  pub="$(resolve_publish)"
  echo "container: ${state:-absent}   image: $IMAGE   publish: ${pub:-none}"
  if [ "$DIR_MODE" = 1 ]; then
    echo "mounts: dir=$VOLUME (all-in-/data)"
  elif [ "$NO_MOUNTS" = 0 ]; then
    echo "mounts: state=$STATE_DIR config=$CONFIG_DIR"
  fi
  [ "$state" = running ] || return 0
  dexec blue-launch -S || true
}

cmd_logs() {
  if [ $# -gt 0 ]; then
    dexec bash -c "tail -F /data/logs/bluebutton-$ENV_NAME-${1%%:*}.log"
  else
    "${docker_cmd[@]}" logs -f "$NAME"
  fi
}

case "$CMD" in
  build)   cmd_build ;;
  up)      cmd_up ;;
  update)  cmd_update ;;
  dev)     cmd_dev ;;
  dev-sync) cmd_dev_sync ;;
  smoke)   cmd_smoke ;;
  setup)   cmd_setup ;;
  reload)  cmd_reload ;;
  down)    cmd_down ;;
  clean)   cmd_clean ;;
  shell)   dexec_it bash -l ;;
  exec)    [ "${#CMDARGS[@]}" -gt 0 ] || die "exec needs a command"
           dexec "${CMDARGS[@]}" ;;
  status)  cmd_status ;;
  logs)    cmd_logs "${CMDARGS[@]}" ;;
  *)       die "unknown command '$CMD' (see --help)" ;;
esac
