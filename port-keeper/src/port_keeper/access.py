"""Browser-origin check for the daemon.

The daemon listens on loopback, so the peer address cannot tell callers
apart; the `Origin` header a browser attaches can. A request with an
Origin whose host is not allowed is refused; a request without one
(the CLI, the Python client, curl) is not checked.
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from .settings import ALLOW_ORIGIN_ENV_VAR

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def allowed_hosts() -> list[str]:
    raw = os.environ.get(ALLOW_ORIGIN_ENV_VAR, "")
    return [p.strip().lower() for p in raw.split(",") if p.strip()]


def host_allowed(host: str, allowed: list[str]) -> bool:
    """Entries: an exact host, `.suffix` for a domain and its
    subdomains, or `*`. Loopback names always pass."""
    host = host.lower().rstrip(".")
    if host in LOOPBACK_HOSTS:
        return True
    for entry in allowed:
        if entry == "*" or entry == host:
            return True
        if entry.startswith(".") and (host == entry[1:] or host.endswith(entry)):
            return True
    return False


def origin_allowed(origin: str | None) -> bool:
    """No Origin header → allowed; scheme and port are ignored; an
    opaque (`null`) or unparsable origin is refused."""
    if origin is None:
        return True
    try:
        host = urlsplit(origin).hostname
    except ValueError:
        return False
    return bool(host) and host_allowed(host, allowed_hosts())
