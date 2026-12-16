#!/usr/bin/env python3
"""Stdlib-only client for a running Port Keeper daemon.

Self-contained on purpose: this module has no imports from the rest of the
package, so it can be vendored — copy this single file into any Python
project — or imported from an installed ``port_keeper`` as
``port_keeper.client``.

Typical server flow (resolve the port *before* binding)::

    svc = register("blue-agent", "dev", "agent-server", want_token=True)
    uvicorn.run(app, host="127.0.0.1", port=svc.port)

Typical client flow (find a service and its shared secret)::

    svc = resolve("blue-agent", "dev", "agent-server")
    requests.get(f"http://127.0.0.1:{svc.port}/...", headers=auth(svc.token))

Run as a script it is also the agent-side ``pkeeper`` CLI (HTTP only) —
installed into ``~/.local/bin/pkeeper`` for users that cannot read the
registry file. Same output contract as the full ``port-keeper`` CLI::

    pkeeper get|resolve GROUP ENV ROLE [-f port|token]
    pkeeper register GROUP ENV ROLE [--token] [-f port|token]
    pkeeper launch GROUP ENV [KEY]     # eval-able KEY=value lines
    pkeeper identity GROUP ENV ROLE    # mint an identity key (master or
                                       # a minter scoped to the role)
    pkeeper credential GROUP ENV ROLE [NAME]  # access token or secret
    pkeeper list
    pkeeper env create GROUP [--ttl SECONDS]  # ephemeral env → JSON
                                       # (name, ports, minter_key)
    pkeeper env release GROUP/ENV      # needs the env's minter key
                                       # ($PKEEPER_MASTER_KEY)
    pkeeper env list|get GROUP/ENV
"""

from __future__ import annotations

import http.client
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_KEEPER_PORT = 3000
PORT_ENV_VAR = "PORT_KEEPER_PORT"
# Full daemon URL override (scheme://host:port) — wins over
# PORT_KEEPER_PORT; used by agent users with no registry access.
SERVER_ENV_VAR = "PKEEPER_SERVER_URL"
# Bearer credentials for the vault endpoints: a service presents its
# identity key ($PKEEPER_IDENTITY_KEY); the launcher presents the
# master key ($PKEEPER_MASTER_KEY) — master wins when both are set.
IDENTITY_KEY_ENV_VAR = "PKEEPER_IDENTITY_KEY"
MASTER_KEY_ENV_VAR = "PKEEPER_MASTER_KEY"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class PortKeeperError(Exception):
    """Port Keeper is unreachable or rejected the request."""


class ServiceNotFoundError(PortKeeperError):
    """No record exists for the requested (group, env, role)."""


class PortKeeperAuthError(PortKeeperError):
    """The daemon refused the Bearer credential (401/403)."""


@dataclass(frozen=True)
class ServiceInfo:
    group: str
    env: str
    role: str
    port: int
    token: str | None


def register(
    group: str,
    env: str,
    role: str,
    want_token: bool = False,
    *,
    keeper_port: int | None = None,
    wait: float = 5.0,
    mode: str = "auto",
    config_path: str | None = None,
    server_url: str | None = None,
) -> ServiceInfo:
    """Claim a stable port (and optionally a token) for this service.

    Call this before binding the server socket. Idempotent: the same
    ``(group, env, role)`` always gets the same port back. ``want_token``
    issues a shared secret only if the record does not have one yet; the
    returned ``token`` field is populated whenever a token exists.

    ``keeper_port`` defaults to ``$PORT_KEEPER_PORT`` or 3000. ``wait`` is
    the number of seconds to keep retrying while the daemon is unreachable
    (HTTP errors fail fast); 0 tries only once.

    ``mode``: ``"auto"`` talks to ``registry.yaml`` directly when the
    ``port_keeper`` package is importable, else HTTP; ``"direct"`` forces
    file access; ``"http"`` forces the daemon. ``config_path`` overrides
    the ``port_keeper.yaml`` location in direct mode. ``server_url``
    overrides the daemon address in HTTP mode (defaults:
    ``$PKEEPER_SERVER_URL`` → ``$PORT_KEEPER_PORT`` → 127.0.0.1:3000).
    """
    _check_identity(group, env, role)
    direct = _try_direct(
        lambda reg: reg.register(group, env, role, want_token=want_token),
        mode,
        config_path,
    )
    if direct is not None:
        return direct
    payload = _call(
        "POST",
        "/register",
        {
            "group": group,
            "env": env,
            "role": role,
            "want_token": want_token,
        },
        server_url=server_url,
        keeper_port=keeper_port,
        wait=wait,
    )
    return _to_info(payload)


def resolve(
    group: str,
    env: str,
    role: str,
    *,
    keeper_port: int | None = None,
    wait: float = 5.0,
    mode: str = "auto",
    config_path: str | None = None,
    server_url: str | None = None,
) -> ServiceInfo:
    """Look up a registered service's port and token.

    This is what *clients* of a service call. Raises
    :class:`ServiceNotFoundError` if the service was never registered;
    ``token`` is ``None`` if the service never requested one.

    ``mode``/``config_path`` behave as in :func:`register`.
    """
    _check_identity(group, env, role)
    direct = _try_direct(lambda reg: reg.get(group, env, role), mode, config_path)
    if direct is not None:
        return direct
    payload = _call(
        "POST",
        "/resolve",
        {"group": group, "env": env, "role": role},
        server_url=server_url,
        keeper_port=keeper_port,
        wait=wait,
    )
    return _to_info(payload)


