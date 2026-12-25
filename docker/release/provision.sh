#!/usr/bin/env bash
# provision.sh — in-container bootstrap for the release image. Runs as
# ROOT inside the container on every boot (idempotent — env configs and
# the vault are seeded once, state on /data is never clobbered); the
# entrypoint drops to the service account only AFTER this returns.
#
# Unlike docker-single/provision.sh this seeds a PRODUCTION env: real
# PortKeeper auth (master key minted into port_keeper.yaml so the
# launcher can mint service identities), no NO_AUTH anywhere, the
# secretary defaults to the echo ACP agent until `blue-setup` switches
# it, and the gitserver lane gets a `secretary-home` canonical repo
# seeded from home-skel/.
#
# Account model: the infra service tree (launcher, director, sidecars,
# secagent, keeper daemon, Caddy, tailscaled) runs as $SVC_USER
# (default `blue`, home /var/lib/blue); the store sshd + bare repos
# run as `git`. Root only does the provisioning below + PID1 fixups —
# every file a service must write lands on the service-owned /data
# subtrees (the early chown also migrates volumes that predate the
# non-root image; the late chown hands off files root seeded).
#
# Knobs (env, persisted into /data/config/blue-director/release.env):
#   BLUE_ENV           env name                       (default prod)
#   BLUE_INNER_USERS   single|multi                   (default single)
#   BLUE_GIT           gitserver|local                (default gitserver)
#   BLUE_GIT_PORT      in-container store sshd port   (default 8011)
#   BLUE_USERS_SEED    multi lane: seed yaml path     (default
#                      docker/release/users.yaml)
#   BLUE_SVC_USER      infra service account          (default blue)
set -euo pipefail

# Dev mode (BLUE_DEV_SOURCE=1 — `stack.sh dev`): re-exec the mounted
# twin so orchestration edits apply without an image rebuild.
if [ "${BLUE_DEV_SOURCE:-}" = 1 ]; then
  _dev="/opt/blue/docker/release/provision.sh"
  [ "$(readlink -f "${BASH_SOURCE[0]}")" = "$_dev" ] || exec bash "$_dev" "$@"
fi

export PATH="/usr/local/bin:$PATH"
# bsec derives CALLER from $USER/$LOGNAME — entrypoint/`docker exec`
# contexts don't always set them.
export USER="${USER:-root}" LOGNAME="${LOGNAME:-root}"
SRC=/opt/blue
ENV_NAME="${BLUE_ENV:-prod}"
INNER="${BLUE_INNER_USERS:-single}"
GIT_MODE="${BLUE_GIT:-gitserver}"
GIT_PORT="${BLUE_GIT_PORT:-8011}"
GIT_HOST=127.0.0.1
SVC_USER="${BLUE_SVC_USER:-blue}"
SVC_HOME="$(getent passwd "$SVC_USER" | cut -d: -f6)"
[ -n "$SVC_HOME" ] || { echo "provision: no such user '$SVC_USER'" >&2; exit 1; }
CONF="$SVC_HOME/.config/blue-director"
PKCONF="$SVC_HOME/.config/port-keeper"
HOME_DIR="$SVC_HOME/.local/share/blue-director/$ENV_NAME"
GROUP=blue-director

warn() { echo "release-provision: $*" >&2; }

[ "$(id -u)" = 0 ] \
  || { echo "provision: must run as root (the entrypoint drops" >&2
       echo "  privileges only after provisioning)" >&2; exit 1; }

# The reused docker-single machinery (provision-gitserver.sh,
# provision-multi.sh) is hardcoded to the sandbox's /src checkout
# mount — the release bake lives at /opt/blue; bridge the path once.
ln -sfn "$SRC" /src

mkdir -p /data/{config,home,ssh,git,etc-blue/sshd,tailscale,homes,logs}
mkdir -p "$CONF" "$PKCONF" \
         "$HOME_DIR/.storage" "$HOME_DIR/plans" "$HOME_DIR/memory" \
         "$HOME_DIR/temp"

