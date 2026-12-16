#!/bin/sh
# blue-gitserver entrypoint — host keys + repo dir + sshd -D.
set -eu

mkdir -p /run/sshd /srv/git
# /srv/git is a host bind mount by default — the store owner is
# whoever mounted it (on Colima, share uid-mapping keeps the `git`
# user's writes landing as the invoking host user). Tolerate a chown
# the mount can't satisfy rather than refuse to boot.
chown git:git /srv/git 2>/dev/null || true
chmod 755 /srv/git 2>/dev/null || true

# The store is a host bind mount by default — inside the container
# its files can arrive root:root (virtiofs on Colima), which trips
# git's dubious-ownership guard for the `git` user: seed execs and
# every ssh push then fail `fatal: not in a git directory`.
# safe.directory in the git user's *global* config is the supported
# trust switch (repo config is ignored for this key by design).
# git's HOME is /srv/git, so its global config is /srv/git/.gitconfig
# — write it as root (the mount may not be git-writable) and
# re-assert it every boot so a remount can't lose it.
if ! git config --file /srv/git/.gitconfig --get-all safe.directory \
        2>/dev/null | grep -qx '\*'; then
    git config --file /srv/git/.gitconfig --add safe.directory '*' || {
        echo "gitserver: could not write safe.directory into /srv/git/.gitconfig" >&2
        echo "  -> the git user will hit the dubious-ownership guard on foreign-owned store files" >&2
    }
fi
chmod 644 /srv/git/.gitconfig 2>/dev/null || true

ssh-keygen -A >/dev/null

# A mounted authorized_keys is required — refuse to open without one
# rather than boot an unpushable (or worse, keyless) server.
if [ ! -s /etc/blue/authorized_keys ]; then
    echo "gitserver: /etc/blue/authorized_keys missing or empty" >&2
    echo "  -> run 'bsec gitserver up' (it enrolls your ssh keys + mounts the file)" >&2
    exit 1
fi

exec /usr/sbin/sshd -D -e
