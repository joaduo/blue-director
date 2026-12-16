"""PortKeeper access for bluedirector services.

Each service is launched with its own identity — ``PKEEPER_IDENTITY``
(``group/env/role``) and ``PKEEPER_IDENTITY_KEY`` — and reads what it
needs from the keeper's ``/credentials`` endpoint over HTTP:

- its own access token (the Bearer credential peers must present),
- peers' access tokens (granted via the registry's ``grants:``),
- named secrets (API keys …, granted via ``grants:`` ``g/e/r:NAME``).

``PKEEPER_SERVER_URL`` points at the daemon (default
``http://127.0.0.1:3000``). Stdlib only — the voice/director servers
import this at startup, before third-party deps are guaranteed.

Docker stacks freeze the same answers at ``bsec docker up`` time into
a ``credentials.json`` mounted read-only in the container — the
service then resolves file → env → keeper, in that order. Schema::

    {
      "identity": "group/env/role",
      "own_access_token": "…",          # what peers must Bearer
      "peer_tokens": {"role": "…"},     # granted peers' tokens
      "secrets": {"NAME": "…"},         # named secrets (flattened:
                                        # own role + shared mirror)
      "identity_key": "…"               # the role's keeper identity
                                        # key — live calls (human
                                        # client verify, unseeded
                                        # entries; director/secagent
                                        # only)
    }

The seeded ``identity`` / ``identity_key`` stand in for the
``PKEEPER_IDENTITY`` / ``PKEEPER_IDENTITY_KEY`` envs docker never
injects: entries the file doesn't cover (an unseeded secret, a peer
token) still reach the keeper live — as do human client logins, which
always verify live via ``POST /clients/verify`` (the vault never
discloses client hashes).

Failures are soft here — calls return None on a missing identity or
unreachable daemon; `auth.gate_kwargs` turns "nothing to authenticate
with" into a boot failure unless `BLUEDIRECTOR_NO_AUTH=1` is set, so
running unauthenticated is always explicit.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import urllib.request
from functools import lru_cache
from pathlib import Path
from urllib.error import HTTPError, URLError

log = logging.getLogger(__name__)

IDENTITY_ENV = "PKEEPER_IDENTITY"
IDENTITY_KEY_ENV = "PKEEPER_IDENTITY_KEY"
SERVER_URL_ENV = "PKEEPER_SERVER_URL"
ACCESS_TOKEN_ENV = "PKEEPER_ACCESS_TOKEN"
PEER_TOKEN_ENV_PREFIX = "PKEEPER_TOKEN_"
CREDENTIALS_FILE_ENV = "BLUE_CREDENTIALS_FILE"
DEFAULT_CREDENTIALS_PATH = "/run/blue-seed/credentials.json"
DEFAULT_SERVER_URL = "http://127.0.0.1:3000"
# Env holding the canonical copy of each role's named secrets.
SHARED_ENV = "shared"


@lru_cache(maxsize=1)
def _pk():
    """The vendored port_keeper/client.py beside this package — the
    single Port Keeper client every consumer shares. Loadable on host
    checkouts and inside the staged director image (``/opt/blue``);
    None where the file is absent, keeping the inline urllib path."""
    src = (
        Path(__file__).resolve().parent.parent
        / "port-keeper" / "src" / "port_keeper" / "client.py"
    )
    if not src.is_file():
        return None
    spec = importlib.util.spec_from_file_location("bd_pk_client", src)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def server_url() -> str:
    return os.environ.get(SERVER_URL_ENV) or DEFAULT_SERVER_URL


def _seeded() -> dict:
    """The container's frozen credentials file ({} outside docker /
    on an unreadable file). Read on each call — the file is tiny and
    resolution paths run at startup or per request."""
    path = os.environ.get(CREDENTIALS_FILE_ENV) or DEFAULT_CREDENTIALS_PATH
    try:
        with open(path) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def seeded_identity() -> tuple[str, str, str] | None:
    """The ``group/env/role`` the credentials file was seeded for."""
    parts = str(_seeded().get("identity") or "").split("/")
    if len(parts) != 3 or not all(parts):
        return None
    return parts[0], parts[1], parts[2]


def identity_key() -> str | None:
    """The service's keeper identity key — seeded file first (docker),
    then ``PKEEPER_IDENTITY_KEY`` (imperative stack)."""
    seeded = _seeded().get("identity_key")
    if isinstance(seeded, str) and seeded:
        return seeded
    return os.environ.get(IDENTITY_KEY_ENV) or None


def live_identity() -> tuple[tuple[str, str, str], str] | None:
    """``((group, env, role), key)`` when the service can authenticate
    live keeper calls — env identity or the seeded one, plus a key."""
    ident = identity() or seeded_identity()
    key = identity_key()
    return (ident, key) if ident and key else None


def identity() -> tuple[str, str, str] | None:
    """The service's own ``(group, env, role)`` launch identity."""
    raw = os.environ.get(IDENTITY_ENV)
    if not raw:
        group, env, role = (
            os.environ.get("PKEEPER_GROUP"),
            os.environ.get("PKEEPER_ENV"),
            os.environ.get("PKEEPER_ROLE"),
        )
        raw = f"{group}/{env}/{role}" if group and env and role else ""
    parts = raw.split("/")
    if len(parts) != 3 or not all(parts):
        return None
    return parts[0], parts[1], parts[2]


