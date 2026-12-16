"""Request authentication for the blue-agent sidecar.

Internal service: only Bearer auth — callers (the secretary, via the
PortKeeper ``blue-secretary/<env>/blue-agent`` grant) present the
sidecar's access token. Resolution order is file → env → keeper: a
seeded ``credentials.json`` (``/run/blue-seed/`` in docker, overridable
via ``BLUE_CREDENTIALS_FILE``), then ``PKEEPER_ACCESS_TOKEN``, then the
keeper's ``/credentials`` endpoint using the service identity
(``PKEEPER_IDENTITY`` / ``PKEEPER_IDENTITY_KEY`` env, else the seeded
``identity`` / ``identity_key`` — docker injects no identity envs)
and ``PKEEPER_SERVER_URL``. No credential anywhere → every non-public
request is refused (fail closed). Open mode is explicit only:
``blue-agent serve --no-auth`` / ``BLUE_AGENT_NO_AUTH=1`` (dev/tests).

This module is a compact vendor of the bluedirector equivalent — the
blue-agent package must stay importable without the parent repo.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import urllib.request
from urllib.error import HTTPError

log = logging.getLogger(__name__)

AUTH_PUBLIC_PATHS = frozenset(
    {"/", "/health", "/healthz", "/docs", "/redoc", "/openapi.json"}
)

CREDENTIALS_FILE_ENV = "BLUE_CREDENTIALS_FILE"
DEFAULT_CREDENTIALS_PATH = "/run/blue-seed/credentials.json"
NO_AUTH_ENV = "BLUE_AGENT_NO_AUTH"


def no_auth_requested(env: "dict | None" = None) -> bool:
    """True when the explicit open-mode opt-out is set."""
    env = os.environ if env is None else env
    return env.get(NO_AUTH_ENV, "").lower() in ("1", "true", "yes")


def _seeded(env: dict) -> dict:
    """The container's frozen credentials file ({} when absent)."""
    path = env.get(CREDENTIALS_FILE_ENV) or DEFAULT_CREDENTIALS_PATH
    try:
        with open(path) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _identity_parts(env: dict) -> "tuple[str, str, str] | None":
    """``(group, env, role)`` — ``PKEEPER_IDENTITY`` first, then the
    seeded credentials' ``identity``."""
    raw = env.get("PKEEPER_IDENTITY") or _seeded(env).get("identity") or ""
    parts = tuple(str(raw).split("/"))
    return parts if len(parts) == 3 and all(parts) else None  # type: ignore[return-value]


def identity_key(env: "dict | None" = None) -> "str | None":
    """The keeper identity key — seeded ``identity_key`` first (docker
    director/secagent), then ``PKEEPER_IDENTITY_KEY``."""
    env = os.environ if env is None else env
    seeded = _seeded(env).get("identity_key")
    if isinstance(seeded, str) and seeded:
        return seeded
    return env.get("PKEEPER_IDENTITY_KEY") or None


