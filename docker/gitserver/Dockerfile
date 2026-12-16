# blue-gitserver — the shared canonical source for every dockerized
# agent runtime on the host (a peer of port-keeper, not a child of
# any env). Minimal on purpose: sshd + git, bare repos on /srv/git —
# a host bind mount by default so the store is first-class files —
# one `git` user gated by a mounted authorized_keys whose forced
# command rewrites scp-style URLs (`<p>.git`, `/<p>.git`) onto
# /srv/git. Swappable — clients only ever see a git+ssh URL.
ARG BASE=debian:trixie-slim
FROM ${BASE}

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      openssh-server git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --home-dir /srv/git --shell /bin/sh git \
 && mkdir -p /etc/blue /run/sshd

COPY sshd_blue.conf /etc/ssh/sshd_config.d/blue-gitserver.conf
COPY git-serve /usr/local/bin/git-serve
COPY blue-gitserver-delete-merged /usr/local/bin/blue-gitserver-delete-merged
COPY blue-gitserver-init /usr/local/bin/blue-gitserver-init
COPY blue-gitserver-merge /usr/local/bin/blue-gitserver-merge
COPY blue-gitserver-tag /usr/local/bin/blue-gitserver-tag
COPY entrypoint.sh /usr/local/bin/gitserver-entrypoint
RUN chmod 755 /usr/local/bin/git-serve \
              /usr/local/bin/blue-gitserver-delete-merged \
              /usr/local/bin/blue-gitserver-init \
              /usr/local/bin/blue-gitserver-merge \
              /usr/local/bin/blue-gitserver-tag \
              /usr/local/bin/gitserver-entrypoint

# authorized_keys mounts at /etc/blue/authorized_keys (read-only).
VOLUME /srv/git
EXPOSE 22
ENTRYPOINT ["/usr/local/bin/gitserver-entrypoint"]