def launch(
    group: str,
    env: str,
    *,
    keeper_port: int | None = None,
    wait: float = 5.0,
    server_url: str | None = None,
) -> dict[str, Any]:
    """Fetch the ``groups:`` launch profile for ``group/env`` (HTTP only).

    Raises :class:`ServiceNotFoundError` when no profile is configured.
    """
    for name, value in (("group", group), ("env", env)):
        if not _NAME_RE.match(value):
            raise ValueError(f"invalid {name}: {value!r}")
    return _call(
        "GET",
        f"/launch/{group}/{env}",
        None,
        server_url=server_url,
        keeper_port=keeper_port,
        wait=wait,
    )


def list_services(
    *,
    keeper_port: int | None = None,
    wait: float = 5.0,
    server_url: str | None = None,
) -> list[dict[str, Any]]:
    """All registered services (tokens redacted by the daemon)."""
    return _call(  # type: ignore[return-value]
        "GET",
        "/services",
        None,
        server_url=server_url,
        keeper_port=keeper_port,
        wait=wait,
    )


def _config_value(key: str, env: dict | None = None) -> str | None:
    """Naive scan of port_keeper.yaml for a top-level ``key:`` line —
    clients keep their daemon URL / mint key in their own config.
    Stdlib-only: no YAML dep, and the file is a flat mapping for these
    keys."""
    env = os.environ if env is None else env
    path = env.get("PORT_KEEPER_CONFIG") or str(
        Path(env.get("HOME") or Path.home())
        / ".config" / "port-keeper" / "port_keeper.yaml"
    )
    try:
        for line in Path(path).read_text().splitlines():
            stripped = line.strip()
            if stripped.startswith(f"{key}:"):
                value = stripped.split(":", 1)[1].strip().strip("'\"")
                return value or None
    except OSError:
        pass
    return None


def _config_master_key(env: dict | None = None) -> str | None:
    return _config_value("master_key", env)


def _config_server_url(env: dict | None = None) -> str | None:
    return _config_value("server_url", env)


def _auth_key(key: str | None) -> str | None:
    """Bearer key to present: explicit arg → $PKEEPER_MASTER_KEY →
    ``master_key:`` in port_keeper.yaml → $PKEEPER_IDENTITY_KEY."""
    return (
        key
        or os.environ.get(MASTER_KEY_ENV_VAR)
        or _config_master_key()
        or os.environ.get(IDENTITY_KEY_ENV_VAR)
    )


def identity(
    group: str,
    env: str,
    role: str,
    *,
    master_key: str | None = None,
    keeper_port: int | None = None,
    wait: float = 5.0,
    server_url: str | None = None,
) -> str:
    """Mint (or fetch) the role's identity key — the master key, or a
    minter identity whose ``minters`` scope covers ``g/e/r`` (a scoped
    minter presents its identity key through the same slot:
    ``master_key`` arg, ``$PKEEPER_MASTER_KEY`` or ``master_key:`` in
    port_keeper.yaml). This is the launcher's provisioning call at
    stack boot; identity keys are never handed to ordinary callers."""
    _check_identity(group, env, role)
    key = (
        master_key
        or os.environ.get(MASTER_KEY_ENV_VAR)
        or _config_master_key()
    )
    if not key:
        raise PortKeeperAuthError(
            "minting identity keys requires the master key or a "
            "scoped minter key "
            f"(${MASTER_KEY_ENV_VAR} or master_key=)"
        )
    payload = _call(
        "POST",
        "/identity",
        {"group": group, "env": env, "role": role},
        server_url=server_url,
        keeper_port=keeper_port,
        wait=wait,
        auth_key=key,
    )
    return str(payload["identity_key"])


def credential(
    group: str,
    env: str,
    role: str,
    name: str | None = None,
    *,
    key: str | None = None,
    keeper_port: int | None = None,
    wait: float = 5.0,
    server_url: str | None = None,
) -> str:
    """Fetch a credential with the caller's identity key: the role's
    access token (``name`` None) or a named secret. The daemon
    filters by the registry's grants — the caller needs self,
    ``g/e/r`` or ``g/e/r:NAME`` listed.

    The Bearer key comes from ``key`` → ``$PKEEPER_MASTER_KEY`` →
    ``$PKEEPER_IDENTITY_KEY``.
    """
    _check_identity(group, env, role)
    if name is not None and not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        raise ValueError(f"invalid secret name: {name!r}")
    auth = _auth_key(key)
    if not auth:
        raise PortKeeperAuthError(
            "reading credentials requires an identity key "
            f"(${IDENTITY_KEY_ENV_VAR}) or the master key "
            f"(${MASTER_KEY_ENV_VAR})"
        )
    payload = _call(
        "POST",
        "/credentials",
        {"group": group, "env": env, "role": role, "name": name},
        server_url=server_url,
        keeper_port=keeper_port,
        wait=wait,
        auth_key=auth,
    )
    return str(payload["value"])


