#!/usr/bin/env bash
# provision-gitserver.sh — the in-container canonical git store
# (DS_GIT=gitserver): the shared gitserver's own machinery — sshd +
# the git-serve forced command + the blue-gitserver-* verbs — running
# as plain container processes (no DinD; the dedicated
# docker/gitserver image is not used — the whole point of the lane is
# an env-local store inside the fat container). Runs as root on top of
# provision.sh; idempotent.
#
# Layout mirrors the dedicated container (docker/gitserver/entrypoint.sh):
# the `git` user owns the bare store at /srv/git, sshd (AllowUsers git,
# key-only, forced command) listens on $DS_GIT_PORT (default 8011),
# /etc/blue/authorized_keys is the enrollment file. provision-multi.sh
# seeds store repos through the same blue-gitserver-init wire verb.
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/bin:$PATH"
SRC=/src
GITSRC="$SRC/docker/gitserver"
GIT_PORT="${DS_GIT_PORT:-8011}"

[ "$(id -u)" = 0 ] \
  || { echo "provision-gitserver: must run as root" >&2; exit 1; }

# Store owner — same account shape as the dedicated container.
id git >/dev/null 2>&1 \
  || useradd --create-home --home-dir /srv/git --shell /bin/sh git
mkdir -p /srv/git /etc/blue /run/sshd
chown git:git /srv/git 2>/dev/null || true
chmod 755 /srv/git
# git's HOME is /srv/git — global safe.directory (same as entrypoint.sh)
# so store repos seeded by root (or pushed later) can't trip the
# dubious-ownership guard.
git config --file /srv/git/.gitconfig --get-all safe.directory 2>/dev/null \
  | grep -qx '\*' \
  || git config --file /srv/git/.gitconfig --add safe.directory '*'
chmod 644 /srv/git/.gitconfig 2>/dev/null || true

# sshd policy + verbs — verbatim copies of the shared store's scripts,
# so the wire behavior is identical (AllowUsers git, key-only,
# authorized_keys forced command through git-serve).
install -m 644 "$GITSRC/sshd_blue.conf" /etc/ssh/sshd_config.d/blue-gitserver.conf
echo "Port $GIT_PORT" > /etc/ssh/sshd_config.d/zz-blue-gitserver-port.conf
for f in git-serve blue-gitserver-init blue-gitserver-tag \
         blue-gitserver-merge blue-gitserver-delete-merged; do
  install -m 755 "$GITSRC/$f" /usr/local/bin/
done
ssh-keygen -A >/dev/null

# The orchestrator uid (root) clones + seeds as the store's client —
# mint its key and enroll it with the git-serve forced command, the
# same key line `bsec gitserver grant` pins on the shared store.
install -d -m 700 /root/.ssh
[ -f /root/.ssh/id_ed25519 ] \
  || ssh-keygen -q -t ed25519 -N '' -f /root/.ssh/id_ed25519
line="command=\"/usr/local/bin/git-serve\",no-port-forwarding,no-agent-forwarding,no-pty,no-X11-forwarding $(cat /root/.ssh/id_ed25519.pub)"
touch /etc/blue/authorized_keys
grep -qxF "$line" /etc/blue/authorized_keys \
  || echo "$line" >> /etc/blue/authorized_keys
chmod 644 /etc/blue/authorized_keys

# bsec's wire verbs (`project_create` mints, `seed_store_repo`,
# guarded deletes) resolve the client key at the docker-multi layout
# path ~/.config/blue-director/docker/gitserver_id_ed25519 — inside
# the fat container the enrolled identity is root's key, so alias
# the expected path to it (`_keypair()` only generates when the
# files are absent).
mkdir -p /root/.config/blue-director/docker
ln -sfn /root/.ssh/id_ed25519 \
  /root/.config/blue-director/docker/gitserver_id_ed25519
ln -sfn /root/.ssh/id_ed25519.pub \
  /root/.config/blue-director/docker/gitserver_id_ed25519.pub

# sshd as a container process — the dedicated image runs `sshd -D` as
# its entrypoint; here the fat container's init is `sleep infinity`, so
# plain daemon mode is the lifecycle (provision re-asserts, `reset`
# re-runs it).
if ! timeout 2 bash -c "exec 3<>/dev/tcp/127.0.0.1/$GIT_PORT" 2>/dev/null; then
  /usr/sbin/sshd
fi
echo ">> in-container gitserver up (sshd 127.0.0.1:$GIT_PORT, store /srv/git)"
