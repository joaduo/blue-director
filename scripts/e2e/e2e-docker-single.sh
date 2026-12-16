#!/usr/bin/env bash
# e2e-docker-single.sh — the testbed lane: boot env `leg` inside the
# docker-single fat container and gate it. Thin wrapper over the
# shared machinery in docker/docker-single/stack.sh — every command
# and option passes through unchanged; the lane only pins the env
# name and its historical web publication.
#
#   scripts/e2e/e2e-docker-single.sh up && .../e2e-docker-single.sh smoke
#
# Commands: build, up [--multi], smoke, smoke-multi, reload,
# reset [--multi], down, clean, shell, exec CMD..., status, logs [SVC]
# Options: --context NAME, --git MODE, --git-port N, --seed FILE,
#          --ssh-identity F (see stack.sh --help)
#
# Named envs drive the same stack through bdocker instead
# (agent.env_mode: docker-single). Full reference:
# docs/operations/docker-single-testbed.md.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

exec "$ROOT/docker/docker-single/stack.sh" \
  --env leg --publish 127.0.0.1:18022 "$@"
