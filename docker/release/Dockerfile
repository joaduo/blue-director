# docker/release — the distributable Blue Director image: one fat
# container that IS the whole install (`ghcr.io/<owner>/blue-director`).
# Unlike docker/docker-single (a sandbox testbed with a bind-mounted
# checkout and NO_AUTH gates) this image bakes the checkout at /opt/blue
# at build time, runs REAL PortKeeper auth (identities + human clients
# through the vault), serves the production blueclient bundle via
# Caddy (docker/release/Caddyfile), and keeps all state on the /data
# volume.
#
# In-image services: director (bluedirector), private blue-agent
# sidecar (workers), secagent (secretary sessions — devin/claude/echo
# ACP bundles are installed into the repo venv by `uv sync`), the
# Port Keeper daemon (vault on /data), an in-container gitserver
# (sshd + git-serve, bare repos on /data/git), tailscaled (userspace
# networking — no /dev/net/tun or NET_ADMIN needed) and the built
# Blue Client. Multi-user capable via BLUE_INNER_USERS=multi (the
# docker-single host-multi provisioning lane).
#
# Build context is the REPO ROOT:
#   docker build -f docker/release/Dockerfile -t blue-director .
# See docs/operations/release-image.md.

ARG UBUNTU=ubuntu:24.04
FROM ${UBUNTU}

ARG NODE_VERSION=22.21.1
ARG UV_VERSION=0.13.5
ARG PNPM_VERSION=10.20.0
# Optional pins — empty resolves the latest stable at build time.
ARG TAILSCALE_VERSION=""
ARG DEVIN_VERSION=3000.13.4
ARG CLAUDE_CODE_PKG=@anthropic-ai/claude-code
# Caddy — the web client's runtime server (pinned, sha256-verified
# per arch below).
ARG CADDY_VERSION=2.11.9
ARG CADDY_SHA256_AMD64=5b8cb7faf8726a2028ad96a66e54e6e81e8f361bc6175e5d22bbd997cc5177fb
ARG CADDY_SHA256_ARM64=5e377cff994fc9362a6fcf695c53f226cfca3a3ef85bd3a3687cf252d6310165
# Release identity — .git is filtered from the context (.dockerignore),
# so the stamp is carried as build args → ENV (version.py's
# BLUE_REPO_* freeze); empty = /version reports "unknown".
ARG RELEASE_SHA=""
ARG RELEASE_BRANCH=""
ARG RELEASE_DATE=""
ARG RELEASE_DIRTY=0
ENV BLUE_REPO_SHA=$RELEASE_SHA \
    BLUE_REPO_BRANCH=$RELEASE_BRANCH \
    BLUE_REPO_DATE=$RELEASE_DATE \
    BLUE_REPO_DIRTY=$RELEASE_DIRTY

ENV DEBIAN_FRONTEND=noninteractive \
    PATH=/root/.local/bin:/usr/local/bin:$PATH \
    UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    UV_TOOL_DIR=/opt/uv-tools \
    UV_TOOL_BIN_DIR=/usr/local/bin