# /data ownership — a fresh named volume inherits the image layout;
# a volume that outlived a pre-nonroot image (or a host bind owned by
# a foreign uid, e.g. a `blue --dir` single data dir) arrives
# root/foreign-owned and the service account can't reclaim it — root
# does it here, on every boot. /data itself is re-owned too so the
# service account can traverse a foreign-uid bind. Mounts a chown
# can't reach are tolerated (virtiofs mounts are writable by any uid
# anyway; a real foreign-uid bind is a documented deploy shape).
own() { chown "$@" 2>/dev/null || warn "chown $* failed (foreign bind mount?)"; }
mod() { chmod "$@" 2>/dev/null || warn "chmod $* failed (foreign bind mount?)"; }
own "$SVC_USER:$SVC_USER" /data
own -R "$SVC_USER:$SVC_USER" /data/config /data/home /data/logs \
     /data/tailscale /data/ssh
# Vault + ssh identity + tailscale node key stay owner-only — the same
# 0700 the split-mount layout's host dirs carried (the image's own
# subdirs land 0755, so this is not just for foreign binds).
mod 700 /data/config /data/ssh /data/tailscale
own -R git:git /data/git /data/etc-blue/sshd
own "$SVC_USER:$SVC_USER" /data/etc-blue
mod 755 /data/etc-blue; mod 700 /data/etc-blue/sshd
mkdir -p /data/git-local /home/agent/projects
own -R "$SVC_USER:$SVC_USER" /data/git-local /home/agent

# root's git safety net — the seed/repair probes below run as root on
# repos that are (or become) service-owned; without safe.directory
# git's dubious-ownership guard would read a healthy blue-owned home
# as empty and trigger a bogus repair on every boot. The service
# account gets the same net (in dev mode /opt/blue itself is a
# foreign-uid bind mount); its .gitconfig is container-local, so this
# re-asserts every boot.
git config --global --add safe.directory '*' 2>/dev/null || true
su -s /bin/sh "$SVC_USER" -c \
  "HOME='$SVC_HOME' git config --global --add safe.directory '*'" \
  2>/dev/null || true

# File mode = no server_url: registry.yaml is authoritative (the
# in-container daemon launched by blauncher serves the same file).
# The launcher's master_key slot holds a SCOPED minter identity
# (blue-director/<env>/launcher, mint-granted the env's roles + the
# shared stt-server) — same shape as setup_secretary_dev.sh; never the
# keeper's global master key.
if [ ! -f "$PKCONF/port_keeper.yaml" ]; then
  # Subshell-scoped umask — the seeded file is key material, but a
  # leaked 077 would land every later drop-in (sshd_config.d,
  # ssh_config.d) at 600 root, unreadable by the service uids.
  ( umask 077
    cat > "$PKCONF/port_keeper.yaml" <<YAML
# blue-director release — file-mode Port Keeper (registry.yaml local
# and authoritative; the in-container daemon serves the same file).
registry: $PKCONF/registry.yaml
# Scoped minter key — the identity key of blue-director/<env>/launcher
# (seeded by provision.sh; NOT the keeper's global master key).
master_key:
YAML
  )
fi
if ! grep -qE '^master_key:[[:space:]]*[^[:space:]#]' "$PKCONF/port_keeper.yaml"; then
  port-keeper minter "blue-director/$ENV_NAME/launcher" \
    "blue-director/$ENV_NAME/*" "blue-director/shared/stt-server" >/dev/null
  sed -i "s|^master_key:.*|master_key: $(port-keeper identity blue-director "$ENV_NAME" launcher)|" \
    "$PKCONF/port_keeper.yaml"
  chmod 600 "$PKCONF/port_keeper.yaml"
fi

# -- seeded env ----------------------------------------------------------
# Seed-once: `blue-setup` and the user edit these files; a container
# restart must not overwrite them.
if [ ! -f "$CONF/$ENV_NAME.config.yaml" ]; then
  cat > "$CONF/$ENV_NAME.config.yaml" <<'YAML'
