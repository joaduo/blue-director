#!/usr/bin/env bash
# provision.sh — in-container bootstrap for the docker-single stack.
# Runs as root inside the blue-ds-<env> container; idempotent —
# stack.sh runs it on every `up`/`reset` (named toolchain volumes make
# repeats cheap). The env name + lanes arrive as DS_ENV / DS_GIT /
# DS_GIT_PORT / DS_INNER_USERS (stack.sh's `docker exec -e`).
#
# Steps: run the real repo installer (uv sync, port-keeper tool,
# ~/.local/bin links, screen-stack lib, bsec init, blueclient npm ci),
# then seed the env — sandbox-shaped configs (echo ACP secretary, no
# voice/STT, file-mode keeper, no secrets — NO_AUTH opens the gates at
# launch), canonical port pins, and the configured git lane.
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/bin:$PATH"
SRC=/src
DS_ENV="${DS_ENV:-leg}"
DS_GIT="${DS_GIT:-gitserver}"
DS_GIT_PORT="${DS_GIT_PORT:-8011}"
DS_GIT_HOST="${DS_GIT_HOST:-127.0.0.1}"
CONF=/root/.config/blue-director
PKCONF=/root/.config/port-keeper
HOME_DIR="/root/.local/share/blue-director/$DS_ENV"

# git refuses the bind-mounted checkout otherwise (mount owner != root).
git config --global --add safe.directory /src 2>/dev/null || true

echo ">> repo install (scripts/install)"
"$SRC/scripts/install"

# -- seeded env ----------------------------------------------------------
# host-single shape: single-user configs, no isolated accounts, echo
# secretary agent, no voice/STT (Linux drops them anyway), file-mode
# keeper, no secrets (NO_AUTH env opens the gates at launch).
mkdir -p "$CONF" "$PKCONF" \
         "$HOME_DIR/.storage" "$HOME_DIR/plans" "$HOME_DIR/memory" "$HOME_DIR/temp"

# File mode = no server_url: this container's registry.yaml is
# authoritative (the pkeeper CLI works it directly, flock-guarded).
if [ ! -f "$PKCONF/port_keeper.yaml" ]; then
  cat > "$PKCONF/port_keeper.yaml" <<'YAML'
# docker-single — file-mode Port Keeper (registry.yaml local and
# authoritative; the in-container daemon serves the same file).
registry: /root/.config/port-keeper/registry.yaml
YAML
fi

cat > "$CONF/$DS_ENV.config.yaml" <<'YAML'
# docker-single — shared/voice config for the inner env. No voice
# service runs here; the keys keep accidental starts inert.
device: null
recordings_dir: .storage/recordings
stt:
  enabled: false             # no transcription path at all
tts:
  enabled: false             # never speak
YAML

cat > "$CONF/$DS_ENV.agent_config.yaml" <<YAML
# docker-single inner env — host-single (\`bsec init --single-user\`
# shape): no agent.secretary.user, no agent_users — secagent sessions
# spawn as the invoking uid. The secretary runs on the echo ACP test
# agent (deterministic verbatim replies; !sleep N holds a turn). This
# is the sandbox shape the outer env_mode: docker-single owns — the
# host-side config is only the seed; never put secrets in it.
agent:
  sessions:
    dir: .storage/conversations-v2
  secretary:
    backend: blue-agent
    agent: echo
    url: http://127.0.0.1:8771
    permission:
      mode: bypass
  runner:
    agents: [devin, claude]
    projects_paths: []

# The env's own service set (replaces the built-in \`env\` group): no
# voice satellite, no docker runtimes — the sandbox runs the
# director, its private blue-agent worker, the secagent (echo), and
# the vite web client.
env_services: [sec, dr, wk, web]
YAML

# Canonical port pins — the same numbers blauncher's defaults carry,
# so -S/-k work without -p. Pins bypass chunk allocation.
pins=(
  "$DS_ENV voice-server 8765"
  "$DS_ENV blue-director 8766"
  "$DS_ENV blue-agent 8767"
  "$DS_ENV blue-agent-secretary 8771"
  "$DS_ENV blue-web-client 5177"
  "$DS_ENV blue-sms-client 8791"
  "shared stt-server 8773"
)
# The in-container gitserver lane publishes its sshd under the shared
# blue-gitserver role so in-container probes resolve it like the host.
[ "$DS_GIT" = gitserver ] \
  && pins+=("shared blue-gitserver $DS_GIT_PORT")
for pin in "${pins[@]}"; do
  # shellcheck disable=SC2086
  pkeeper pin blue-director $pin >/dev/null || \
    { echo "pkeeper pin failed: $pin" >&2; exit 1; }
done

# -- git lane -------------------------------------------------------------
# gitserver — the in-container canonical store: plain sshd + the
#   git-serve forced command + the blue-gitserver-* verbs, as
#   container processes (no DinD). Clients are in-container too.
# shared — the host's shared store: clients reach it over
#   host.docker.internal:$DS_GIT_PORT with a mounted ssh identity.
# local — no store: canonical repos are plain paths under /root/src.
mkdir -p /etc/ssh/ssh_config.d
cat > /etc/ssh/ssh_config.d/blue-gitserver.conf <<'EOF'
# docker-single — the sandbox has no pre-seeded known_hosts and no
# secrets; trust the gitserver lane's sshd on first connect.
Host *
    StrictHostKeyChecking accept-new
EOF

case "$DS_GIT" in
  gitserver)
    bash "$SRC/docker/docker-single/provision-gitserver.sh" ;;
  shared)
    install -d -m 700 /root/.ssh
    if [ -f /outer-config/ssh_identity ]; then
      install -m 600 /outer-config/ssh_identity /root/.ssh/id_ed25519
    elif [ ! -f /root/.ssh/id_ed25519 ]; then
      ssh-keygen -q -t ed25519 -N '' -f /root/.ssh/id_ed25519
      echo ">> shared lane: no ssh identity mounted — generated a" \
           "fresh one (enroll it on the store: bsec gitserver grant)"
    fi
    ;;
  local) ;;
esac

# Lane state — launch.sh sources this on every invocation so reload,
# status and teardown keep the provisioned lane's --home + user-mode
# flag. provision-multi.sh rewrites it for the multi lane; lane-env.sh
# carries over keys provision doesn't own (setup-managed
# RELEASE_TS_PORT, operator extras).
"$SRC/docker/lane-env.sh" "$CONF/docker-single.env" \
  'DOCKER_SINGLE_ENV|DOCKER_SINGLE_MODE|DOCKER_SINGLE_HOME|DOCKER_SINGLE_SEC_USER|DOCKER_SINGLE_GIT|DOCKER_SINGLE_GIT_HOST|DOCKER_SINGLE_GIT_PORT' <<EOF
# docker-single lane state — written by provision*.sh, read by
# launch.sh so reload/status/teardown keep the provisioned lane.
# Keys provision doesn't own (e.g. RELEASE_TS_PORT) carry over.
DOCKER_SINGLE_ENV=$DS_ENV
DOCKER_SINGLE_MODE=single
DOCKER_SINGLE_HOME=$HOME_DIR
DOCKER_SINGLE_GIT=$DS_GIT
DOCKER_SINGLE_GIT_HOST=$DS_GIT_HOST
DOCKER_SINGLE_GIT_PORT=$DS_GIT_PORT
EOF
echo ">> seeded env '$DS_ENV' (file-mode keeper, canonical port pins, git=$DS_GIT)"
