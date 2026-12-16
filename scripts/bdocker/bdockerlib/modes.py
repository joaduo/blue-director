"""The single env-mode router — reads ``agent.env_mode`` + the
``runtime:`` keys and names the launch shape exactly once. Every env
surface (``bdocker`` directly, the ``bdirector`` alias, doctor's
checks) resolves the mode here; the host launcher's own
``docker_detect`` remains only as the fallback for direct invocation.

Modes (docs/operations/deployment-modes.md):

- ``docker-single`` — declared ``agent.env_mode: docker-single``: the
  whole env is one fat container owned by bdocker.
- ``docker-multi``  — any ``runtime: docker`` on ``agent.secretary`` /
  ``agent.secretary.user`` / ``agent_users.<u>``: compose for the
  docker services, blauncher for the host windows.
- ``host-multi``    — no docker runtimes, but isolated accounts are
  configured (``agent.runner.agent_users`` host entries and/or
  ``agent.secretary.user``): the whole env delegates to ``blauncher
  --multi-user``.
- ``host-single``   — everything else: the whole env delegates to
  ``blauncher --single-user`` (one uid runs it all).
"""
from __future__ import annotations

from . import config

HOST_SINGLE = "host-single"
HOST_MULTI = "host-multi"
DOCKER_MULTI = "docker-multi"
DOCKER_SINGLE = "docker-single"

MODES = (HOST_SINGLE, HOST_MULTI, DOCKER_MULTI, DOCKER_SINGLE)

DECLARED = {DOCKER_SINGLE}


def dockerized(cfg) -> bool:
    """Any ``runtime: docker`` — director, secagent, or a worker."""
    return (config.secretary_runtime(cfg) == "docker"
            or config.secagent_runtime(cfg) == "docker"
            or bool(config.docker_workers(cfg)))


def isolated(cfg) -> bool:
    """Dedicated OS accounts configured: host agent_users or an
    ``agent.secretary.user`` block — the host-multi shape."""
    return bool(config.host_workers(cfg)) or bool(config.secretary_user(cfg))


def resolve_mode(cfg) -> str:
    """The env's launch shape. ``agent.env_mode`` is authoritative when
    declared (only ``docker-single`` exists today); otherwise the
    runtime keys decide: docker anywhere → docker-multi, isolated
    accounts → host-multi, else host-single."""
    declared = config.env_mode(cfg)
    if declared:
        if declared not in DECLARED:
            raise ValueError(
                f"unknown agent.env_mode {declared!r} "
                f"(known: {', '.join(sorted(DECLARED))}; absent = "
                "auto-detect from runtime:/agent_users keys)")
        return declared
    if dockerized(cfg):
        return DOCKER_MULTI
    if isolated(cfg):
        return HOST_MULTI
    return HOST_SINGLE