# blue-director release — shared/voice config for the env. No local
# voice satellite or whisper STT runs in the image: takes are
# transcribed by Groq cloud when GROQ_API_KEY is set (blue-setup
# collects it into the vault). TTS is client-side.
device: null
recordings_dir: .storage/recordings
stt:
  enabled: true              # director-side take intake stays on
  model: groq                # cloud-only takes — no local whisper
  fallback: groq
tts:
  enabled: false             # browser/client TTS; no server engine
YAML
fi

if [ ! -f "$CONF/$ENV_NAME.agent_config.yaml" ]; then
  cat > "$CONF/$ENV_NAME.agent_config.yaml" <<YAML
# blue-director release env — host-single shape: no agent.secretary.user;
# sessions spawn as the invoking uid (the service account). The
# agent_users.blue entry is the dispatcher's self-user —
# project_create/dispatch need a registered agent user to own
# checkouts, and the service account matches the
# everything-runs-as-the-invoking-uid lane. Its path is ABSOLUTE on
# purpose: ~ would be /var/lib/blue — the container layer, lost on
# docker rm — while /home is a symlink into the /data volume, so
# checkouts survive recreation. The secretary defaults to the echo ACP
# agent (deterministic verbatim replies — the stack works before any
# credentials exist); run \`docker exec -it <container> blue-setup\` to
# authenticate Devin/Claude and switch agent.secretary.agent.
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
    # echo is the zero-credential dispatch backend — a deterministic
    # ACP test agent, useful for smoke-testing a deployment before
    # keys are enrolled (and the e2e fast lane's dispatch target).
    agents: [devin, claude, echo, opencode]
    projects_paths: []
    # blue-agent repo-relative lifecycle scripts (same defaults
    # docs/agent_config.example.yaml ships).
    agent_user_setup_scripts:
      setup_user: scripts/setup_user.sh
      setup_project: scripts/setup_project.sh
      setup_plan: scripts/setup_plan.sh
      teardown_plan: scripts/teardown_plan.sh
    agent_users:
      blue:
        path: /home/agent/projects
        projects: {}
  # Canonical repo location for --canonical host project adds (the
  # local git lane; gitserver adds use the store URL) — under /data so
  # they survive docker rm as well.
  projects:
    repos_root: /data/git-local
  # Writable-secrets allowlist behind the director's /secrets endpoints
  # (Blue Client → Credentials). Same vault slots blue-setup writes.
  # Agent CLI creds live on the shared blue-agent mirror — the one slot
  # BOTH the wk sidecar and the secagent export at boot (an env-role
  # copy would only reach the sidecar); the director's provision-seeded
  # grant covers the writes.
  secrets:
    - {name: DEVIN_API_KEY, target: shared/blue-agent}
    - {name: ANTHROPIC_API_KEY, target: shared/blue-agent}
    - {name: CLAUDE_CODE_OAUTH_TOKEN, target: shared/blue-agent}
    - {name: GROQ_API_KEY, target: blue-director}
    - {name: GITHUB_TOKEN, target: blue-director}
    - {name: GH_TOKEN, target: blue-agent-secretary}

# The env's own service set: no voice satellite — the director,
# its private blue-agent worker sidecar, the secagent and the web client.
env_services: [sec, dr, wk, web]
YAML
fi

# Migration — volumes that outlived the pre-nonroot image carry
# `agent_users.root`; under the service account that is a FOREIGN user
# and host-single launch would refuse it outright. Rename the entry to
# the service account (only when it has no entry of its own yet).
if [ "$INNER" != multi ] && [ "$SVC_USER" != root ] \
   && [ -f "$CONF/$ENV_NAME.agent_config.yaml" ]; then
  "$SRC/.venv/bin/python" - "$CONF/$ENV_NAME.agent_config.yaml" "$SVC_USER" <<'PY' \
    || warn "agent_users.root migration failed — check agent.runner.agent_users"
