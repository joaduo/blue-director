# blue-agent — the per-agent-user runtime container for
# `runtime: docker`. One OS user (created at `up` time from
# AGENT_USER) runs the sidecar AND the spawned CLIs — the existing
# self-user spawn path; no sudo runas chain, no sudoers. The image
# carries no credentials: `bsec docker up` mounts a seed dir with
# host CLI auth + the gitserver key at /run/blue-seed.
#
# The build context is staged by `bsec docker build` at
# docker/agent/.context/:  blue/ = repo sources (blue-agent,
# devin-acp, claude-acp, echo-acp, opencode-acp, blue-utils),
# libexec/ = the bsec wrapper scripts, bin/ = optional staged
# binaries (a Linux `devin` CLI).

ARG UBUNTU=ubuntu:24.04
# Pinned (not :latest) so the copied binary — and every layer above
# it — stays deterministic and cache-stable.
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.5
FROM node:22-bookworm-slim AS node
FROM ${UV_IMAGE} AS uv
FROM ${UBUNTU}

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      git openssh-client gosu sudo ca-certificates curl jq \
      python3 python3-venv \
 && rm -rf /var/lib/apt/lists/*

# node LTS (npm + corepack) copied from the official image; uv from
# its distroless image.
COPY --from=node /usr/local /usr/local
COPY --from=uv /uv /usr/local/bin/uv

# Layer order: everything that does not depend on the repo sources
# comes first, so a source-only change re-runs just the venv install
# and the steps after it. The `--mount=type=cache` caches need
# BuildKit; `bsec docker build` strips them when buildx is missing.

# Claude CLI — the agent SDK spawns it via the libexec wrapper.
# Override with --build-arg CLAUDE_CODE_PKG=<pkg>@<version> to pin.
# The npm cache lives in the cache mount, outside the layer.
ARG CLAUDE_CODE_PKG=@anthropic-ai/claude-code
RUN --mount=type=cache,target=/root/.npm \
    npm install -g "$CLAUDE_CODE_PKG" \
 && corepack enable pnpm 2>/dev/null || true

# Optional staged binaries (Linux `devin` CLI via
# `bsec docker build --devin-bin`) — only needs .context/bin, so the
# download stays cached across source changes.
ARG DEVIN_VERSION=3000.13.4
ARG DEVIN_LOCAL_BINARY=0
COPY .context/bin/ /opt/blue-stage/bin/
COPY install_devin.sh /opt/blue-stage/install_devin.sh
RUN bash /opt/blue-stage/install_devin.sh "$DEVIN_VERSION" "$DEVIN_LOCAL_BINARY" /opt/blue-stage/bin/devin \
 && rm -rf /opt/blue-stage

# The spawn wrappers — same files `bsec user add` installs on the
# host; the self-user branches make them work without sudo here.
# Rendered from stable templates, so they sit above the sources.
COPY .context/libexec/ /usr/local/libexec/blue-agent/
RUN chmod 755 /usr/local/libexec/blue-agent/*

# Repo sources staged by `bsec docker build`.
COPY .context/blue /opt/blue

# Sidecar venv: blue-agent[server] + its sibling deps resolved from
# the local copies (they are not on PyPI). The uv cache mount keeps
# the downloaded wheels across rebuilds; UV_LINK_MODE=copy because
# the cache is a separate filesystem from the venv.
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_LINK_MODE=copy uv venv /opt/blue/venv \
 && UV_LINK_MODE=copy uv pip install --python /opt/blue/venv/bin/python \
      /opt/blue/devin-acp /opt/blue/claude-acp \
      /opt/blue/echo-acp /opt/blue/opencode-acp \
      -e "/opt/blue/blue-agent[server]"

# blue-utils on PATH (git-branch-commit/-close + agent-skel — the
# lifecycle scripts call them).
RUN install -m 755 /opt/blue/blue-utils/scripts/git-* \
      /opt/blue/blue-utils/scripts/agent-skel /usr/local/bin/

COPY entrypoint.sh /usr/local/bin/blue-agent-entrypoint
RUN chmod 755 /usr/local/bin/blue-agent-entrypoint

EXPOSE 8767
ENTRYPOINT ["/usr/local/bin/blue-agent-entrypoint"]
