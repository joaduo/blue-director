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
#
# Knobs (env):
#   DS_GIT_PORT    store sshd port                    (default 8011)
#   DS_SVC_HOME    orchestrator account home          (default /root)
#   DS_SVC_USER    orchestrator account name          (default root) —
#                  the gitserver CLIENT: its ~/.ssh keypair is
#                  generated + enrolled. The release image passes
#                  blue / /var/lib/blue.
#   DS_SSHD_USER   uid the store sshd runs as         (default root —
#                  standard setuid model). `git` runs sshd
#                  unprivileged: host keys must be git-readable
#                  (point HostKey drop-ins at a git-owned path) and
#                  PAM off — only `git@` logins are possible, which
#                  AllowUsers already pins anyway.
#   DS_SSHD_LOG    sshd -E logfile                    (default none;
#                  non-root sshd can't write syslog — release sets a
#                  git-owned path under /data/etc-blue/sshd)
#   DS_SSHD_HOSTKEY_DIR  non-root sshd can't read /etc/ssh/ssh_host_*
#                  (root-only 600): when set + DS_SSHD_USER!=root,
#                  persistent host keys live in this SSHD_USER-owned
#                  dir and a HostKey drop-in points at them (release:
#                  /etc/blue/sshd — on /data, so the host key survives
#                  container recreation).
set -euo pipefail
# Drop-ins this script writes are read by other uids (the unprivileged
# sshd reads sshd_config.d, every user's ssh reads ssh_config.d) —
# don't inherit a caller's tightened umask.
umask 022

export PATH="/root/.local/bin:/usr/local/bin:$PATH"
SRC=/src
GITSRC="$SRC/docker/gitserver"
GIT_PORT="${DS_GIT_PORT:-8011}"
SVC_HOME="${DS_SVC_HOME:-/root}"
SVC_USER="${DS_SVC_USER:-root}"
SSHD_USER="${DS_SSHD_USER:-root}"
SSHD_LOG="${DS_SSHD_LOG:-}"
SSHD_HOSTKEY_DIR="${DS_SSHD_HOSTKEY_DIR:-}"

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

# Non-root sshd (release image): PAM session setup needs root, the
# stock host keys are root-only, and StrictModes rejects
# foreign-uid'd paths (host bind mounts). Only `git@` can log in
# anyway — AllowUsers pins it — so nothing PAM/StrictModes guarded is
# lost.
if [ "$SSHD_USER" != root ]; then
  printf 'UsePAM no\nStrictModes no\n' \
    > /etc/ssh/sshd_config.d/zz-blue-gitserver-nonroot.conf
  if [ -n "$SSHD_HOSTKEY_DIR" ]; then
    install -d -m 700 -o "$SSHD_USER" -g "$SSHD_USER" "$SSHD_HOSTKEY_DIR"
    # Re-own existing keys too — other provision passes (or foreign
    # binds) may have landed them under a different uid; the
    # unprivileged sshd dies per-connection when they are unreadable.
    chown -R "$SSHD_USER:$SSHD_USER" "$SSHD_HOSTKEY_DIR" 2>/dev/null || true
    for t in ed25519 ecdsa rsa; do
      [ -f "$SSHD_HOSTKEY_DIR/ssh_host_${t}_key" ] \
        || su -s /bin/sh "$SSHD_USER" -c \
           "ssh-keygen -q -t $t -N '' -f '$SSHD_HOSTKEY_DIR/ssh_host_${t}_key'"
      echo "HostKey $SSHD_HOSTKEY_DIR/ssh_host_${t}_key"
    done > /etc/ssh/sshd_config.d/zz-blue-gitserver-hostkeys.conf
  fi
  # The stock /etc/ssh/ssh_host_* keys stay root-only — sshd logs a
  # "could not load host key" warning per unreadable line and answers
  # with the drop-in keys (drop-ins load first, so they win each algo;
  # they also persist on /data across container recreation, which the
  # client's accept-new pinning depends on).