import sys, yaml
path, svc = sys.argv[1], sys.argv[2]
cfg = yaml.safe_load(open(path, encoding="utf-8")) or {}
runner = ((cfg.get("agent") or {}).get("runner")) or {}
users = runner.get("agent_users") or {}
if "root" in users and svc not in users:
    users[svc] = users.pop("root")
    open(path, "w", encoding="utf-8").write(
        yaml.safe_dump(cfg, sort_keys=False))
    print(f">> migrated agent_users.root → agent_users.{svc} in {path}")
PY
fi

# Canonical port pins — the same numbers blauncher's defaults carry.
pins=(
  "$ENV_NAME voice-server 8765"
  "$ENV_NAME blue-director 8766"
  "$ENV_NAME blue-agent 8767"
  "$ENV_NAME blue-agent-secretary 8771"
  "$ENV_NAME blue-web-client 5177"
  "$ENV_NAME blue-sms-client 8791"
  "shared stt-server 8773"
)
[ "$GIT_MODE" = gitserver ] \
  && pins+=("shared blue-gitserver $GIT_PORT")
for pin in "${pins[@]}"; do
  # shellcheck disable=SC2086
  pkeeper pin blue-director $pin >/dev/null || \
    { echo "pkeeper pin failed: $pin" >&2; exit 1; }
done

# -- agent runtime plumbing (both lanes) ------------------------------------
# The seeded `agent_users.blue` self-user spawns through the libexec
# env-scrubbing wrappers (the same files `bsec user add` installs) and
# lifecycle scripts chgrp checkouts to the shared agent group — bake
# the primitives at every boot so project dispatch needs no
# `bsec user add`. Best-effort: dispatch reports the same missing
# pieces loudly, a failed copy shouldn't brick the boot.
groupadd -f blueagents
usermod -aG blueagents "$SVC_USER" 2>/dev/null || true
PYTHONPATH="$SRC" "$SRC/.venv/bin/python" - <<'PY' \
  || warn "agent runtime install failed (libexec/claude/opencode) — project dispatch will report it"
from bsec.users import (
    install_claude_binary,
    install_libexec,
    install_opencode_binary,
)
install_libexec()
install_claude_binary()
install_opencode_binary()
PY

# The Credentials UI's agent-cred targets are the shared blue-agent
# mirror (read by both sidecars at boot). The launcher's grant seed
# only covers env roles, so grant the director read+write on it —
# file-mode owner op, idempotent.
port-keeper grant "blue-director/$ENV_NAME/blue-director" \
  "blue-director/shared/blue-agent:*" \
  -a read -a create -a update -a delete >/dev/null

# -- git lane -------------------------------------------------------------
# gitserver (default) — the in-container canonical store: plain sshd +
# git-serve + the blue-gitserver-* verbs, bare repos on /data/git. The
# sshd runs as `git` (unprivileged — AllowUsers git means only store
# logins exist anyway); its host keys persist under /data/etc-blue/sshd.
# local — no store; secretary home is a plain local repo.
mkdir -p /etc/ssh/ssh_config.d
cat > /etc/ssh/ssh_config.d/blue-gitserver.conf <<'EOF'
# blue-director release — trust the in-container gitserver's sshd on
# first connect (its host keys persist on /data). UpdateHostKeys off:
# the update path rewrites known_hosts via link()+rename, which
# virtiofs bind mounts refuse (EPERM noise on every ssh).
Host *
    StrictHostKeyChecking accept-new
    UpdateHostKeys no
EOF

case "$GIT_MODE" in
  gitserver)
    DS_ENV="$ENV_NAME" DS_GIT=gitserver DS_GIT_PORT="$GIT_PORT" \
      DS_SVC_HOME="$SVC_HOME" DS_SVC_USER="$SVC_USER" \
      DS_SSHD_USER=git DS_SSHD_HOSTKEY_DIR=/etc/blue/sshd \
      DS_SSHD_LOG=/etc/blue/sshd/sshd.log \
      bash "$SRC/docker/docker-single/provision-gitserver.sh"
    # /srv/git may be a host bind mount owned by a foreign uid — the
    # store daemon writes as `git`; reclaim the tree only when it
    # can't write (a named volume is already git-owned).
    su -s /bin/sh git -c 'test -w /srv/git' 2>/dev/null \
      || chown -R git:git /srv/git 2>/dev/null \
      || warn "/srv/git not writable by git (foreign bind mount?)" ;;
  local) ;;