def own_token(env: dict | None = None) -> str | None:
    """This service's access token — seeded file first, then
    ``PKEEPER_ACCESS_TOKEN``, then a self-read via
    ``POST /credentials`` with the injected identity key."""
    env = os.environ if env is None else env
    seeded = _seeded(env).get("own_access_token")
    if seeded:
        return seeded
    injected = env.get("PKEEPER_ACCESS_TOKEN")
    if injected:
        return injected
    key = identity_key(env)
    parts = _identity_parts(env)
    if not key or not parts:
        return None
    url = (
        env.get("PKEEPER_SERVER_URL") or "http://127.0.0.1:3000"
    ).rstrip("/")
    req = urllib.request.Request(
        f"{url}/credentials",
        data=json.dumps(
            dict(zip(("group", "env", "role"), parts))
        ).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            return json.loads(res.read())["value"]
    except Exception as exc:
        log.warning("port-keeper self token fetch failed: %s", exc)
        return None


def _credential(
    group: str, env: str, role: str, name: str, env_map: dict
) -> "str | None":
    seeded = (_seeded(env_map).get("secrets") or {}).get(name)
    if seeded:
        return seeded
    injected = env_map.get(name)
    if injected:
        return injected
    key = identity_key(env_map)
    if not key:
        return None
    url = (
        env_map.get("PKEEPER_SERVER_URL") or "http://127.0.0.1:3000"
    ).rstrip("/")
    req = urllib.request.Request(
        f"{url}/credentials",
        data=json.dumps(
            {"group": group, "env": env, "role": role, "name": name}
        ).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            return json.loads(res.read())["value"]
    except HTTPError as exc:
        # 403/404 are expected misses (unset here, or no shared grant)
        # — the caller falls back; only log real failures.
        if exc.code not in (403, 404):
            log.warning("port-keeper secret %s/%s/%s:%s fetch failed: %s",
                        group, env, role, name, exc)
        return None
    except Exception as exc:
        log.warning("port-keeper secret %s fetch failed: %s", name, exc)
        return None


# Env holding the canonical copy of each role's named secrets.
SHARED_ENV = "shared"
# The secretary instance's role and the named secrets only it exports
# (its GitHub push identity — `gh` reads GH_TOKEN natively). Workers
# must never hold GitHub access, so these never join the shared list.
SECRETARY_ROLE = "blue-agent-secretary"
SECRETARY_SECRETS = ("GH_TOKEN",)


def own_role(env: "dict | None" = None) -> "str | None":
    """This service's keeper role — ``PKEEPER_IDENTITY`` first, then
    the seeded credentials' ``identity``."""
    env = os.environ if env is None else env
    parts = _identity_parts(env)
    return parts[2] if parts else None


def export_secrets(
    *names: str,
    env: "dict | None" = None,
    shared_role: "str | None" = None,
) -> None:
    """Fetch this service's named secrets and ``setdefault`` them into
    the process env — inherited local.env values win during the
    migration window.

    Lookup per name: the own role first (a per-env override), then
    the canonical copy on ``<group>/shared/<role>`` (``shared_role``
    overrides the role — ``blue-agent-secretary`` reads the
    ``blue-agent`` copy). The keeper authorizes the shared read iff
    the registry grants it (``g/shared/<role>:*``).

    Keep in sync with ``bluedirector/keeper.py::export_secrets`` —
    ``tests/test_keeper_secrets.py`` (repo root) runs both against
    one fake keeper."""
    env = os.environ if env is None else env
    ident = _identity_parts(env)
    have_ident = ident is not None
    parts = ident or ("", "", "")
    if have_ident:
        shared = (parts[0], SHARED_ENV, shared_role or parts[2])
    for name in names:
        # File/env answer even without an identity — docker sidecars
        # resolve named secrets purely from the seed + passthrough.
        value = _credential(*parts, name, env)
        if not value and have_ident and shared != parts:
            value = _credential(*shared, name, env)
        if value:
            env.setdefault(name, value)


def boot_auth_warning(env: "dict | None" = None) -> "str | None":
    """The loud-startup message for a docker sidecar with no
    resolvable credential: no seeded/injected access token and no
    identity key to self-read one — the gate fails closed and every
    non-public request gets 401. None when auth is wired (or outside
    docker)."""
    env = os.environ if env is None else env
    if env.get("BLUE_AGENT_DOCKER") != "1" or no_auth_requested(env):
        return None
    seeded = _seeded(env)
    if seeded.get("own_access_token") or env.get("PKEEPER_ACCESS_TOKEN"):
        return None
    if identity_key(env) and _identity_parts(env):
        return None
    return (
        "AUTH UNAVAILABLE: no seeded own_access_token and no PortKeeper "
        "identity key (seeded identity_key or PKEEPER_IDENTITY_KEY) — "
        "every non-public request is refused (401) unless "
        f"{NO_AUTH_ENV}=1 is set"
    )


class AuthGate:
    """ASGI middleware — Bearer-only request authentication.

    Fails closed: with no resolvable token every non-public request
    gets 401 (HTTP) / close 4401 (WS) — a lazy ``tokens`` callable
    keeps retrying, so requests succeed once the keeper answers.
    ``open=True`` (explicit ``--no-auth``) is the only allow-all."""

    def __init__(self, app, tokens=(), open: bool = False):
        self.app = app
        self.open = open
        # Callable → resolved per request: the keeper may not be
        # answering yet when this process boots.
        self._token_fn = tokens if callable(tokens) else None
        self.tokens = (
            () if callable(tokens) else tuple(t for t in tokens if t)
        )

    def _current_tokens(self) -> "tuple[str, ...]":
        if self._token_fn is not None:
            got = self._token_fn()
            self.tokens = tuple(t for t in (got or ()) if t)
        return self.tokens

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or "/"
        allowed = self.open or path in AUTH_PUBLIC_PATHS
        if not allowed:
            tokens = self._current_tokens()
            authorization = None
            for key, value in scope.get("headers") or ():
                if key == b"authorization":
                    authorization = value.decode("latin-1")
                    break
            bearer = ""
            if authorization:
                scheme, _, cred = authorization.partition(" ")
                if scheme.lower() == "bearer":
                    bearer = cred
            allowed = bool(bearer) and any(
                hmac.compare_digest(bearer.encode(), t.encode())
                for t in tokens
            )
        if allowed:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4401})
            return
        body = b'{"detail":"authentication required"}'
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