def secret_write(
    group: str,
    env: str,
    role: str,
    name: str,
    value: str,
    *,
    mode: str | None = None,
    key: str | None = None,
    keeper_port: int | None = None,
    wait: float = 5.0,
    server_url: str | None = None,
) -> str:
    """``PUT /credentials/{g}/{e}/{r}/{name}`` — create or update one
    named secret under the write-grant ACL (HTTP only). Returns the
    applied verb (``created``/``updated``). ``mode`` may pin
    ``"create"`` or ``"update"`` so a concurrent writer cannot turn
    one into the other."""
    _check_identity(group, env, role)
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        raise ValueError(f"invalid secret name: {name!r}")
    if mode not in (None, "create", "update"):
        raise ValueError(f"invalid mode: {mode!r}")
    auth = _auth_key(key)
    if not auth:
        raise PortKeeperAuthError(
            "writing secrets requires an identity key "
            f"(${IDENTITY_KEY_ENV_VAR}) or the master key "
            f"(${MASTER_KEY_ENV_VAR})"
        )
    body: dict[str, Any] = {"value": value}
    if mode is not None:
        body["mode"] = mode
    payload = _call(
        "PUT",
        f"/credentials/{group}/{env}/{role}/{name}",
        body,
        server_url=server_url,
        keeper_port=keeper_port,
        wait=wait,
        auth_key=auth,
    )
    return str(payload["verb"])


def secret_delete(
    group: str,
    env: str,
    role: str,
    name: str,
    *,
    key: str | None = None,
    keeper_port: int | None = None,
    wait: float = 5.0,
    server_url: str | None = None,
) -> None:
    """``DELETE /credentials/{g}/{e}/{r}/{name}`` — needs a ``delete``
    grant on ``target:name`` or ``target:*`` (HTTP only)."""
    _check_identity(group, env, role)
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        raise ValueError(f"invalid secret name: {name!r}")
    auth = _auth_key(key)
    if not auth:
        raise PortKeeperAuthError(
            "deleting secrets requires an identity key "
            f"(${IDENTITY_KEY_ENV_VAR}) or the master key "
            f"(${MASTER_KEY_ENV_VAR})"
        )
    _call(
        "DELETE",
        f"/credentials/{group}/{env}/{role}/{name}",
        None,
        server_url=server_url,
        keeper_port=keeper_port,
        wait=wait,
        auth_key=auth,
    )


def secret_names(
    group: str,
    env: str,
    role: str,
    *,
    key: str | None = None,
    keeper_port: int | None = None,
    wait: float = 5.0,
    server_url: str | None = None,
) -> list[str]:
    """``GET /credentials/{g}/{e}/{r}/secrets`` — the role's secret
    names for status UIs (HTTP only). Master, the role itself, and
    grant holders may inspect."""
    _check_identity(group, env, role)
    auth = _auth_key(key)
    if not auth:
        raise PortKeeperAuthError(
            "listing secrets requires an identity key "
            f"(${IDENTITY_KEY_ENV_VAR}) or the master key "
            f"(${MASTER_KEY_ENV_VAR})"
        )
    payload = _call(
        "GET",
        f"/credentials/{group}/{env}/{role}/secrets",
        None,
        server_url=server_url,
        keeper_port=keeper_port,
        wait=wait,
        auth_key=auth,
    )
    return list(payload["secrets"])


def env_create(
    group: str,
    ttl_seconds: int | None = None,
    *,
    keeper_port: int | None = None,
    wait: float = 5.0,
    server_url: str | None = None,
) -> dict[str, Any]:
    """Create an ephemeral env from the keeper's template for ``group``
    (HTTP only). Returns ``{group, env, ports, minter, minter_key,
    expires_at, ...}`` — the keeper names the env; ``minter_key`` mints
    identities only inside it and authorizes :func:`env_release`."""
    if not _NAME_RE.match(group):
        raise ValueError(f"invalid group: {group!r}")
    body: dict[str, Any] = {"group": group}
    if ttl_seconds is not None:
        body["ttl_seconds"] = int(ttl_seconds)
    return _call(
        "POST", "/envs", body,
        server_url=server_url, keeper_port=keeper_port, wait=wait,
    )


def env_release(
    group: str,
    env: str,
    *,
    key: str | None = None,
    keeper_port: int | None = None,
    wait: float = 5.0,
    server_url: str | None = None,
) -> dict[str, Any]:
    """Release an ephemeral env — presented with its minter key
    (``key`` → ``$PKEEPER_MASTER_KEY`` → ``master_key:``)."""
    for name, value in (("group", group), ("env", env)):
        if not _NAME_RE.match(value):
            raise ValueError(f"invalid {name}: {value!r}")
    auth = key or os.environ.get(MASTER_KEY_ENV_VAR) or _config_master_key()
    if not auth:
        raise PortKeeperAuthError(
            "releasing an env requires its minter key "
            f"(${MASTER_KEY_ENV_VAR} or key=)"
        )
    return _call(
        "DELETE", f"/envs/{group}/{env}", None,
        server_url=server_url, keeper_port=keeper_port, wait=wait,
        auth_key=auth,
    )


