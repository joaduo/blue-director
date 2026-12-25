# blue-director — the per-env director runtime container for
# `agent.secretary.runtime: docker`. One OS user (created at `up`
# time with the host user's UID/GID so the bind-mounted home stays
# writable) runs ONLY the director (`python -m bluedirector
# serve`): the voice server, STT, the web client and Port Keeper
# stay on the host — reached through the host gateway. Agent
# sidecars (env + per-user containers) are reached over the shared
# `blue-agent` network; the gitserver is the canonical remote for
# the scratch workspace at /srv/blue/git (a named volume).
#
# The image carries no credentials: `bsec docker up`
# mounts a read-only seed dir with the gitserver key at
# /run/blue-seed, the read-only config dir at
# /home/secretary/.config/blue-director (the env's local.env is
# sourced by the entrypoint), and the env's secretary home as a
# bind mount at its host path.
#
# The build context is staged by `bsec docker build --secretary` at
# docker/director/.context/: blue/ = the repo root's pyproject.toml +
# uv.lock, blue-agent/, bluedirector/ and blue-utils/ — the same
# sources the host venv resolves (they are not on PyPI); manifests/ =
# just pyproject.toml + uv.lock + each local package's pyproject.toml
# at the same relative paths, so the dependency layer is cached
# across source-only changes.

ARG UBUNTU=ubuntu:24.04
# Pinned (not :latest) so the copied binary — and every layer above
# it — stays deterministic and cache-stable.
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.5
FROM ${UV_IMAGE} AS uv
FROM ${UBUNTU}

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      git openssh-client gosu ca-certificates curl jq \
      python3 ffmpeg gcc libc6-dev \
 && rm -rf /var/lib/apt/lists/*

# uv from its distroless image — `uv sync` provisions the managed
# interpreter the project requires (>=3.15) at build time.
COPY --from=uv /uv /usr/local/bin/uv

# The project venv: all of pyproject's runtime deps + the editable
# blue-agent source. bluedirector itself is not a packaged install —
# the entrypoint puts /opt/blue on PYTHONPATH like the host
# launcher does ($ROOT).
# The managed interpreter lands in a world-readable dir — uv's
# default install dir is $HOME/.local/share/uv (=/root at build,
# untraversable by the director user at runtime).
ENV UV_LINK_MODE=copy \
    UV_PYTHON_INSTALL_DIR=/opt/uv-python

# 1) Dependencies only, from the manifests (pyproject + uv.lock +
#    the local packages' pyproject.toml) — the local path packages
#    are skipped, so this layer only re-runs when a manifest changes.
#    The `--mount=type=cache` caches need BuildKit; `bsec docker
#    build` strips them when buildx is missing.
COPY .context/manifests /opt/blue
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --project /opt/blue --frozen --no-dev \
      --no-install-project \
      --no-install-package blue-agent \
      --no-install-package devin-acp \
      --no-install-package claude-acp \
      --no-install-package echo-acp \
      --no-install-package opencode-acp

# 2) Repo sources staged by `bsec docker build --secretary` — the
#    project root layout, so `uv sync --frozen` resolves exactly the
#    host's locked set; this sync only adds the editable local
#    packages on top of the cached dependency layer.
COPY .context/blue /opt/blue
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --project /opt/blue --frozen --no-dev
RUN install -m 755 /opt/blue/blue-utils/scripts/git-* \
      /usr/local/bin/ 2>/dev/null || true
# The managed-worker repo actor (docker_git: secagent): blue-repo +
# agent-skel for checkout-time rules injection.
RUN install -m 755 /opt/blue/scripts/repo/blue-repo \
      /opt/blue/blue-utils/scripts/agent-skel \
      /usr/local/bin/

COPY entrypoint.sh /usr/local/bin/blue-director-entrypoint
RUN chmod 755 /usr/local/bin/blue-director-entrypoint

EXPOSE 8766
ENTRYPOINT ["/usr/local/bin/blue-director-entrypoint"]
