"""The one declarative service table.

Every operation derives from ``SERVICES``: lookup (key / alias / keeper
role), group expansion, dependency order (start) and its reverse (stop),
status rows and health probes. Service-specific behaviour lives in the
``runtime`` × ``scope`` dimensions, not in scattered conditionals.

    key        alias  runtime  scope   keeper role            health
    pkeeper    pk     host     shared  port-keeper            /healthz
    stt        stt    host     shared  stt-server             /health
    gitserver  git    docker   shared  blue-gitserver         -
    android    and    host     shared  - (adb-reverse sup.)   - (optional)
    secagent   sec    docker   env     blue-agent-secretary   /docs
    director   dr     docker   env     blue-director          /health
    workers    dk     docker   env     blue-agent-<user>      /docs
    smsclient  sms    docker   env     blue-sms-client        - (optional)
    telegram   tg     docker   env     blue-telegram-client   - (optional)
    voice      vo     host     env     voice-server           /health
    client     web    host     env     blue-web-client        /
    hud        hud    host     env     blue-hud               /
    tail       tailscale host  env     - (tailnet mounts)     - (optional)

Rows are listed in dependency order; ``after`` makes the edges explicit
so ``ordered()`` can be verified (and reordering the table can't silently
break startup).
"""
from __future__ import annotations

from dataclasses import dataclass


class ServiceError(ValueError):
    """Unknown service token or invalid selection."""


@dataclass(frozen=True)
class Service:
    key: str
    alias: str
    runtime: str        # host | docker
    scope: str          # shared | env
    role: str           # Port Keeper role ("" = no single keeper port)
    health: str         # HTTP path probed on 127.0.0.1:<port>, "" = none
    optional: bool      # not part of a default `up` unless enabled
    after: tuple = ()   # keys that must be up first
    legacy: str = ""    # run_blue_director.sh service key (host services)
    container: str = "" # container-name template ({env} placeholder)


SERVICES: tuple[Service, ...] = (
    Service("pkeeper", "pk", "host", "shared", "port-keeper", "/healthz",
            False, (), legacy="pk"),
    Service("stt", "stt", "host", "shared", "stt-server", "/health",
            False, ("pkeeper",), legacy="stt"),
    Service("gitserver", "git", "docker", "shared", "blue-gitserver", "",
            False, ("pkeeper",), container="blue-gitserver"),
    # The adb-reverse supervisor (`bsec android`) — shared plumbing:
    # one instance carries the phone's fixed device-side port onto the
    # selected env's registered sms port. Optional: an env selects it
    # via env_services or `-s and`; `bsec smsclient up` self-heals it
    # either way. Env teardown never stops it.
    Service("android", "and", "host", "shared", "", "",
            True, ("pkeeper",)),
    # The shared/private sidecar (blue-agent serve). Host-mode envs
    # always ride it — shared mode resolves the dev env's record.
    # Docker-multi never participates it; explicit `-s wk` / `-k wk`
    # still reach it through the host delegation.
    Service("sidecar", "wk", "host", "env", "blue-agent", "/docs",
            False, ("pkeeper",), legacy="wk"),
    Service("secagent", "sec", "docker", "env", "blue-agent-secretary", "/docs",
            False, ("pkeeper", "gitserver"), container="blue-secagent-{env}"),
    Service("director", "dr", "docker", "env", "blue-director", "/health",
            False, ("pkeeper", "gitserver", "secagent"),
            container="blue-director-{env}"),
    Service("workers", "dk", "docker", "env", "", "/docs",
            False, ("pkeeper", "gitserver")),
    # The env's own SMS client — its compose project lives outside
    # `bsec docker up` (`bsec smsclient up --env` owns it); the keeper
    # role holds the env's app listen port (localhost-published —
    # the phone reaches it via `adb reverse`).
    Service("smsclient", "sms", "docker", "env", "blue-sms-client", "",
            True, ("pkeeper",), container="blue-sms-{env}"),
    # The env's own Telegram client — its compose project lives outside
    # `bsec docker up` (`bsec telegram up --env` owns it); the keeper
    # role only holds the env's TELEGRAM_BOT_TOKEN.
    Service("telegram", "tg", "docker", "env", "blue-telegram-client", "",
            True, ("pkeeper",), container="blue-telegram-{env}"),
    Service("voice", "vo", "host", "env", "voice-server", "/health",
            False, ("pkeeper", "stt", "director"), legacy="vo"),
    Service("client", "web", "host", "env", "blue-web-client", "/",
            False, ("director",), legacy="web"),
    Service("hud", "hud", "host", "env", "blue-hud", "/",
            True, ("director",), legacy="hud"),
    # Tailscale Serve publication — a control service like `docker`: the
    # mounts live in tailscaled, so ops forward to the host launcher's
    # `tail` key (-s publish / -r republish / -k unpublish / -S mounts).
    # Last so mounts are (re)applied after the backends are up.
    Service("tail", "tailscale", "host", "env", "", "",
            True, (), legacy="tail"),
)