def env_list(
    *,
    keeper_port: int | None = None,
    wait: float = 5.0,
    server_url: str | None = None,
) -> list[dict[str, Any]]:
    """Live ephemeral envs (no keys)."""
    return _call(  # type: ignore[return-value]
        "GET", "/envs", None,
        server_url=server_url, keeper_port=keeper_port, wait=wait,
    )


def env_get(
    group: str,
    env: str,
    *,
    keeper_port: int | None = None,
    wait: float = 5.0,
    server_url: str | None = None,
) -> dict[str, Any]:
    """One ephemeral env (no key); :class:`ServiceNotFoundError` when
    it is gone (released or reaped)."""
    for name, value in (("group", group), ("env", env)):
        if not _NAME_RE.match(value):
            raise ValueError(f"invalid {name}: {value!r}")
    return _call(
        "GET", f"/envs/{group}/{env}", None,
        server_url=server_url, keeper_port=keeper_port, wait=wait,
    )


def clients_verify(
    group: str,
    env: str,
    role: str,
    user: str,
    credential: str,
    *,
    key: str | None = None,
    keeper_port: int | None = None,
    wait: float = 5.0,
    server_url: str | None = None,
) -> bool:
    """``POST /clients/verify`` — whether the H1 the end user presented
    authenticates ``user`` for the calling service's scopes (HTTP only)."""
    payload = _call(
        "POST",
        "/clients/verify",
        {
            "group": group,
            "env": env,
            "role": role,
            "user": user,
            "credential": credential,
        },
        server_url=server_url,
        keeper_port=keeper_port,
        wait=wait,
        auth_key=key,
    )
    return bool(payload.get("ok"))


def _try_direct(call, mode: str, config_path: str | None) -> ServiceInfo | None:
    """Run ``call`` against registry.yaml when direct mode applies.

    Returns None when HTTP should be used instead. ``mode="auto"`` falls
    back to HTTP only on ImportError (vendored file without the package);
    real registry errors always propagate.
    """
    if mode == "http":
        return None
    try:
        import port_keeper.registry as _pkg_registry
        import port_keeper.settings as _pkg_settings
        import port_keeper.storage as _pkg_storage
    except ImportError:
        if mode == "direct":
            raise PortKeeperError(
                "direct mode requires the port_keeper package "
                "(vendored client.py alone only supports http)"
            )
        return None
    settings = _pkg_settings.load_settings(
        Path(config_path) if config_path else None
    )
    storage = _pkg_storage.Storage(settings.registry_path)
    storage.load()
    registry = _pkg_registry.Registry(
        storage, settings.port_range, settings.chunk_size
    )
    rec = call(registry)
    if rec is None:
        raise ServiceNotFoundError("service not registered")
    return ServiceInfo(
        group=rec.group,
        env=rec.env,
        role=rec.role,
        port=rec.port,
        token=rec.token,
    )


def _check_identity(group: str, env: str, role: str) -> None:
    for name, value in (("group", group), ("env", env), ("role", role)):
        if not _NAME_RE.match(value):
            raise ValueError(f"invalid {name}: {value!r}")


def _keeper_port(override: int | None) -> int:
    if override is not None:
        return override
    env = os.environ.get(PORT_ENV_VAR)
    return int(env) if env else DEFAULT_KEEPER_PORT


def _server_addr(
    server_url: str | None, keeper_port: int | None
) -> tuple[str, int]:
    """(host, port) for HTTP mode — explicit url > $PKEEPER_SERVER_URL
    > `server_url:` in port_keeper.yaml > port override /
    $PORT_KEEPER_PORT / default."""
    url = (
        server_url
        or os.environ.get(SERVER_ENV_VAR)
        or _config_server_url()
    )
    if url:
        parts = urlsplit(url if "://" in url else f"http://{url}")
        return parts.hostname or "127.0.0.1", (
            parts.port or DEFAULT_KEEPER_PORT
        )
    return "127.0.0.1", _keeper_port(keeper_port)


def _to_info(payload: dict[str, Any]) -> ServiceInfo:
    return ServiceInfo(
        group=payload["group"],
        env=payload["env"],
        role=payload["role"],
        port=payload["port"],
        token=payload.get("token"),
    )


def _call(
    method: str,
    path: str,
    body: dict[str, Any] | None,
    *,
    server_url: str | None,
    keeper_port: int | None,
    wait: float,
    auth_key: str | None = None,
) -> dict[str, Any]:
    host, port = _server_addr(server_url, keeper_port)
    raw = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if raw is not None else {}
    auth = _auth_key(auth_key)
    if auth:
        headers["Authorization"] = f"Bearer {auth}"
    deadline = time.monotonic() + wait
    while True:
        conn = http.client.HTTPConnection(host, port, timeout=2)
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except OSError as exc:
            if time.monotonic() >= deadline:
                raise PortKeeperError(
                    f"port-keeper unreachable on {host}:{port}"
                ) from exc
            time.sleep(0.2)
            continue
        finally:
            conn.close()
        payload: Any = json.loads(data) if data else {}
        detail = (
            payload.get("detail", data.decode(errors="replace"))
            if isinstance(payload, dict)
            else data.decode(errors="replace")
        )
        if resp.status == 404:
            raise ServiceNotFoundError(str(detail))
        if resp.status in (401, 403):
            raise PortKeeperAuthError(
                f"{method} {path} refused (HTTP {resp.status}): {detail}"
            )
        if resp.status != 200:
            raise PortKeeperError(
                f"{method} {path} failed (HTTP {resp.status}): {detail}"
            )
        return payload


