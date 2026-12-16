"""Browser-origin gate shared by the secretary and voice servers.

The servers listen on loopback only; remote devices reach them through
a reverse proxy on the same machine (Tailscale Serve), so the peer
address says nothing about who is calling. What a server can check is
the `Origin` header a browser attaches: a WebSocket has no same-origin
rule, so without this any web page could open `/events` and prompt
the agent.

A request with an `Origin` whose host is not allowed is refused. A
request without `Origin` (the Android app, the voice server's bus
client, curl, tools) passes — this is a browser protection, not client
authentication.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import os
from urllib.parse import parse_qs, urlsplit

DIRECTOR_ALLOW_ORIGIN_ENV_VAR = "BLUE_DIRECTOR_ALLOW_ORIGIN"
VOICE_ALLOW_ORIGIN_ENV_VAR = "VOICE_SERVER_ALLOW_ORIGIN"

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def env_list(name: str) -> "list[str]":
    """Comma-separated env var → lowercased entries, blanks dropped."""
    raw = os.environ.get(name, "")
    return [p.strip().lower() for p in raw.split(",") if p.strip()]


def host_allowed(host: str, allowed: "list[str]") -> bool:
    """`allowed` entries: an exact host (IP or domain), `.suffix` for a
    domain and its subdomains, or `*`. Loopback names always pass."""
    host = host.lower().rstrip(".")
    if host in LOOPBACK_HOSTS:
        return True
    for entry in allowed:
        if entry == "*" or entry == host:
            return True
        if entry.startswith(".") and (
            host == entry[1:] or host.endswith(entry)
        ):
            return True
    return False


def origin_allowed(origin: "str | None", allowed: "list[str]") -> bool:
    """No Origin header → allowed. Scheme and port are ignored; an
    opaque origin (`null`) or an unparsable one is refused."""
    if origin is None:
        return True
    try:
        host = urlsplit(origin).hostname
    except ValueError:
        return False
    return bool(host) and host_allowed(host, allowed)


class OriginGate:
    """ASGI middleware — plain ASGI so it also covers `websocket`
    scopes, which FastAPI's `@app.middleware("http")` does not.

    The list is read from the environment on each request, so tests
    (and a reloaded server) see the current value.
    """

    def __init__(self, app, env_var: str):
        self.app = app
        self.env_var = env_var

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        origin = None
        for key, value in scope.get("headers") or ():
            if key == b"origin":
                origin = value.decode("latin-1")
                break
        if origin_allowed(origin, env_list(self.env_var)):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            # Closing before accept makes the server answer the
            # handshake with HTTP 403.
            await send({"type": "websocket.close", "code": 1008})
            return
        body = b'{"detail":"origin not allowed"}'
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


AUTH_PUBLIC_PATHS = frozenset(
    {
        "/",
        "/health",
        "/healthz",
        "/docs",
        "/redoc",
        "/openapi.json",
        "/version",
        "/favicon.ico",
    }
)


def _const_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def _basic_credentials(header: str) -> "tuple[str, str] | None":
    try:
        user, sep, password = (
            base64.b64decode(header).decode("utf-8").partition(":")
        )
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    return (user, password) if sep else None


class AuthGate:
    """ASGI middleware — request authentication, two client kinds:

    - **services**: `Authorization: Bearer <token>` where `token` is the
      server's own access token (peers fetch it from Port Keeper under
      a grant), or any of `tokens`. The same credential is accepted as
      the `?token=…` query param for clients that can't set headers —
      browser WebSocket APIs.
    - **clients**: `verify(user, credential)` — the daemon checks the
      client-side hash (H1); a ``None`` return (no keeper path)
      denies.

    Client credentials arrive as HTTP Basic auth or as
    `?user=…&password=…` query params (clients that can't set headers
    — WebSocket APIs). The gate fails CLOSED: with no token and no
    verify path every non-public request is refused. Open mode is
    only the explicit ``open=True`` (`BLUEDIRECTOR_NO_AUTH` /
    `--no-auth`, via `authmod.gate_kwargs`).
    """

    def __init__(
        self,
        app,
        tokens: "tuple[str, ...] | list[str]" = (),
        verify=None,
        public: "frozenset[str] | set[str]" = AUTH_PUBLIC_PATHS,
        open: bool = False,
    ):
        self.app = app
        self.tokens = tuple(t for t in tokens if t)
        self.verify = verify
        self.public = public
        self.open = open

    @property
    def enabled(self) -> bool:
        """False only in explicit open mode — an unconfigured gate
        is enabled and denies everything non-public."""
        return not self.open

    async def _check_client(self, user: str, password: str) -> bool:
        """Client credential check — keeper verify runs off the event
        loop (a ~ms loopback HTTP call)."""
        if self.verify is None:
            return False
        return bool(await asyncio.to_thread(self.verify, user, password))

    def _client_creds(self, scope) -> "tuple[str, str] | None":
        """Presented client credentials — Basic, or query params when
        no Authorization header is set (a wrong Bearer can't be
        laundered into Basic)."""
        authorization = None
        for key, value in scope.get("headers") or ():
            if key == b"authorization":
                authorization = value.decode("latin-1")
                break
        if authorization:
            scheme, _, credential = authorization.partition(" ")
            if scheme.lower() == "basic" and credential:
                return _basic_credentials(credential)
            return None
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        user = query.get("user", [""])[0]
        password = query.get("password", [""])[0]
        return (user, password) if user else None

    def _bearer_ok(self, scope) -> bool:
        for key, value in scope.get("headers") or ():
            if key == b"authorization":
                scheme, _, credential = value.decode("latin-1").partition(" ")
                return bool(
                    scheme.lower() == "bearer"
                    and credential
                    and any(_const_eq(credential, t) for t in self.tokens)
                )
        return False

    def _query_token_ok(self, scope) -> bool:
        """`?token=<service-token>` — the Bearer credential as a query
        param, for callers that can't set headers (browser WebSocket).
        Same constant-time check against `tokens`, so it grants exactly
        what Bearer would — never a client credential."""
        if not self.tokens:
            return False
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        return any(
            _const_eq(presented, t)
            for presented in query.get("token", [])
            for t in self.tokens
        )

    def _public(self, scope) -> bool:
        path = scope.get("path") or "/"
        return path in self.public or path.rstrip("/") in self.public

    async def _principal(self, scope) -> "dict | None":
        """Who is calling — stamped into ``scope["auth"]`` so routes
        can tell a verified human client (``{"kind": "client",
        "user": …}``) from a service Bearer (``"service"``) without
        re-running the check. ``"open"`` marks the explicit
        unauthenticated mode; ``"public"`` an unauthenticated hit on a
        public path. None → refuse."""
        if not self.enabled:
            return {"kind": "open", "user": None}
        if self._public(scope):
            return {"kind": "public", "user": None}
        if self._bearer_ok(scope) or self._query_token_ok(scope):
            return {"kind": "service", "user": None}
        creds = self._client_creds(scope)
        if creds is not None and await self._check_client(*creds):
            return {"kind": "client", "user": creds[0]}
        return None

    @staticmethod
    def _is_navigation(scope) -> bool:
        """True when the request is a top-level document navigation —
        `Sec-Fetch-Mode: navigate`, or an Accept that asks for HTML
        (clients without Fetch Metadata)."""
        accept = b""
        navigate = False
        for key, value in scope.get("headers") or ():
            if key == b"sec-fetch-mode":
                navigate = value == b"navigate"
            elif key == b"accept":
                accept = value
        return navigate or b"text/html" in accept

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        principal = await self._principal(scope)
        if principal is not None:
            scope["auth"] = principal
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4401})
            return
        body = b'{"detail":"authentication required"}'
        # Only advertise Basic auth to document navigations — the
        # WWW-Authenticate header makes browsers pop their native
        # login dialog, which XHR/fetch clients (the web client shows
        # its own modal) must not trigger.
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ]
        if self._is_navigation(scope):
            headers.append((b"www-authenticate", b'Basic realm="blue"'))
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": headers,
            }
        )
        await send({"type": "http.response.body", "body": body})