# Same host prerequisite set as docker-single (setup_linux_dev_env.sh
# minus docker — no DinD), plus gosu for the devin CLI self-check.
RUN apt-get update && apt-get install -y --no-install-recommends \
    git curl ca-certificates sudo gosu openssh-server \
    screen lsof procps file xz-utils \
    python3 python3-venv pipx \
    build-essential pkg-config \
    libportaudio2 libsndfile1 libopus0 ffmpeg \
    jq ripgrep less whiptail \
 && rm -rf /var/lib/apt/lists/*

# Node — official tarball + pnpm under /usr/local (same pin as
# docker-single). amd64+arm64.
RUN arch="$(dpkg --print-architecture)" \
 && case "$arch" in amd64) n=x64 ;; arm64) n=arm64 ;; \
      *) echo "unsupported arch $arch" >&2; exit 1 ;; esac \
 && curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${n}.tar.xz" \
      -o /tmp/node.tar.xz \
 && tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 \
 && rm /tmp/node.tar.xz \
 && npm install --global "pnpm@${PNPM_VERSION}" \
 && npm cache clean --force

# uv — same pin as scripts/setup/setup_linux_dev_env.sh.
RUN PIPX_HOME=/opt/pipx PIPX_BIN_DIR=/usr/local/bin \
    pipx install "uv==${UV_VERSION}"

# Tailscale — static binaries (tailscale + tailscaled). By default the
# current stable for the arch is resolved from pkgs.tailscale.com's
# index (jq); pass --build-arg TAILSCALE_VERSION=x.y.z to pin.
# Note: the Dockerfile stays legacy-builder compatible — no
# RUN --mount, no heredocs (the GHCR workflow uses buildx, but local
# daemons like colima ship the legacy builder).
RUN arch="$(dpkg --print-architecture)" \
 && ver="${TAILSCALE_VERSION:-$(curl -fsSL 'https://pkgs.tailscale.com/stable/?mode=json' | jq -r '.Version')}" \
 && echo "tailscale $ver ($arch)" \
 && curl -fsSL "https://pkgs.tailscale.com/stable/tailscale_${ver}_${arch}.tgz" \
      -o /tmp/ts.tgz \
 && tar -xzf /tmp/ts.tgz -C /tmp \
 && install -m 755 "/tmp/tailscale_${ver}_${arch}/tailscale" \
                   "/tmp/tailscale_${ver}_${arch}/tailscaled" /usr/local/bin/ \
 && rm -rf /tmp/ts.tgz "/tmp/tailscale_${ver}_${arch}"

# Service accounts — the infra service tree (director, sidecars,
# secagent, Port Keeper, Caddy, tailscaled, the launcher) runs as
# `blue`; the gitserver sshd + bare store run as `git`. uids are
# pinned so host bind-mount ownership is predictable on Linux (uid
# 1000 = the usual first account — the stock `ubuntu` user is dropped
# to free it). Root survives only as PID1 fixups + `docker exec` ops.
RUN userdel -r ubuntu 2>/dev/null || true \
 && useradd --create-home --shell /bin/bash \
      --home-dir /var/lib/blue --uid 1000 blue \
 && useradd --system --uid 1001 --home-dir /srv/git --shell /bin/sh git

# Devin CLI — the same pinned official release docker/agent uses
# (manifest-verified sha256 bundle, arch-aware).
COPY docker/agent/install_devin.sh /opt/blue-stage/install_devin.sh
RUN bash /opt/blue-stage/install_devin.sh "$DEVIN_VERSION" 0 /dev/null \
 && rm -rf /opt/blue-stage

# Claude CLI — the agent SDK spawns it; override with
# --build-arg CLAUDE_CODE_PKG=<pkg>@<version> to pin.
RUN npm install -g "$CLAUDE_CODE_PKG"

# Caddy — official static release tarball, per-arch sha256 verified.
# The release env's client window runs it (`--web-server caddy`) to
# serve the baked blueclient/dist and reverse-proxy /agent + /voice —
# no long-running Node process (vite is build-time only here).
RUN arch="$(dpkg --print-architecture)" \
 && case "$arch" in \
      amd64) sha="$CADDY_SHA256_AMD64" ;; \
      arm64) sha="$CADDY_SHA256_ARM64" ;; \
      *) echo "unsupported arch $arch" >&2; exit 1 ;; esac \
 && curl -fsSL "https://github.com/caddyserver/caddy/releases/download/v${CADDY_VERSION}/caddy_${CADDY_VERSION}_linux_${arch}.tar.gz" \
      -o /tmp/caddy.tgz \
 && echo "${sha}  /tmp/caddy.tgz" | sha256sum -c - \
 && tar -xzf /tmp/caddy.tgz -C /tmp caddy \
 && install -m 755 /tmp/caddy /usr/local/bin/caddy \
 && rm -f /tmp/caddy.tgz /tmp/caddy

# The checkout, baked at /opt/blue (context = repo root, filtered by
# the root .dockerignore). Baked blue-owned: `uv run` probes the
# project dir for writability on every invocation (the keeper's
# `uv run` boot path), and the service tree can't chown it back.
COPY --chown=1000:1000 . /opt/blue
WORKDIR /opt/blue

# The real repo installer — uv sync (all local packages incl. the ACP
# agents, plus the port-keeper project venv so the keeper's `uv run`
# never hits a first-boot sync race), port-keeper tool + entry points,
# ~/.local/bin links, screen_stack lib, bsec init (dev/beta seeds —
# unused but harmless), blueclient npm ci.
# UV_TOOL_BIN_DIR=/usr/local/bin makes the port-keeper entry points
# reachable by every uid — `port-keeper`/`pkeeper` work for the `blue`
# service account without per-user tool installs.
RUN ./scripts/install \
 && chown -R blue:blue /opt/blue

# Production web bundle — the launcher serves it via Caddy
# (`--web-server caddy`, config in docker/release/Caddyfile); building
# here keeps first boot instant and lets the image run with
# node_modules pruned if desired.
RUN cd blueclient && npm run build \
 && chown -R blue:blue /opt/blue/blueclient

# /data — the single state volume. Everything persistent lives under
# it; these paths are symlinks so nothing ever lands outside. The
# service account's tree (home /var/lib/blue) mirrors root's — root's
# own links stay for `docker exec` ops, but all services anchor on
# blue's:
#   /data/config    → ~/.config                 (env configs + keeper vault)
#   /data/home      → ~/.local/share/blue-director   (env homes)
#   /data/ssh       → ~/.ssh                    (gitserver client key)
#   /data/git       → /srv/git                  (bare store + `git` home)
#   /data/etc-blue  → /etc/blue                 (authorized_keys + sshd keys)
#   /data/tailscale → /var/lib/tailscale        (node key + serve config)
#   /data/homes     → /home                     (account homes + the
#                                                /home/agent checkout root)
#   /data/logs      → ~/.cache/blue-director/logs    (window logs)
# The rest of ~/.cache (both users) stays container-local: it holds
# pidfiles and run-dir state that MUST NOT survive a container
# restart. Ownership: blue for the service state, git for the store,
# blue:git on etc-blue (blue enrolls, sshd-as-git reads + keeps its
# host keys under etc-blue/sshd). Fresh named volumes inherit this
# ownership; existing volumes are re-owned by the entrypoint's
# root fixup.
RUN mkdir -p /data \
 && if [ -d /root/.config ]; then mv /root/.config /data/config; \
    else mkdir -p /data/config; fi \
 && ln -sfn /data/config /root/.config \
 && mkdir -p /root/.local/share \
 && if [ -d /root/.local/share/blue-director ]; then \
      mv /root/.local/share/blue-director /data/home ; \
    else mkdir -p /data/home ; fi \
 && ln -sfn /data/home /root/.local/share/blue-director \
 && if [ -d /root/.ssh ]; then mv /root/.ssh /data/ssh; \
    else mkdir -p /data/ssh; fi \
 && chmod 700 /data/ssh \
 && ln -sfn /data/ssh /root/.ssh \
 && mkdir -p /srv \
 && if [ -d /srv/git ]; then mv /srv/git /data/git; \
    else mkdir -p /data/git; fi \
 && ln -sfn /data/git /srv/git \
 && mkdir -p /data/etc-blue /data/etc-blue/sshd \
 && ln -sfn /data/etc-blue /etc/blue \
 && mkdir -p /data/tailscale \
 && ln -sfn /data/tailscale /var/lib/tailscale \
 && if [ -d /home ]; then mv /home /data/homes; \
    else mkdir -p /data/homes; fi \
 && ln -sfn /data/homes /home \
 && mkdir -p /root/.cache/blue-director /data/logs \
 && ln -sfn /data/logs /root/.cache/blue-director/logs \
 && mkdir -p /var/lib/blue/.local/share \
             /var/lib/blue/.local/bin \
             /var/lib/blue/.local/lib \
             /var/lib/blue/.cache/blue-director \
             /var/lib/blue/.cache/uv \
             /var/lib/blue/.npm \
 && ln -sfn /data/config /var/lib/blue/.config \
 && ln -sfn /data/home /var/lib/blue/.local/share/blue-director \
 && ln -sfn /data/ssh /var/lib/blue/.ssh \
 && ln -sfn /data/logs /var/lib/blue/.cache/blue-director/logs \
 && ln -sfn /opt/blue/port-keeper/scripts/screen_stack.sh \
           /var/lib/blue/.local/lib/screen_stack.sh \
 && chown -R blue:blue /var/lib/blue \
 && chown blue:blue /data/config /data/home \
          /data/logs /data/tailscale \
 && chown blue:blue /data/ssh && chmod 700 /data/ssh \
 && chown -R git:git /data/git \
 && chown blue:blue /data/etc-blue && chmod 755 /data/etc-blue \
 && chown -R git:git /data/etc-blue/sshd && chmod 700 /data/etc-blue/sshd \
 && install -d -m 755 -o blue -g blue /run/tailscale \
 && install -d -m 755 /run/sshd \
 && for t in pkeeper:port-keeper/scripts/pkeeper \
             bsec:scripts/bsec \
             bagent:blue-agent/scripts/bagent \
             blue:scripts/blue \
             bdocker:scripts/bdocker/bdocker \
             blauncher:scripts/blauncher/blauncher \
             bdirector:scripts/bdirector \
             bdev:scripts/bdev \
             devservers:port-keeper/scripts/devservers.py; do \
      n="${t%%:*}"; \
      ln -sfn "/opt/blue/${t#*:}" "/usr/local/bin/$n"; \
    done \
 && install -m 755 blue-utils/scripts/git-* -t /usr/local/bin/

# In-container orchestration (kept in the repo so the image tracks it;
# also copied onto PATH for `docker exec` ergonomics).
RUN install -m 755 docker/release/entrypoint.sh /usr/local/bin/blue-director-entrypoint \
 && install -m 755 docker/release/setup.sh /usr/local/bin/blue-setup \
 && install -m 755 docker/release/provision.sh /usr/local/bin/blue-provision \
 && install -m 755 docker/release/launch.sh /usr/local/bin/blue-launch \
 && install -m 755 docker/release/sync.sh /usr/local/bin/blue-sync \
 && install -m 755 docker/release/sudo-apply.sh /usr/local/bin/blue-sudo-apply

# 5177 web client · 8766 director · 8011 gitserver sshd (optional
# publication). 3000 Port Keeper is intentionally NOT exposed.
EXPOSE 5177 8766 8011
VOLUME ["/data"]
ENTRYPOINT ["/usr/local/bin/blue-director-entrypoint"]
CMD ["serve"]