# ----------------------------------------------------------------------
# Unified access — the running daemon over HTTP first, the `pkeeper`
# CLI as fallback
#
# `Keeper` is the single Port Keeper client every host-side tool shares.
# Every op tries the daemon over HTTP (resolved as $PKEEPER_SERVER_URL →
# `server_url:` in port_keeper.yaml → $PORT_KEEPER_PORT → 127.0.0.1:3000);
# when the daemon cannot answer, the `pkeeper` command gets the last word
# — for the registry owner it reads registry.yaml directly (no daemon
# needed), and for a client install it is the same daemon over HTTP.
# Failures raise with BOTH causes so callers can report the real reason
# instead of a bare "no port".
# ----------------------------------------------------------------------

CLI_TIMEOUT = 15.0

_NOT_FOUND_RE = re.compile(
    r"not found|no such |no launch profile|no key |: no ", re.IGNORECASE
)


class KeeperCliError(PortKeeperError):
    """The `pkeeper` fallback itself failed — binary missing, timed out,
    or exited nonzero. Carries argv/returncode/stderr for diagnosis;
    ``not_found`` marks "the record does not exist" answers."""

    def __init__(
        self,
        message: str,
        *,
        argv: tuple[str, ...] = (),
        returncode: int | None = None,
        stderr: str = "",
        not_found: bool = False,
    ):
        super().__init__(message)
        self.argv = argv
        self.returncode = returncode
        self.stderr = stderr
        self.not_found = not_found


def pkeeper_bin(env: dict | None = None) -> str | None:
    """The `pkeeper` shim on PATH, else ~/.local/bin/pkeeper."""
    env = os.environ if env is None else env
    found = shutil.which("pkeeper", path=env.get("PATH"))
    if found:
        return found
    home = env.get("HOME")
    candidate = (
        Path(home) / ".local" / "bin" / "pkeeper"
        if home
        else Path("~/.local/bin/pkeeper").expanduser()
    )
    return str(candidate) if candidate.exists() else None


def _pkeeper_search_detail(env: dict) -> str:
    home = env.get("HOME") or str(Path.home())
    return f"PATH={env.get('PATH')!r} and {home}/.local/bin/pkeeper"


def run_cli(
    *args: str, env: dict | None = None, timeout: float = CLI_TIMEOUT
) -> str:
    """`pkeeper <args>` — stdout (stripped) on rc 0, else
    :class:`KeeperCliError` carrying the real cause: missing binary
    (with where it was searched), timeout, or rc + stderr."""
    env = os.environ if env is None else env
    argv0 = pkeeper_bin(env)
    if argv0 is None:
        raise KeeperCliError(
            f"pkeeper not found — searched {_pkeeper_search_detail(env)}",
            argv=("pkeeper", *args),
        )
    argv = (argv0, *args)
    try:
        proc = subprocess.run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise KeeperCliError(
            f"`{' '.join(argv)}` timed out after {timeout}s", argv=argv
        ) from exc
    except OSError as exc:
        raise KeeperCliError(
            f"`{' '.join(argv)}` failed: {exc}", argv=argv
        ) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise KeeperCliError(
            f"`{' '.join(argv)}` exited {proc.returncode}"
            + (f": {detail}" if detail else ""),
            argv=argv,
            returncode=proc.returncode,
            stderr=detail,
            not_found=bool(_NOT_FOUND_RE.search(detail)),
        )
    return proc.stdout.strip()


def _parse_launch(text: str) -> dict:
    """`pkeeper launch` KEY=value lines → dict (values always strings —
    the CLI flattens lists space-joined)."""
    out: dict[str, Any] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            tokens = shlex.split(line, posix=True)
        except ValueError:
            continue
        for tok in tokens:
            key, sep, value = tok.partition("=")
            if sep and key:
                out[key.lower()] = value
    return out


def _parse_env_list(text: str) -> list[dict]:
    """`pkeeper env list` TSV → the /envs row shape (best effort)."""
    rows = []
    for line in text.splitlines():
        name, _, rest = line.partition("\t")
        if "/" not in name:
            continue
        group, env = name.split("/", 1)
        left = re.search(r"expires in (\d+)m", rest)
        ports: dict[str, int] = {}
        for tok in rest.split("\t")[-1].split():
            role, sep, port = tok.partition("=")
            if sep and port.isdigit():
                ports[role] = int(port)
        row: dict[str, Any] = {"group": group, "env": env, "ports": ports}
        if left:
            row["expires_at"] = int(time.time()) + int(left.group(1)) * 60
        rows.append(row)
    return rows


def _parse_services(text: str) -> list[dict]:
    """`pkeeper list` TSV → the /services row shape (tokens are never
    printed — always None)."""
    rows = []
    for line in text.splitlines():
        name, _, rest = line.partition("\t")
        parts = name.split("/")
        if len(parts) != 3:
            continue
        port = re.search(r"port (\d+)", rest)
        rows.append(
            {
                "group": parts[0],
                "env": parts[1],
                "role": parts[2],
                "port": int(port.group(1)) if port else None,
                "token": None,
            }
        )
    return rows


