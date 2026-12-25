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
# sidecar (workers), secagent (secretary sessions — devin/claude/echo/
# opencode ACP bundles are installed into the repo venv by `uv sync`), the
# Port Keeper daemon (vault on /data), an in-container gitserver
# (sshd + git-serve, bare repos on /data/git), tailscaled (userspace
# networking — no /dev/net/tun or NET_ADMIN needed) and the built
# Blue Client. Multi-user capable via BLUE_INNER_USERS=multi (the
# docker-single host-multi provisioning lane).
#
# Thin on top of docker/release/Dockerfile.base
# (`ghcr.io/<owner>/blue-director-base`): the base already carries the
# OS packages, toolchain pins, service accounts, the /data symlink
# layout and ALL baked dependencies (the repo + port-keeper venvs, the
# port-keeper uv tool, blueclient/node_modules). This file COPYs the
# current source over /opt/blue — the .dockerignore'd dep dirs
# (.venv*, node_modules, dist) are absent from the context, so the
# baked dirs survive the COPY — re-syncs only the ecosystems whose
# lockfile drifted from the base bake (sha256 fingerprints under
# /opt/base-locks), rebuilds the web bundle and re-installs the
# release scripts. Source-only releases skip dependency installation
# entirely.
#
# Build context is the REPO ROOT:
#   docker build -f docker/release/Dockerfile -t blue-director .
# Override the base with --build-arg BASE_IMAGE=<ref>
# (`docker/release/stack.sh --base-image <ref> build`).
# See docs/operations/release-image.md.

ARG BASE_IMAGE=ghcr.io/joaduo/blue-director-base:latest
FROM ${BASE_IMAGE}
# Re-declared so the resolved base lands on the OCI label below —
# `docker inspect` then ties a release image to the base it grew from.
ARG BASE_IMAGE
LABEL org.opencontainers.image.base.name="${BASE_IMAGE}"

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

# The checkout, baked at /opt/blue over the base's copy (context =
# repo root, filtered by the root .dockerignore). Files present in the
# context are replaced; the dep dirs the context doesn't carry
# (.venv, port-keeper/.venv, blueclient/node_modules) keep the base's
# baked contents. Baked blue-owned: `uv run` probes the project dir
# for writability on every invocation.
COPY --chown=1000:1000 . /opt/blue
WORKDIR /opt/blue

# Conditional dependency refresh — each ecosystem re-syncs only when
# its lockfile's sha256 differs from the digest the base recorded
# under /opt/base-locks (a missing digest file counts as drift, so
# building FROM an older/unstamped base stays correct, just slower).
# The project venvs install the repo's own packages editable, so
# source-only changes need no sync. `uv tool install` is the exception:
# it bakes a NON-editable wheel of port-keeper — always re-run it
# (cheap, uv-cache-hot) so the `port-keeper` entry points track source.
RUN new="$(sha256sum uv.lock | awk '{print $1}')" \
 && if [ "$new" = "$(cat /opt/base-locks/uv.lock.sha256 2>/dev/null)" ]; then \
      echo ">> uv.lock unchanged — repo .venv reused from base"; \
    else \
      echo ">> uv.lock drifted from base — uv sync"; \
      uv sync; \
    fi \
 && new="$(sha256sum port-keeper/uv.lock | awk '{print $1}')" \
 && if [ "$new" = "$(cat /opt/base-locks/port-keeper-uv.lock.sha256 2>/dev/null)" ]; then \
      echo ">> port-keeper/uv.lock unchanged — .venv reused from base"; \
    else \
      echo ">> port-keeper/uv.lock drifted from base — uv sync"; \
      (cd port-keeper && uv sync); \
    fi \
 && uv tool install --force ./port-keeper \
 && new="$(sha256sum blueclient/package-lock.json | awk '{print $1}')" \
 && if [ "$new" = "$(cat /opt/base-locks/blueclient-package-lock.json.sha256 2>/dev/null)" ]; then \
      echo ">> blueclient/package-lock.json unchanged — node_modules reused from base"; \
    else \
      echo ">> blueclient/package-lock.json drifted from base — npm ci"; \
      (cd blueclient && npm ci); \
    fi \
 && chown -R blue:blue /opt/blue

# Production web bundle — the launcher serves it via Caddy
# (`--web-server caddy`, config in docker/release/Caddyfile); app code
# tracks source, so this always rebuilds (the dep install above is
# what it skips when the lockfile held).
RUN cd blueclient && npm run build \
 && chown -R blue:blue /opt/blue/blueclient

# In-container orchestration (kept in the repo so the image tracks
# it; also copied onto PATH for `docker exec` ergonomics) + the git-*
# tool copies — all cheap installs refreshed on every release build,
# so these source-tracked files never go stale with the base.
RUN install -m 755 docker/release/entrypoint.sh /usr/local/bin/blue-director-entrypoint \
 && install -m 755 docker/release/setup.sh /usr/local/bin/blue-setup \
 && install -m 755 docker/release/provision.sh /usr/local/bin/blue-provision \
 && install -m 755 docker/release/launch.sh /usr/local/bin/blue-launch \
 && install -m 755 docker/release/sync.sh /usr/local/bin/blue-sync \
 && install -m 755 docker/release/sudo-apply.sh /usr/local/bin/blue-sudo-apply \
 && install -m 755 blue-utils/scripts/git-* -t /usr/local/bin/

# 5177 web client · 8766 director · 8011 gitserver sshd (optional
# publication). 3000 Port Keeper is intentionally NOT exposed.
EXPOSE 5177 8766 8011
VOLUME ["/data"]
ENTRYPOINT ["/usr/local/bin/blue-director-entrypoint"]
CMD ["serve"]