fi

# The orchestrator account clones + seeds as the store's client —
# mint its key and enroll it with the git-serve forced command, the
# same key line `bsec gitserver grant` pins on the shared store. The
# key lands in $SVC_HOME (root in docker-single, the service account
# in the release image).
install -d -m 700 -o "$SVC_USER" -g "$SVC_USER" "$SVC_HOME/.ssh"
[ -f "$SVC_HOME/.ssh/id_ed25519" ] \
  || su -s /bin/sh "$SVC_USER" -c \
     "ssh-keygen -q -t ed25519 -N '' -f '$SVC_HOME/.ssh/id_ed25519'"
# authorized_keys is git-owned 640: sshd StrictModes requires the file
# be owned by the authenticating user or root — git:git satisfies the
# check whether sshd runs as root or as git itself, and only root (the
# provisioner / `docker exec` ops) appends to it. On a host bind mount
# the chown can fail (foreign fs) — sshd-as-git only needs to READ the
# file (StrictModes is off), so fall back to world-readable pubkeys.
touch /etc/blue/authorized_keys
chown git:git /etc/blue/authorized_keys 2>/dev/null || true
chmod 640 /etc/blue/authorized_keys 2>/dev/null || true
if [ "$SSHD_USER" != root ] \
   && ! su -s /bin/sh "$SSHD_USER" -c \
      'test -r /etc/blue/authorized_keys' 2>/dev/null; then
  chmod 644 /etc/blue/authorized_keys 2>/dev/null \
    || echo "provision-gitserver: WARNING authorized_keys unreadable by $SSHD_USER" >&2
fi
line="command=\"/usr/local/bin/git-serve\",no-port-forwarding,no-agent-forwarding,no-pty,no-X11-forwarding $(cat "$SVC_HOME/.ssh/id_ed25519.pub")"
grep -qxF "$line" /etc/blue/authorized_keys \
  || echo "$line" >> /etc/blue/authorized_keys

# bsec's wire verbs (`project_create` mints, `seed_store_repo`,
# guarded deletes) resolve the client key at the docker-multi layout
# path ~/.config/blue-director/docker/gitserver_id_ed25519 — inside
# the fat container the enrolled identity is the service account's
# key, so alias the expected path to it (`_keypair()` only generates
# when the files are absent).
install -d -o "$SVC_USER" -g "$SVC_USER" \
  "$SVC_HOME/.config/blue-director/docker"
for ext in '' .pub; do
  ln -sfn "$SVC_HOME/.ssh/id_ed25519$ext" \
    "$SVC_HOME/.config/blue-director/docker/gitserver_id_ed25519$ext"
done

# sshd as a container process — the dedicated image runs `sshd -D` as
# its entrypoint; here the fat container's init is `sleep infinity`, so
# plain daemon mode is the lifecycle (provision re-asserts, `reset`
# re-runs it). DS_SSHD_USER=git runs it unprivileged (host keys then
# come from the caller's git-readable HostKey drop-in — the stock
# /etc/ssh/ssh_host_* keys are root-only and just log warnings).
if ! timeout 2 bash -c "exec 3<>/dev/tcp/127.0.0.1/$GIT_PORT" 2>/dev/null; then
  if [ "$SSHD_USER" = root ]; then
    /usr/sbin/sshd
  else
    # /run/sshd.pid is root-writable only — park the pidfile where the
    # daemon uid can write it.
    pidfile="${SSHD_HOSTKEY_DIR:-/tmp}/sshd-${SSHD_USER}.pid"
    su -s /bin/sh "$SSHD_USER" -c \
      "/usr/sbin/sshd -o PidFile='$pidfile'${SSHD_LOG:+ -E '$SSHD_LOG'}"
  fi
fi
echo ">> in-container gitserver up (sshd 127.0.0.1:$GIT_PORT as $SSHD_USER, store /srv/git)"