class Keeper:
    """One Port Keeper client for every consumer.

    HTTP first — the :3000 daemon, so a non-owner user never touches
    the registry file; `pkeeper` CLI second — the owner's direct
    registry access when the daemon is down (and the same daemon over
    HTTP for a client install).

    ``env`` supplies the process environment used for PATH/HOME and
    PKEEPER_* resolution (subprocesses inherit it); it defaults to
    ``os.environ``. ``cli=False`` pins the client to HTTP only.
    The last op's failures live on ``http_error``/``cli_error``;
    :meth:`failure_detail` joins them for user-facing reports.
    """

    def __init__(
        self,
        *,
        server_url: str | None = None,
        keeper_port: int | None = None,
        wait: float = 2.0,
        cli: bool = True,
        env: dict | None = None,
    ):
        self.env = dict(os.environ) if env is None else dict(env)
        url = (
            server_url
            or self.env.get(SERVER_ENV_VAR)
            or _config_server_url(self.env)
        )
        if url:
            parts = urlsplit(url if "://" in url else f"http://{url}")
            host = parts.hostname or "127.0.0.1"
            port = parts.port or DEFAULT_KEEPER_PORT
        elif keeper_port is not None:
            host, port = "127.0.0.1", keeper_port
        else:
            host = "127.0.0.1"
            env_port = self.env.get(PORT_ENV_VAR)
            port = int(env_port) if env_port else DEFAULT_KEEPER_PORT
        self._addr = (host, port)
        self.server_url = f"http://{host}:{port}"
        self.wait = wait
        self.use_cli = cli
        self.http_error: PortKeeperError | None = None
        self.cli_error: KeeperCliError | None = None

    # -- plumbing -------------------------------------------------------

    def address(self) -> tuple[str, int]:
        return self._addr

    def port(self) -> int:
        return self._addr[1]

    def _auth(self, key: str | None = None) -> str | None:
        return (
            key
            or self.env.get(MASTER_KEY_ENV_VAR)
            or _config_master_key(self.env)
            or self.env.get(IDENTITY_KEY_ENV_VAR)
        )

    def _cli(self, *args: str, env_extra: dict | None = None) -> str:
        return run_cli(*args, env={**self.env, **(env_extra or {})})

    def cli(self, *args: str) -> str:
        """Raw `pkeeper <args>` — for owner-only verbs with no HTTP
        endpoint (grant, pin, release, secret, minter, client,
        master-key)."""
        return self._cli(*args)

    def failure_detail(self) -> str:
        parts = []
        if self.http_error is not None:
            parts.append(str(self.http_error))
        if self.cli_error is not None:
            parts.append(str(self.cli_error))
        return "; ".join(parts) or "no attempt was made"

    def _op(
        self,
        http_fn,
        cli_args: tuple[str, ...] | None = None,
        parse=None,
        cli_env: dict | None = None,
    ):
        """HTTP first; on any daemon failure the `pkeeper` CLI answers.
        A "not found" from either path raises ServiceNotFoundError; a
        double failure raises PortKeeperError with both causes."""
        self.http_error = self.cli_error = None
        try:
            return http_fn()
        except PortKeeperError as exc:
            self.http_error = exc
        if cli_args is None or not self.use_cli:
            raise self.http_error
        try:
            out = self._cli(*cli_args, env_extra=cli_env)
            return parse(out) if parse is not None else out
        except KeeperCliError as exc:
            self.cli_error = exc
            if (
                isinstance(self.http_error, ServiceNotFoundError)
                or exc.not_found
            ):
                raise ServiceNotFoundError(self.failure_detail()) from exc
            raise PortKeeperError(self.failure_detail()) from exc

    def reachable(self) -> bool:
        try:
            self.services()
            return True
        except PortKeeperError:
            return False

    def available(self) -> bool:
        """Any usable keeper path: the daemon answers (either hop), or
        the `pkeeper` CLI exists and can still be tried per-op."""
        return self.reachable() or pkeeper_bin(self.env) is not None

    # -- operations -------------------------------------------------------

    def resolve(self, group: str, env: str, role: str) -> ServiceInfo:
        return self._op(
            lambda: resolve(
                group, env, role,
                mode="http",
                server_url=self.server_url,
                wait=self.wait,
            ),
            ("get", group, env, role),
            lambda out: _to_info(json.loads(out)),
        )

    def register(
        self, group: str, env: str, role: str, *, want_token: bool = False
    ) -> ServiceInfo:
        return self._op(
            lambda: register(
                group, env, role,
                want_token=want_token,
                mode="http",
                server_url=self.server_url,
                wait=self.wait,
            ),
            (
                "register", group, env, role,
                *(("--token",) if want_token else ()),
            ),
            lambda out: _to_info(json.loads(out)),
        )

    def launch(self, group: str, env: str) -> dict:
        return self._op(
            lambda: launch(
                group, env,
                server_url=self.server_url,
                wait=self.wait,
            ),
            ("launch", group, env),
            _parse_launch,
        )

    def services(self) -> list[dict]:
        return self._op(
            lambda: list_services(
                server_url=self.server_url, wait=self.wait
            ),
            ("list",),
            _parse_services,
        )

    def credential(
        self,
        group: str,
        env: str,
        role: str,
        name: str | None = None,
        *,
        key: str | None = None,
    ) -> str:
        auth = self._auth(key)
        return self._op(
            lambda: credential(
                group, env, role, name,
                key=auth,
                server_url=self.server_url,
                wait=self.wait,
            ),
            ("credential", group, env, role, *((name,) if name else ())),
            cli_env=(
                {MASTER_KEY_ENV_VAR: auth, IDENTITY_KEY_ENV_VAR: auth}
                if auth
                else None
            ),
        )

    def identity(
        self, group: str, env: str, role: str, *, master_key: str | None = None
    ) -> str:
        key = (
            master_key
            or self.env.get(MASTER_KEY_ENV_VAR)
            or _config_master_key(self.env)
        )
        return self._op(
            lambda: identity(
                group, env, role,
                master_key=key,
                server_url=self.server_url,
                wait=self.wait,
            ),
            ("identity", group, env, role),
            cli_env={MASTER_KEY_ENV_VAR: key} if key else None,
        )

    def env_create(self, group: str, ttl_seconds: int | None = None) -> dict:
        args = ("env", "create", group)
        if ttl_seconds is not None:
            args += ("--ttl", str(int(ttl_seconds)))
        return self._op(
            lambda: env_create(
                group, ttl_seconds,
                server_url=self.server_url,
                wait=self.wait,
            ),
            args,
            json.loads,
        )

    def env_get(self, group: str, env: str) -> dict:
        return self._op(
            lambda: env_get(
                group, env,
                server_url=self.server_url,
                wait=self.wait,
            ),
            ("env", "get", group, env),
            json.loads,
        )

    def env_release(
        self, group: str, env: str, *, key: str | None = None
    ) -> dict:
        auth = key or self.env.get(MASTER_KEY_ENV_VAR) or _config_master_key(
            self.env
        )
        return self._op(
            lambda: env_release(
                group, env,
                key=auth,
                server_url=self.server_url,
                wait=self.wait,
            ),
            ("env", "release", group, env),
            lambda out: {"group": group, "env": env, "released": True},
            cli_env={MASTER_KEY_ENV_VAR: auth} if auth else None,
        )

    def env_list(self) -> list[dict]:
        return self._op(
            lambda: env_list(
                server_url=self.server_url, wait=self.wait
            ),
            ("env", "list"),
            _parse_env_list,
        )

    def secret_write(
        self,
        group: str,
        env: str,
        role: str,
        name: str,
        value: str,
        *,
        mode: str | None = None,
        key: str | None = None,
    ) -> str:
        """Create/update a named secret over HTTP — the write-grant
        ACL applies to the caller's identity key, not the owner's."""
        return self._op(
            lambda: secret_write(
                group, env, role, name, value,
                mode=mode,
                key=self._auth(key),
                server_url=self.server_url,
                wait=self.wait,
            ),
        )

    def secret_delete(
        self,
        group: str,
        env: str,
        role: str,
        name: str,
        *,
        key: str | None = None,
    ) -> None:
        return self._op(
            lambda: secret_delete(
                group, env, role, name,
                key=self._auth(key),
                server_url=self.server_url,
                wait=self.wait,
            ),
        )

    def secret_names(
        self,
        group: str,
        env: str,
        role: str,
        *,
        key: str | None = None,
    ) -> list[str]:
        return self._op(
            lambda: secret_names(
                group, env, role,
                key=self._auth(key),
                server_url=self.server_url,
                wait=self.wait,
            ),
        )

    def clients_verify(
        self,
        group: str,
        env: str,
        role: str,
        user: str,
        cred: str,
        *,
        key: str | None = None,
    ) -> bool:
        return self._op(
            lambda: clients_verify(
                group, env, role, user, cred,
                key=self._auth(key),
                server_url=self.server_url,
                wait=self.wait,
            ),
        )