esac

# Seed the canonical secretary-home repo — from home-skel/ (the
# secretary persona: AGENTS.md + .devin/rules + scripts/). On the
# gitserver lane it lives on the store as secretary-home.git; on the
# local lane under /srv/git-seed. Idempotent (branch check). Repair:
# a branch whose tree is EMPTY (seeded by pre-fix images that
# committed --allow-empty without `git add`) gets a follow-up content
# commit — the store is append-only, so repair never force-pushes.
seed_home_repo() {
  local branch="${1:-$ENV_NAME}"
  if [ "$GIT_MODE" = gitserver ]; then
    su -s /bin/sh git -c "
      set -e
      blue-gitserver-init 'secretary-home.git' '$branch' >/dev/null
      repo=/srv/git/secretary-home.git
      if ! git -C \"\$repo\" rev-parse --verify --quiet \
           'refs/heads/$branch' >/dev/null 2>&1; then
        tmp=\$(mktemp -d /tmp/release-seed.XXXXXX)
        mkdir -p \"\$tmp/r\"
        cp -a /opt/blue/home-skel/. \"\$tmp/r/\"
        git init -q -b '$branch' \"\$tmp/r\"
        git -C \"\$tmp/r\" add -A
        git -C \"\$tmp/r\" -c user.name=blue-director \
          -c user.email=secretary@blue.local \
          commit -q --allow-empty -m 'secretary home seed (home-skel)'
        git -C \"\$tmp/r\" push -q \"\$repo\" '$branch'
        rm -rf \"\$tmp\"
      elif [ -z \"\$(git -C \"\$repo\" ls-tree -r --name-only \
                     '$branch' | head -1)\" ]; then
        tmp=\$(mktemp -d /tmp/release-repair.XXXXXX)
        git clone -q -b '$branch' \"\$repo\" \"\$tmp/r\"
        cp -a /opt/blue/home-skel/. \"\$tmp/r/\"
        git -C \"\$tmp/r\" add -A
        git -C \"\$tmp/r\" -c user.name=blue-director \
          -c user.email=secretary@blue.local \
          commit -q --allow-empty \
          -m 'secretary home seed (home-skel) — repair'
        git -C \"\$tmp/r\" push -q origin '$branch'
        rm -rf \"\$tmp\"
      fi
    "
    echo ">> store repo seeded: /srv/git/secretary-home.git @ $branch"
  else
    local repo=/srv/git-seed/secretary-home
    if [ ! -d "$repo/.git" ]; then
      mkdir -p "$repo"
      cp -a /opt/blue/home-skel/. "$repo/"
      git init -q -b "$branch" "$repo"
      git -C "$repo" add -A
      git -C "$repo" -c user.name=blue-director \
        -c user.email=secretary@blue.local \
        commit -q --allow-empty -m 'secretary home seed (home-skel)'
    elif [ -z "$(git -C "$repo" ls-tree -r --name-only HEAD | head -1)" ]; then
      cp -an /opt/blue/home-skel/. "$repo/" 2>/dev/null || true
      git -C "$repo" add -A
      git -C "$repo" diff --cached --quiet || \
        git -C "$repo" -c user.name=blue-director \
          -c user.email=secretary@blue.local \
          commit -q --allow-empty \
          -m 'secretary home seed (home-skel) — repair'
    fi
  fi
}

# -- account model ---------------------------------------------------------
if [ "$INNER" = multi ]; then
  # Reuse the REAL host-multi provisioning path (provision-multi.sh:
  # bsec user add + sudoers + libexec). The seed comes from
  # BLUE_USERS_SEED (or docker/release/users.yaml), delivered through
  # the same /outer-config/agent_config.yaml channel docker-single
  # uses — the file is generated in-container, no mount needed.
  # DS_SVC_USER/HOME make bsec pin the sudoers fragments + config to
  # the service account (blue→agent NOPASSWD), not the invoking root.
  SEED="${BLUE_USERS_SEED:-$SRC/docker/release/users.yaml}"
  mkdir -p /outer-config
  "$SRC/.venv/bin/python" - "$SEED" > /outer-config/agent_config.yaml <<'PY'
import sys, yaml
seed = yaml.safe_load(open(sys.argv[1], encoding="utf-8")) or {}
yaml.safe_dump({"agent": {"docker_single": seed}}, sys.stdout)
PY
  seed_home_repo "$ENV_NAME"
  export DS_ENV="$ENV_NAME" DS_GIT="$GIT_MODE" DS_GIT_PORT="$GIT_PORT" \
         DS_GIT_HOST="$GIT_HOST" DS_SVC_USER="$SVC_USER" \
         DS_SVC_HOME="$SVC_HOME"
  bash "$SRC/docker/docker-single/provision-multi.sh"
  # provision-multi generates <env>.agent_config.yaml wholesale (echo
  # secretary, no agent.secrets) — graft the /secrets allowlist on so
  # the Credentials UI keeps working in the multi lane too.
  "$SRC/.venv/bin/python" - "$CONF/$ENV_NAME.agent_config.yaml" <<'PY'
import sys, yaml
path = sys.argv[1]
cfg = yaml.safe_load(open(path, encoding="utf-8")) or {}
agent = cfg.setdefault("agent", {})
agent.setdefault("secrets", [
    {"name": "DEVIN_API_KEY", "target": "shared/blue-agent"},
    {"name": "ANTHROPIC_API_KEY", "target": "shared/blue-agent"},
    {"name": "CLAUDE_CODE_OAUTH_TOKEN", "target": "shared/blue-agent"},
    {"name": "GROQ_API_KEY", "target": "blue-director"},
    {"name": "GITHUB_TOKEN", "target": "blue-director"},
    {"name": "GH_TOKEN", "target": "blue-agent-secretary"},
])
open(path, "w", encoding="utf-8").write(yaml.safe_dump(cfg, sort_keys=False))
PY
else
  seed_home_repo "$ENV_NAME"
  # The store ssh identity is the service account's enrolled key —
  # root's ssh finds no default identity, so point it there (root can
  # read a foreign-owned 600 key; ssh skips the ownership check).
  export GIT_SSH_COMMAND="ssh -i '$SVC_HOME/.ssh/id_ed25519'"
  # host-single: the env home itself is the secretary workspace. On the
  # gitserver lane it's a real clone of secretary-home.git (origin =
  # the canonical store — the backup remote too); on the local lane a
  # plain init + seed commit from home-skel (like scripts/install's
  # dev/beta homes). Root does the seeding (the enrolled ssh identity
  # is the service account's key — root can read it); the trailing
  # chown hands the whole tree to the service account.
  if [ ! -d "$HOME_DIR/.git" ]; then
    if [ "$GIT_MODE" = gitserver ]; then
      tmpc="$(mktemp -d /tmp/home-clone.XXXXXX)"
      git clone -q -b "$ENV_NAME" \
        "ssh://git@127.0.0.1:$GIT_PORT/secretary-home.git" "$tmpc/c" \
        && cp -a "$tmpc/c/." "$HOME_DIR/" \
        || { warn "store clone failed — falling back to local seed"; \
             cp -an /opt/blue/home-skel/. "$HOME_DIR/" 2>/dev/null || true; \
             git init -q -b "$ENV_NAME" "$HOME_DIR"; \
             git -C "$HOME_DIR" add -A; \
             git -C "$HOME_DIR" -c user.name=blue-director \
               -c user.email=secretary@blue.local \
               commit -q --allow-empty -m 'secretary home seed (home-skel)'; }
      rm -rf "$tmpc"
    else
      cp -an /opt/blue/home-skel/. "$HOME_DIR/" 2>/dev/null || true
      git init -q -b "$ENV_NAME" "$HOME_DIR"
      git -C "$HOME_DIR" add -A
      git -C "$HOME_DIR" -c user.name=blue-director \
        -c user.email=secretary@blue.local \
        commit -q --allow-empty -m 'secretary home seed (home-skel)'
    fi
  elif [ -z "$(git -C "$HOME_DIR" ls-files | head -1)" ]; then
    # Repair: the home repo exists but tracks nothing (a pre-fix
    # empty seed, or a worktree seeded but never committed). On the
    # gitserver lane re-sync from the store seed_home_repo just
    # repaired; otherwise commit home-skel in place. Untracked dirs
    # (.storage/, plans/, memory/) survive either path.
    if [ "$GIT_MODE" = gitserver ] \
       && git -C "$HOME_DIR" fetch -q origin "$ENV_NAME" 2>/dev/null; then
      git -C "$HOME_DIR" reset -q --hard "origin/$ENV_NAME"
      warn "env home repaired from the store (was an empty seed)"
    else
      cp -an /opt/blue/home-skel/. "$HOME_DIR/" 2>/dev/null || true
      git -C "$HOME_DIR" add -A
      git -C "$HOME_DIR" diff --cached --quiet || \
        git -C "$HOME_DIR" -c user.name=blue-director \
          -c user.email=secretary@blue.local \
          commit -q --allow-empty \
          -m 'secretary home seed (home-skel) — repair'
    fi
  fi
  chown -R "$SVC_USER:$SVC_USER" "$HOME_DIR" 2>/dev/null || true
  # Lane state — launch.sh sources this on every invocation. Rewritten
  # each boot through lane-env.sh, which carries over keys provision
  # doesn't own (setup-managed RELEASE_TS_PORT, operator extras).
  "$SRC/docker/lane-env.sh" "$CONF/release.env" \
    'RELEASE_ENV|RELEASE_MODE|RELEASE_HOME|RELEASE_GIT|RELEASE_GIT_PORT|RELEASE_SVC_USER' <<EOF
# release lane state — written by provision.sh, read by launch.sh so
# reload/status/teardown keep the provisioned lane. Keys provision
# doesn't own (e.g. setup-managed RELEASE_TS_PORT) carry over.
RELEASE_ENV=$ENV_NAME
RELEASE_MODE=single
RELEASE_HOME=$HOME_DIR
RELEASE_GIT=$GIT_MODE
RELEASE_GIT_PORT=$GIT_PORT
RELEASE_SVC_USER=$SVC_USER
EOF
fi

# Root seeded config + vault state the services must keep writing —
# hand it all to the service account (recreates ownership each boot,
# so ops run as root can't strand a file). The real path — chown -R
# does not traverse a symlinked arg. EXCLUDE the sub-binds: on a
# mounted deploy /data/config/etc-blue, …/ssh and …/tailscale are the
# same host dirs bound at their own /data paths — recursive chown
# would cross into them and clobber the foreign-uid ownership
# provision-gitserver set (git-owned host keys + authorized_keys).
# Their ownership is managed at /data/ssh, /data/etc-blue,
# /data/tailscale directly.
chown "$SVC_USER:$SVC_USER" /data/config 2>/dev/null || true
find /data/config -mindepth 1 -maxdepth 1 \
  ! -name etc-blue ! -name ssh ! -name tailscale \
  -exec chown -R "$SVC_USER:$SVC_USER" {} + 2>/dev/null \
  || warn "could not re-own $SVC_USER config tree"

# Optional passwordless sudo for the service account — blue-setup's
# `sudo` step persists RELEASE_SUDO in the lane file (a setup-managed
# key: provision's lane-env rewrite above carries it over) and the
# drop-in lives in the container layer, so it is re-applied from lane
# state on every boot. `-e BLUE_SUDO=on|off` overrides the lane value.
BLUE_SUDO_APPLY_QUIET=1 bash "$SRC/docker/release/sudo-apply.sh" \
  || warn "sudoers drop-in reconcile failed"

echo ">> release env '$ENV_NAME' provisioned (users=$INNER, git=$GIT_MODE)"
