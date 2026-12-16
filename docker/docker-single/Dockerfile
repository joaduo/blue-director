# docker-single — the fat-container env mode: one disposable container
# that IS a Linux host. The host-single/host-multi stack (blauncher,
# daemon backend — no systemd, no screen requirement) boots inside it,
# so host deployment work gets tested end-to-end with zero risk to
# real envs. The checkout is bind-mounted at /src; toolchain caches
# live in named volumes (see docker/docker-single/stack.sh).
#
# Everything runs as root — host-single means "one uid runs it all",
# and root is the simplest single uid; the inner_users=multi lane
# `useradd`s inside for host-multi coverage. docker runtimes are not
# testable here (no DinD — the container has no docker socket); the
# in-container gitserver is plain sshd + git-serve, not the dedicated
# docker/gitserver container.
FROM ubuntu:24.04

ARG NODE_VERSION=22.21.1
ARG UV_VERSION=0.13.5
ARG PNPM_VERSION=10.20.0

ENV DEBIAN_FRONTEND=noninteractive \
    PATH=/root/.local/bin:/usr/local/bin:$PATH

# The Linux host prerequisite set (scripts/setup/setup_linux_dev_env.sh)
# minus docker (no DinD inside) — plus testbed conveniences (jq, ripgrep)
# and openssh-server for the in-container gitserver lane (the
# git=gitserver canonical store: plain sshd + git-serve, port 8011).
# screen is present but unused by default: the launcher is invoked with
# --supervisor daemon.
RUN apt-get update && apt-get install -y --no-install-recommends \
    git curl ca-certificates sudo openssh-server \
    screen lsof procps file xz-utils \
    python3 python3-venv pipx \
    build-essential pkg-config \
    libportaudio2 libsndfile1 libopus0 ffmpeg \
    jq ripgrep less \
 && rm -rf /var/lib/apt/lists/*

# Node — Ubuntu 24.04 ships node 18, too old for vite (needs 20.19+ /
# 22.12+); install the official tarball + pnpm under /usr/local.
RUN arch="$(dpkg --print-architecture)" \
 && case "$arch" in amd64) n=x64 ;; arm64) n=arm64 ;; \
      *) echo "unsupported arch $arch" >&2; exit 1 ;; esac \
 && curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${n}.tar.xz" \
      -o /tmp/node.tar.xz \
 && tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 \
 && rm /tmp/node.tar.xz \
 && npm install --global "pnpm@${PNPM_VERSION}" \
 && npm cache clean --force

# uv — same pin as scripts/setup/setup_linux_dev_env.sh, via pipx into
# a system-wide location (the container user is root).
RUN PIPX_HOME=/opt/pipx PIPX_BIN_DIR=/usr/local/bin \
    pipx install "uv==${UV_VERSION}"

# /src is the bind-mounted checkout at runtime — a placeholder dir here
# keeps the image usable standalone.
WORKDIR /src
CMD ["sleep", "infinity"]