# ----------------------------------------------------------------------
# CLI — `python3 client.py ...` / installed as the agent-side `pkeeper`
# ----------------------------------------------------------------------
def _shell_quote(value: str) -> str:
    if value and re.fullmatch(r"[A-Za-z0-9_@%+=:,./-]+", value):
        return value
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _pop_option(args: list[str], *names: str) -> str | None:
    for name in names:
        if name in args:
            i = args.index(name)
            value = args[i + 1] if i + 1 < len(args) else ""
            del args[i : i + 2]
            return value
    return None


def _pop_flag(args: list[str], *names: str) -> bool:
    found = False
    for name in names:
        while name in args:
            args.remove(name)
            found = True
    return found


def _split_identity(args: list[str], count: int) -> list[str] | None:
    """Accept both `g e r` and `g/e/r` (like the full CLI)."""
    if len(args) == 1 and "/" in args[0]:
        args = args[0].split("/")
    return args if len(args) == count else None


def _print_info(info: ServiceInfo, field: str | None) -> str | None:
    """Print ``info`` (or one field); returns an error message or None."""
    if field is None:
        print(json.dumps(info.__dict__, indent=2))
    elif field == "port":
        print(info.port)
    elif field == "token":
        if not info.token:
            return "no token issued"
        print(info.token)
    else:
        return f"unknown field {field!r} (expected port|token)"
    return None