BY_KEY = {s.key: s for s in SERVICES}

# Group tokens. `env` never includes shared infrastructure (unless the
# env's env_services config adds it); `all` does — destructive ops on
# it still refuse services another user owns.
GROUPS = {
    "env": tuple(s.key for s in SERVICES if s.scope == "env"),
    "shared": tuple(s.key for s in SERVICES if s.scope == "shared"),
    "all": tuple(s.key for s in SERVICES),
}

# Extra accepted spellings — host launcher keys that map onto a
# Docker-first service.
EXTRA_ALIASES = {
    "agent": "director",          # host launcher key for the director
    "worker": "workers",
}


def lookup(token: str) -> str:
    """key | alias | keeper role | host launcher spelling -> service key."""
    t = token.strip()
    for s in SERVICES:
        if t in (s.key, s.alias) or (s.role and t == s.role):
            return s.key
    if t in EXTRA_ALIASES:
        return EXTRA_ALIASES[t]
    known = ", ".join(f"{s.key}({s.alias})" for s in SERVICES)
    raise ServiceError(
        f"unknown service '{t}' — known: {known}; groups: {', '.join(GROUPS)}"
    )


def split_list(values) -> list[str]:
    """['dr,web', 'sec'] -> ['dr', 'web', 'sec'] (comma or space lists)."""
    out: list[str] = []
    for v in values or ():
        out += [t for t in v.replace(" ", ",").split(",") if t]
    return out


def expand(values, env_keys=None) -> tuple[list[str], set[str]]:
    """Expand LIST tokens into service keys in table (= dependency)
    order. Returns (keys, groups_named) — callers treat explicitly named
    keys and group-derived keys differently (e.g. `-s env` skips
    disabled optional services, `-s sms` starts it anyway).

    ``env_keys`` replaces the `env` group (and the env half of `all`)
    when the env's config declares ``env_services``."""
    keys: set[str] = set()
    groups: set[str] = set()
    for tok in split_list(values):
        if tok in GROUPS:
            groups.add(tok)
            if env_keys is not None and tok in ("env", "all"):
                keys.update(env_keys)
                if tok == "all":
                    keys.update(GROUPS["shared"])
            else:
                keys.update(GROUPS[tok])
        else:
            keys.add(lookup(tok))
    return [s.key for s in SERVICES if s.key in keys], groups


def expand_env_list(tokens) -> list[str]:
    """Resolve an ``env_services`` list into service keys — same
    vocabulary as CLI tokens (keys, aliases, roles) plus the `shared`
    and `all` group tokens. `env` is self-referential and rejected."""
    keys: set[str] = set()
    for tok in split_list(tokens):
        if tok == "env":
            raise ServiceError(
                "env_services: 'env' is self-referential — list the "
                "env's services explicitly")
        if tok in GROUPS:
            keys.update(GROUPS[tok])
        else:
            keys.add(lookup(tok))
    return [s.key for s in SERVICES if s.key in keys]


def explicit(values) -> set[str]:
    """Keys named individually (not via a group)."""
    return {lookup(t) for t in split_list(values) if t not in GROUPS}


def ordered(keys) -> list[str]:
    """Topological order honouring ``after`` (stable on table order)."""
    want = set(keys)
    done: list[str] = []
    seen: set[str] = set()

    def visit(k: str, stack: tuple = ()) -> None:
        if k in seen:
            return
        if k in stack:
            raise ServiceError(f"dependency cycle: {' -> '.join(stack + (k,))}")
        for dep in BY_KEY[k].after:
            if dep in want:
                visit(dep, stack + (k,))
        seen.add(k)
        done.append(k)

    for s in SERVICES:
        if s.key in want:
            visit(s.key)
    return done


def stop_order(keys) -> list[str]:
    return list(reversed(ordered(keys)))


def container_name(key: str, env: str) -> str:
    tpl = BY_KEY[key].container
    return tpl.format(env=env) if tpl else ""