def credential(
    group: str,
    env: str,
    role: str,
    name: str | None = None,
    *,
    key: str | None = None,
    required: bool = False,
) -> str | None:
    """Read an access token (``name=None``) or named secret for a role.

    Resolution order is file → env → keeper: a seeded
    ``credentials.json`` answers first, then the process environment
    (named secrets arrive as plain env vars in docker), finally the
    keeper's ``/credentials`` — presented with the service's own
    identity key; the daemon filters by the registry's grants
    (self-read is implicit).
    """
    seeded = _seeded()
    if name:
        value = (seeded.get("secrets") or {}).get(name) or os.environ.get(
            name
        )
        if value:
            return value
    elif seeded:
        sident = seeded_identity()
        if sident and role == sident[2]:
            value = seeded.get("own_access_token")
        else:
            value = (seeded.get("peer_tokens") or {}).get(role)
        if value:
            return value
    key = key or identity_key()
    if not key:
        if required:
            raise RuntimeError(
                f"{IDENTITY_KEY_ENV} not set (nor a seeded identity_key) "
                "— the launcher must provide the service's PortKeeper "
                "identity key"
            )
        return None
    pk = _pk()
    if pk is not None:
        try:
            return pk.credential(
                group, env, role, name,
                key=key,
                server_url=os.environ.get(SERVER_URL_ENV),
                wait=0,
            )
        except pk.PortKeeperError as exc:
            denied = isinstance(
                exc, (pk.PortKeeperAuthError, pk.ServiceNotFoundError)
            )
            if required or not denied:
                log.warning(
                    "port-keeper /credentials %s/%s/%s%s failed: %s",
                    group, env, role, f":{name}" if name else "", exc,
                )
            if required:
                raise RuntimeError(
                    f"port-keeper denied {group}/{env}/{role}"
                    f"{':' + name if name else ''}: {exc}"
                ) from exc
            return None
    payload: dict[str, str] = {"group": group, "env": env, "role": role}
    if name:
        payload["name"] = name
    req = urllib.request.Request(
        f"{server_url()}/credentials",
        data=json.dumps(payload).encode(),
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
        detail = exc.read().decode(errors="replace")[:200]
        if required or exc.code not in (403, 404):
            log.warning(
                "port-keeper /credentials %s/%s/%s%s → %s %s",
                group, env, role, f":{name}" if name else "",
                exc.code, detail,
            )
        if required:
            raise RuntimeError(
                f"port-keeper denied {group}/{env}/{role}"
                f"{':' + name if name else ''}: {exc.code} {detail}"
            ) from exc
    except (URLError, OSError) as exc:
        log.warning("port-keeper unreachable at %s: %s", server_url(), exc)
        if required:
            raise RuntimeError(
                f"port-keeper unreachable at {server_url()}: {exc}"
            ) from exc
    return None


def own_token() -> str | None:
    """The service's own access token (what peers must Bearer) —
    seeded file first, then ``PKEEPER_ACCESS_TOKEN``, then the
    keeper self-read."""
    seeded = _seeded().get("own_access_token")
    if seeded:
        return seeded
    injected = os.environ.get(ACCESS_TOKEN_ENV)
    if injected:
        return injected
    ident = identity() or seeded_identity()
    return credential(*ident) if ident else None


def verify_client(user: str, credential: str) -> bool | None:
    """Whether ``credential`` (the client-side H1) authenticates
    ``user`` for this service — always checked live against the
    keeper's ``POST /clients/verify``. The stored hash never leaves
    the vault.

    Returns None when there is no identity to authenticate the call
    with (the caller falls back to local auth). Keeper errors deny —
    a dead vault must not silently open the gate.
    """
    live = live_identity()
    if live is None:
        return None
    (group, env, role), key = live
    pk = _pk()
    if pk is not None:
        try:
            return pk.clients_verify(
                group, env, role, user, credential,
                key=key,
                server_url=os.environ.get(SERVER_URL_ENV),
                wait=0,
            )
        except pk.PortKeeperError as exc:
            log.warning("port-keeper /clients/verify %r failed: %s", user, exc)
            return False
    payload = {
        "group": group,
        "env": env,
        "role": role,
        "user": user,
        "credential": credential,
    }
    req = urllib.request.Request(
        f"{server_url()}/clients/verify",
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            return bool(json.loads(res.read()).get("ok"))
    except (HTTPError, URLError, OSError, ValueError) as exc:
        log.warning("port-keeper /clients/verify %r failed: %s", user, exc)
        return False


def peer_token(env: str, role: str, group: str | None = None) -> str | None:
    """A granted peer's access token — for outbound service calls.
    Seeded file first, then ``PKEEPER_TOKEN_<ROLE>`` (dashes →
    underscores, uppercased), then the keeper."""
    seeded = (_seeded().get("peer_tokens") or {}).get(role)
    if seeded:
        return seeded
    injected = os.environ.get(
        f"{PEER_TOKEN_ENV_PREFIX}{role.upper().replace('-', '_')}"
    )
    if injected:
        return injected
    ident = identity() or seeded_identity()
    if not ident:
        return None
    return credential(group or ident[0], env, role)


class SecretWriteError(RuntimeError):
    """A keeper secret-write/metadata call failed. ``status`` carries
    the daemon's HTTP code (409 conflict, 404 missing, 403 denied) —
    or 503 when no identity exists or the daemon is unreachable."""

    def __init__(self, status: int, detail: str):
        super().__init__(f"port-keeper {status}: {detail}")
        self.status = status
        self.detail = detail


def _vault_call(method: str, path: str, body: dict | None) -> dict:
    """One authenticated call against the daemon, with the service's
    own identity key as Bearer. Uses urllib directly (not the vendored
    client) so HTTP status codes survive into SecretWriteError — the
    write path needs 409-vs-404-vs-403 fidelity."""
    live = live_identity()
    if live is None:
        raise SecretWriteError(503, "no PortKeeper identity available")
    (_ident, key) = live
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": f"Bearer {key}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"{server_url()}{path}", data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            raw = res.read()
            return json.loads(raw) if raw else {}
    except HTTPError as exc:
        try:
            detail = str(json.loads(exc.read()).get("detail") or "")
        except (ValueError, AttributeError):
            detail = ""
        raise SecretWriteError(exc.code, detail or str(exc.reason)) from exc
    except (URLError, OSError) as exc:
        raise SecretWriteError(
            503, f"port-keeper unreachable at {server_url()}: {exc}"
        ) from exc


def write_secret(
    group: str, env: str, role: str, name: str, value: str,
    mode: str | None = None,
) -> str:
    """``PUT /credentials/{g}/{e}/{r}/{name}`` under the service's own
    identity — the keeper's write-grant ACL applies. Returns the
    applied verb (``created``/``updated``); the value never leaves in
    the response."""
    body: dict = {"value": value}
    if mode:
        body["mode"] = mode
    return str(
        _vault_call(
            "PUT", f"/credentials/{group}/{env}/{role}/{name}", body
        )["verb"]
    )


def delete_secret(group: str, env: str, role: str, name: str) -> None:
    """``DELETE /credentials/{g}/{e}/{r}/{name}`` — a ``delete`` grant
    on ``target:name`` or ``target:*`` must cover the caller."""
    _vault_call("DELETE", f"/credentials/{group}/{env}/{role}/{name}", None)


def secret_names(group: str, env: str, role: str) -> list[str]:
    """``GET /credentials/{g}/{e}/{r}/secrets`` — names only, for the
    status list; never values."""
    return list(
        _vault_call(
            "GET", f"/credentials/{group}/{env}/{role}/secrets", None
        )["secrets"]
    )


def export_secrets(
    *names: str, shared_role: str | None = None
) -> dict[str, str]:
    """Fetch this service's named secrets and ``setdefault`` them into
    the process environment (``local.env`` values already set win
    during the migration window).

    Lookup per name: the service's own role first (a per-env
    override), then the canonical copy on ``<group>/shared/<role>``
    (``shared_role`` overrides the role, e.g. a second instance of
    the same package). The keeper authorizes the shared read iff the
    registry grants it (``g/shared/<role>:*``, seeded by ``env
    create`` / the launcher) — no service-side config.

    Keep in sync with ``blue-agent/blue_agent/net_access.py`` —
    ``tests/test_keeper_secrets.py`` runs both against one fake keeper.
    """
    got: dict[str, str] = {}
    ident = identity() or seeded_identity()
    if ident:
        group, _env, role = ident
        shared = (group, SHARED_ENV, shared_role or role)
    for name in names:
        # File/env answer even without an identity — docker services
        # resolve named secrets purely from the seed + passthrough.
        value = credential(*(ident or ("", "", "")), name)
        if not value and ident and shared != ident:
            value = credential(*shared, name)
        if value:
            got[name] = os.environ.setdefault(name, value)
    return got