def main(argv: list[str] | None = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    usage = (__doc__ or "").split("Run as a script", 1)[-1]
    if not args or args[0] in ("-h", "--help"):
        print("Run as a script" + usage if usage else "")
        return 0

    def fail(msg: str) -> int:
        print(f"pkeeper: {msg}", file=sys.stderr)
        return 1

    cmd, rest = args[0], args[1:]
    try:
        if cmd == "list":
            for s in list_services(wait=0):
                tok = (s.get("token") or "-")[:6]
                if tok != "-":
                    tok += "..."
                print(f"{s['group']}/{s['env']}/{s['role']}\t"
                      f"port {s['port']}\ttoken {tok}")
            return 0
        if cmd in ("get", "resolve", "register"):
            field = _pop_option(rest, "-f", "--field")
            want_token = _pop_flag(rest, "--token")
            ident = _split_identity(rest, 3)
            if ident is None:
                return fail(f"usage: pkeeper {cmd} GROUP ENV ROLE "
                            "[-f port|token]" +
                            (" [--token]" if cmd == "register" else ""))
            if cmd == "register":
                info = register(*ident, want_token=want_token, mode="http",
                                wait=0)
            else:
                info = resolve(*ident, mode="http", wait=0)
            err = _print_info(info, field)
            return fail(err) if err else 0
        if cmd == "launch":
            if len(rest) in (1, 2) and "/" in rest[0]:
                rest = rest[0].split("/") + rest[1:]
            if len(rest) not in (2, 3):
                return fail("usage: pkeeper launch GROUP ENV [KEY]")
            group, env = rest[0], rest[1]
            try:
                profile = launch(group, env, wait=0)
            except ServiceNotFoundError:
                return fail(f"no launch profile for {group}/{env}")
            if len(rest) == 3:
                value = profile.get(rest[2])
                if isinstance(value, list):
                    print(" ".join(str(x) for x in value))
                elif value is None or isinstance(value, dict):
                    return fail(f"no key {rest[2]!r} in {group}/{env} profile")
                else:
                    print(value)
                return 0
            for k, v in profile.items():
                if isinstance(v, list):
                    v = " ".join(str(x) for x in v)
                elif isinstance(v, bool) or not isinstance(v, (str, int, float)):
                    continue
                print(f"{k.upper().replace('-', '_')}={_shell_quote(str(v))}")
            return 0
        if cmd == "identity":
            ident = _split_identity(rest, 3)
            if ident is None:
                return fail("usage: pkeeper identity GROUP ENV ROLE "
                            "(needs $PKEEPER_MASTER_KEY or a scoped "
                            "minter key)")
            print(identity(*ident, wait=0))
            return 0
        if cmd == "credential":
            # Identity may arrive as `g/e/r` or `g e r`; an optional
            # NAME follows.
            head = rest[0].split("/") if rest and "/" in rest[0] else rest
            if len(head) not in (3, 4):
                return fail("usage: pkeeper credential GROUP ENV ROLE "
                            "[NAME] (needs $PKEEPER_IDENTITY_KEY)")
            ident, name = head[:3], head[3] if len(head) == 4 else None
            print(credential(*ident, name, wait=0))
            return 0
        if cmd == "env":
            return _env_main(rest, fail)
        return fail(f"unknown command {cmd!r} "
                    "(supported: get, resolve, register, launch, "
                    "identity, credential, list, env)")
    except ServiceNotFoundError as exc:
        return fail(f"{cmd}: {exc}")
    except (PortKeeperError, ValueError) as exc:
        return fail(f"{cmd}: {exc}")


def _env_main(rest: list[str], fail) -> int:
    op, args = (rest[0], rest[1:]) if rest else ("", [])
    if op == "create":
        ttl = _pop_option(args, "--ttl")
        if len(args) != 1:
            return fail("usage: pkeeper env create GROUP [--ttl SECONDS]")
        try:
            ttl_s = int(ttl) if ttl is not None else None
        except ValueError:
            return fail(f"--ttl must be seconds, got {ttl!r}")
        print(json.dumps(env_create(args[0], ttl_s, wait=0), indent=2))
        return 0
    if op == "list":
        for e in env_list(wait=0):
            ports = " ".join(f"{r}={p}" for r, p in e["ports"].items())
            left = max(0, e["expires_at"] - int(time.time()))
            print(f"{e['group']}/{e['env']}\texpires in {left // 60}m\t{ports}")
        return 0
    if op in ("release", "get"):
        ident = _split_identity(args, 2)
        if ident is None:
            return fail(f"usage: pkeeper env {op} GROUP ENV")
        if op == "get":
            print(json.dumps(env_get(*ident, wait=0), indent=2))
        else:
            env_release(*ident, wait=0)
            print(f"{ident[0]}/{ident[1]}: released")
        return 0
    return fail("usage: pkeeper env create|release|list|get ...")


if __name__ == "__main__":
    raise SystemExit(main())
