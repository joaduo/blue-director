from __future__ import annotations

import dataclasses
import getpass
import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Annotated

import typer

from .client import (
    PortKeeperError,
    ServiceNotFoundError,
)
from .client import (
    credential as client_credential,
)
from .client import (
    env_create as client_env_create,
)
from .client import (
    env_list as client_env_list,
)
from .client import (
    env_release as client_env_release,
)
from .client import (
    identity as client_identity,
)
from .client import (
    launch as client_launch,
)
from .client import (
    list_services as client_list_services,
)
from .client import (
    register as client_register,
)
from .client import (
    resolve as client_resolve,
)
from .registry import (
    AllocationError,
    EnvLimitError,
    PinConflictError,
    Registry,
    port_is_free,
)
from .settings import ConfigError, load_launch_profile, load_settings
from .storage import RegistryCorruptError, Storage

app = typer.Typer(
    help="Port Keeper — local port & token registry", no_args_is_help=True
)

ConfigOption = Annotated[
    Path | None,
    typer.Option("--config", help="Path to port_keeper.yaml"),
]

FieldOption = Annotated[
    str | None,
    typer.Option("--field", "-f", help="Print one bare field: port|token"),
]

ServiceArgs = Annotated[
    list[str],
    typer.Argument(
        help="group/env/role — one arg or three separate args",
        metavar="G/E/R",
    ),
]

# Mirrors _NAME_RE in client.py and `Name` in models.py; '/' is the key
# separator, so it can never appear inside a name.
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _split_args(args: list[str], usage: str, *counts: int) -> list[str]:
    """Flatten positional args into identity components.

    Joining on '/' first makes `g/e/r`, `g e r` and mixed forms parse
    identically — and makes a '/' inside a real name impossible to
    smuggle in (it would just yield extra components).
    """
    parts = [p.strip() for p in "/".join(args).split("/")]
    if len(parts) not in counts or not all(parts):
        raise typer.BadParameter(f"expected {usage}")
    return parts


def _check_names(parts: list[str]) -> None:
    for p in parts:
        if not _NAME_RE.fullmatch(p):
            raise typer.BadParameter(
                f"invalid name {p!r}: use letters, digits, '.', '_' or '-'"
            )


def _identity(args: list[str]) -> tuple[str, str, str]:
    parts = _split_args(args, "GROUP ENV ROLE or GROUP/ENV/ROLE", 3)
    _check_names(parts)
    return parts[0], parts[1], parts[2]


def _print_field(rec, field: str | None) -> bool:
    """Print a single bare field; returns False to print JSON instead."""
    if field is None:
        return False
    if field == "port":
        typer.echo(rec.port)
    elif field == "token":
        if not rec.token:
            typer.echo("no token issued", err=True)
            raise typer.Exit(1)
        typer.echo(rec.token)
    else:
        raise typer.BadParameter(f"unknown field {field!r} (expected port|token)")
    return True


def _client_url(config: Path | None) -> str | None:
    """Daemon URL when this install is a keeper *client*.

    A ``server_url:`` key means the daemon owns the authoritative
    registry — a local registry.yaml here is not (it may not even
    exist, or hold stale allocations). Client installs answer every
    query over HTTP and refuse the file-owner commands."""
    try:
        return load_settings(config).server_url
    except ConfigError:
        return None


def _registry(config: Path | None) -> Registry:
    url = _client_url(config)
    if url is not None:
        raise typer.BadParameter(
            f"port_keeper.yaml points at the daemon (server_url: {url}) "
            "— this install is a client; registry.yaml is not "
            "authoritative here. Use get/register/launch/list/"
            "identity/credential/env, or run this as the registry owner"
        )
    try:
        settings = load_settings(config)
        storage = Storage(settings.registry_path)
        storage.load()
    except (ConfigError, RegistryCorruptError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    return Registry(storage, settings.port_range, settings.chunk_size)


@app.command()
def serve(
    config: ConfigOption = None,
    port: Annotated[
        int | None, typer.Option("--port", "-p", help="Override the well-known port")
    ] = None,
) -> None:
    """Run the Port Keeper HTTP server (localhost only)."""
    # Lazy import keeps fastapi/uvicorn out of the query commands' startup.
    from .server_cli import run_server

    run_server(config=config, port=port)


@app.command("list")
def list_cmd(config: ConfigOption = None) -> None:
    """Print all registered services (tokens redacted)."""
    url = _client_url(config)
    if url is not None:
        try:
            services = client_list_services(server_url=url, wait=3.0)
        except PortKeeperError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from exc
        if not services:
            typer.echo("no services registered")
            return
        for s in services:
            typer.echo(
                f"{s['group']}/{s['env']}/{s['role']}\t"
                f"port {s['port']}\ttoken -"
            )
        return
    services = _registry(config).list()
    if not services:
        typer.echo("no services registered")
        return
    for s in services:
        token = f"{s.token[:6]}..." if s.token else "-"
        typer.echo(f"{s.group}/{s.env}/{s.role}\tport {s.port}\ttoken {token}")


def _registry_accessible(config: Path | None) -> bool:
    """registry.yaml exists and is readable — false inside restricted
    contexts (agent users), where `get` falls back to the daemon."""
    try:
        path = load_settings(config).registry_path
    except ConfigError:
        return False
    return path.is_file() and os.access(path, os.R_OK)


def _server_get(group: str, env: str, role: str, config: Path | None):
    """Resolve via the daemon — `server_url` from the config, else
    $PKEEPER_SERVER_URL / $PORT_KEEPER_PORT / 127.0.0.1:3000."""
    try:
        server_url = load_settings(config).server_url
    except ConfigError:
        server_url = None
    return client_resolve(
        group, env, role, mode="http", wait=3.0, server_url=server_url
    )


@app.command()
def get(
    service: ServiceArgs,
    field: FieldOption = None,
    config: ConfigOption = None,
) -> None:
    """Show one registered service (includes the token).

    Reads registry.yaml directly; when the file is missing or
    unreadable — or this install is a client (``server_url`` set) —
    it queries the Port Keeper daemon instead."""
    group, env, role = _identity(service)
    if _client_url(config) is None and _registry_accessible(config):
        rec = _registry(config).get(group, env, role)
        if rec is None:
            typer.echo(f"{group}/{env}/{role}: not found", err=True)
            raise typer.Exit(1)
        if not _print_field(rec, field):
            typer.echo(rec.model_dump_json(indent=2))
        return
    try:
        info = _server_get(group, env, role, config)
    except ServiceNotFoundError:
        typer.echo(f"{group}/{env}/{role}: not found", err=True)
        raise typer.Exit(1) from None
    except PortKeeperError as exc:
        typer.echo(
            f"{group}/{env}/{role}: registry unreadable and {exc}",
            err=True,
        )
        raise typer.Exit(1) from exc
    if field:
        if field == "port":
            typer.echo(info.port)
            return
        if field == "token":
            if not info.token:
                typer.echo("no token issued", err=True)
                raise typer.Exit(1)
            typer.echo(info.token)
            return
        raise typer.BadParameter(
            f"unknown field {field!r} (expected port|token)"
        )
    typer.echo(json.dumps(dataclasses.asdict(info), indent=2))


@app.command()
def register(
    service: ServiceArgs,
    token: Annotated[bool, typer.Option("--token", help="Issue a shared secret")] = False,
    field: FieldOption = None,
    config: ConfigOption = None,
) -> None:
    """Register a service — on registry.yaml, or via the daemon when
    this install is a client (``server_url`` set)."""
    group, env, role = _identity(service)
    url = _client_url(config)
    if url is not None:
        try:
            info = client_register(
                group, env, role, want_token=token,
                mode="http", server_url=url,
            )
        except PortKeeperError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from exc
        if not _print_field(info, field):
            typer.echo(json.dumps(dataclasses.asdict(info), indent=2))
        return
    try:
        rec = _registry(config).register(group, env, role, want_token=token)
    except AllocationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    if not _print_field(rec, field):
        typer.echo(rec.model_dump_json(indent=2))


@app.command()
def launch(
    service: Annotated[
        list[str],
        typer.Argument(
            help="group/env plus optional profile key — e.g. g/e or g e folder",
            metavar="G/E [KEY]",
        ),
    ],
    config: ConfigOption = None,
) -> None:
    """Print a `groups:` launch profile (eval-able KEY=value lines).

    With KEY, prints only that value (lists become space-separated).
    """
    parts = _split_args(service, "GROUP ENV [KEY] or GROUP/ENV[/KEY]", 2, 3)
    _check_names(parts[:2])
    group, env = parts[0], parts[1]
    key = parts[2] if len(parts) == 3 else None
    url = _client_url(config)
    if url is not None:
        try:
            profile = client_launch(group, env, server_url=url)
        except ServiceNotFoundError:
            typer.echo(f"no launch profile for {group}/{env}", err=True)
            raise typer.Exit(1) from None
        except PortKeeperError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from exc
    else:
        try:
            settings = load_settings(config)
        except ConfigError as exc:
            raise typer.BadParameter(str(exc)) from exc
        profile = load_launch_profile(settings.config_path, group, env)
        if profile is None:
            typer.echo(f"no launch profile for {group}/{env}", err=True)
            raise typer.Exit(1)
    if key is not None:
        value = profile.get(key)
        if isinstance(value, list):
            typer.echo(" ".join(str(x) for x in value))
        elif value is None or isinstance(value, dict):
            typer.echo(f"no key {key!r} in {group}/{env} profile", err=True)
            raise typer.Exit(1)
        else:
            typer.echo(value)
        return
    for k, v in profile.items():
        if isinstance(v, list):
            v = " ".join(str(x) for x in v)
        elif not isinstance(v, (str, int, float)):
            continue
        typer.echo(f"{k.upper().replace('-', '_')}={shlex.quote(str(v))}")


@app.command()
def pin(
    service: Annotated[
        list[str],
        typer.Argument(
            help="group/env/role plus the port — e.g. g/e/r 5173",
            metavar="G/E/R PORT",
        ),
    ],
    force: Annotated[
        bool, typer.Option("--force", help="Take the port from its owner")
    ] = False,
    config: ConfigOption = None,
) -> None:
    """Pin an exact port to a service (bypasses chunk allocation)."""
    parts = _split_args(service, "GROUP ENV ROLE PORT or GROUP/ENV/ROLE PORT", 4)
    _check_names(parts[:3])
    group, env, role = parts[0], parts[1], parts[2]
    try:
        port = int(parts[3])
    except ValueError:
        raise typer.BadParameter(
            f"port must be an integer, got {parts[3]!r}"
        ) from None
    if not 1 <= port <= 65535:
        raise typer.BadParameter(f"port out of range: {port}")
    try:
        if not port_is_free(port):
            typer.echo(
                f"warning: port {port} is currently bound by another process",
                err=True,
            )
        rec = _registry(config).pin(group, env, role, port, force=force)
    except PinConflictError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(rec.model_dump_json(indent=2))


@app.command()
def release(service: ServiceArgs, config: ConfigOption = None) -> None:
    """Free the port assigned to a service."""
    group, env, role = _identity(service)
    if _registry(config).release(group, env, role):
        typer.echo(f"{group}/{env}/{role}: released")
    else:
        typer.echo(f"{group}/{env}/{role}: not found", err=True)
        raise typer.Exit(1)


# ----------------------------------------------------------------------
# Credential vault — master key, identity mint, secrets, grants,
# scoped minters. These commands work on registry.yaml directly (the
# daemon answers the same operations over authenticated HTTP for
# other users).
# ----------------------------------------------------------------------


@app.command("master-key")
def master_key(config: ConfigOption = None) -> None:
    """Print the launcher's master key, creating it on first use.

    The master key mints identity keys (POST /identity) and reads any
    credential — it belongs in the launcher's environment
    ($PKEEPER_MASTER_KEY or `master_key:` in port_keeper.yaml), never
    in a service."""
    typer.echo(_registry(config).ensure_master())


@app.command()
def identity(service: ServiceArgs, config: ConfigOption = None) -> None:
    """Print the role's identity key, minting it on first use.

    This is what `pkeeper identity` (HTTP, master key) reaches through
    the daemon; the file-owning user can mint directly — or, on a
    client install (``server_url`` set), through the same endpoint."""
    group, env, role = _identity(service)
    url = _client_url(config)
    if url is not None:
        try:
            typer.echo(client_identity(group, env, role, server_url=url))
        except PortKeeperError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from exc
        return
    typer.echo(_registry(config).mint_identity(group, env, role))


@app.command()
def credential(
    service: Annotated[
        list[str],
        typer.Argument(
            help="group/env/role plus optional secret NAME — "
            "e.g. g/e/r or g/e/r GITHUB_TOKEN",
            metavar="G/E/R [NAME]",
        ),
    ],
    config: ConfigOption = None,
) -> None:
    """Print a credential: the role's access token, or NAME's secret.

    File-owner path — services and other users go through the daemon's
    authenticated `pkeeper credential` instead (also the path a client
    install takes when ``server_url`` is set)."""
    parts = _split_args(service, "GROUP ENV ROLE [NAME] or GROUP/ENV/ROLE [NAME]", 3, 4)
    _check_names(parts[:3])
    group, env, role = parts[0], parts[1], parts[2]
    name = parts[3] if len(parts) == 4 else None
    url = _client_url(config)
    if url is not None:
        try:
            typer.echo(
                client_credential(group, env, role, name, server_url=url)
            )
        except PortKeeperError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from exc
        return
    value = _registry(config).credential(group, env, role, name)
    if value is None:
        what = name or "access token"
        typer.echo(f"{group}/{env}/{role}: no {what}", err=True)
        raise typer.Exit(1)
    typer.echo(value)


def _prompt_secret(label: str) -> str:
    """Read a secret interactively — hidden echo on a TTY.

    Without a terminal (pipes, test runners) it degrades to a single
    stdin line, so ``-i`` still works where ``getpass`` cannot."""
    prompt = f"{label} secret: "
    if sys.stdin.isatty():
        return getpass.getpass(prompt).strip()
    typer.echo(prompt, err=True, nl=False)
    return sys.stdin.readline().strip()


@app.command("secret")
def secret_cmd(
    service: Annotated[
        list[str],
        typer.Argument(
            help="set|get g/e/r NAME [VALUE] — VALUE from stdin "
            "when omitted on set (keeps it out of ps); -i prompts "
            "instead",
            metavar="OP G/E/R NAME [VALUE]",
        ),
    ],
    interactive: Annotated[
        bool,
        typer.Option(
            "--interactive",
            "-i",
            help="set: prompt for the secret (hidden on a TTY) "
            "instead of reading stdin",
        ),
    ] = False,
    config: ConfigOption = None,
) -> None:
    """Set or get a named secret in a role's credential entry."""
    parts = _split_args(
        service, "set|get|del GROUP ENV ROLE NAME [VALUE]", 4, 5, 6
    )
    op = parts[0]
    if op not in ("set", "get", "del"):
        raise typer.BadParameter("expected 'set', 'get' or 'del'")
    if (op in ("get", "del") and len(parts) != 5) or (
        op == "set" and len(parts) not in (5, 6)
    ):
        raise typer.BadParameter(
            f"expected '{op} GROUP ENV ROLE NAME"
            + ("'" if op != "set" else " [VALUE]'")
        )
    if interactive and op != "set":
        raise typer.BadParameter("-i/--interactive only applies to 'set'")
    group, env, role, name = parts[1], parts[2], parts[3], parts[4]
    for p in (group, env, role, name):
        if not _NAME_RE.fullmatch(p):
            raise typer.BadParameter(f"invalid name {p!r}")
    reg = _registry(config)
    if op == "get":
        value = reg.credential(group, env, role, name)
        if value is None:
            typer.echo(f"{group}/{env}/{role}:{name}: not set", err=True)
            raise typer.Exit(1)
        typer.echo(value)
        return
    if op == "del":
        if reg.remove_secret(group, env, role, name):
            typer.echo(f"{group}/{env}/{role}:{name}: deleted")
        else:
            typer.echo(f"{group}/{env}/{role}:{name}: not set", err=True)
            raise typer.Exit(1)
        return
    if len(parts) == 6:
        if interactive:
            raise typer.BadParameter(
                "-i/--interactive cannot be combined with VALUE"
            )
        value = parts[5]
    elif interactive:
        value = _prompt_secret(f"{group}/{env}/{role}:{name}")
    else:
        value = sys.stdin.read().strip()
    if not value:
        raise typer.BadParameter("empty secret — pass VALUE, -i, or stdin")
    verb = reg.set_secret(group, env, role, name, value)
    typer.echo(f"{group}/{env}/{role}:{name}: {verb}")


@app.command()
def grant(
    service: Annotated[
        list[str],
        typer.Argument(
            help="CALLER TARGET — caller g/e/r, target g/e/r[:NAME|:*]",
            metavar="CALLER TARGET",
        ),
    ],
    action: Annotated[
        list[str],
        typer.Option(
            "--action", "-a",
            help="Granted verbs — repeat for several: read (default), "
            "create, update, delete. Write verbs allow '*' in every "
            "target component.",
        ),
    ] = [],
    config: ConfigOption = None,
) -> None:
    """Allow CALLER to act on TARGET (access token or :NAME'd secret).

    ``g/e/r:*`` targets every named secret of the role (not its access
    token) — e.g. an env role reading the ``shared`` mirror. Repeat
    ``--action`` to grant write verbs: a caller may e.g. create+update
    secrets on its own env roles without holding their tokens."""
    if len(service) != 2:
        raise typer.BadParameter("expected CALLER TARGET (g/e/r g/e/r[:NAME])")
    caller, target = service
    actions = tuple(action) if action else ("read",)
    caller_parts = caller.split("/")
    # The optional :NAME suffix rides on the target's role segment.
    target_key, sep, _secret = target.partition(":")
    target_parts = target_key.split("/")
    if len(caller_parts) != 3 or len(target_parts) != 3:
        raise typer.BadParameter(
            "expected CALLER and TARGET as g/e/r (target may add :NAME)"
        )
    _check_names(caller_parts)
    for p in target_parts:
        if p != "*" and not _NAME_RE.fullmatch(p):
            raise typer.BadParameter(f"invalid name {p!r} in target")
    if sep and _secret != "*" and not re.fullmatch(
        r"[A-Za-z_][A-Za-z0-9_]*", _secret
    ):
        raise typer.BadParameter(f"invalid secret name {_secret!r}")
    try:
        added = _registry(config).add_grant(caller, target, actions=actions)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if added:
        typer.echo(f"granted: {caller} → {target} [{','.join(actions)}]")
    else:
        typer.echo(f"already granted: {caller} → {target}")


@app.command("grants")
def grants_cmd(config: ConfigOption = None) -> None:
    """List all accepted caller → credential relations."""
    grants = _registry(config).storage.grants
    if not grants:
        typer.echo("no grants")
        return
    for caller, targets in grants.items():
        for g in targets:
            if g.actions == frozenset({"read"}):
                typer.echo(f"{caller} → {g.resource}")
            else:
                acts = ",".join(sorted(g.actions))
                typer.echo(f"{caller} → {g.resource}  [{acts}]")


def _check_scope(scope: str) -> None:
    """A mint scope is ``g/e/r``; each component is a name or ``*``."""
    parts = scope.split("/")
    if len(parts) != 3 or not all(parts):
        raise typer.BadParameter(
            f"invalid scope {scope!r}: expected g/e/r ('*' allowed per "
            "component)"
        )
    for p in parts:
        if p != "*" and not _NAME_RE.fullmatch(p):
            raise typer.BadParameter(
                f"invalid scope component {p!r} in {scope!r}: a name "
                "or '*'"
            )


@app.command("minter")
def minter_cmd(
    service: Annotated[
        list[str],
        typer.Argument(
            help="CALLER SCOPE [SCOPE...] — caller g/e/r, mint scope "
            "g/e/r patterns ('*' per component)",
            metavar="CALLER SCOPE...",
        ),
    ],
    config: ConfigOption = None,
) -> None:
    """Allow CALLER's identity key to mint within SCOPE.

    Scoped minters let a per-env launcher mint its own stack's
    identities (e.g. ``blue-secretary/dev/*``) without holding the
    global master key — store the minter's identity key in the
    launcher's ``master_key:`` slot of its own port_keeper.yaml, like
    any other service credential."""
    if len(service) < 2:
        raise typer.BadParameter(
            "expected CALLER SCOPE [SCOPE...] (g/e/r g/e/r ...)"
        )
    caller, scopes = service[0], service[1:]
    caller_parts = caller.split("/")
    if len(caller_parts) != 3:
        raise typer.BadParameter(f"invalid caller {caller!r}: expected g/e/r")
    _check_names(caller_parts)
    reg = _registry(config)
    for scope in scopes:
        _check_scope(scope)
        if reg.add_mint_grant(caller, scope):
            typer.echo(f"mint-granted: {caller} → {scope}")
        else:
            typer.echo(f"already mint-granted: {caller} → {scope}")


@app.command("minters")
def minters_cmd(config: ConfigOption = None) -> None:
    """List all caller → mint-scope relations."""
    minters = _registry(config).storage.minters
    if not minters:
        typer.echo("no minters")
        return
    for caller, scopes in minters.items():
        for scope in scopes:
            typer.echo(f"{caller} → {scope}")


# ----------------------------------------------------------------------
# Human clients — verify-only vault entries (two-hash scheme, see
# port_keeper.clients). `hash` turns a real password into the on-wire
# credential (H1); `set` stores its scrypt hash (H2). Pipe them:
#   echo "$PASS" | port-keeper client hash myuser | port-keeper client set myuser
# A key may be env-namespaced (`dev/myuser`) — it shadows the bare
# `myuser` entry for callers in that env, so one username can hold a
# different password per environment. `hash` always uses the bare
# username: clients present `myuser`, never `dev/myuser`.
# ----------------------------------------------------------------------


@app.command("client")
def client_cmd(
    args: Annotated[
        list[str],
        typer.Argument(
            help="hash|set|del|list [ENV/]USER [SCOPE...] — "
            "hash reads the real password on stdin and prints H1; set "
            "reads H1 on stdin; SCOPEs are g/e/r patterns ('*' per "
            "component, default '*'); ENV/ namespaces the key per "
            "environment",
            metavar="OP [ENV/]USER [SCOPE...]",
        ),
    ],
    config: ConfigOption = None,
) -> None:
    """Manage human client credentials (hash/set/del/list)."""
    from . import clients as clients_mod

    if not args or args[0] == "list":
        clients = _registry(config).storage.clients
        if not clients:
            typer.echo("no clients")
            return
        for user, entry in clients.items():
            typer.echo(f"{user} → {', '.join(entry.scopes)}")
        return
    op = args[0]
    if op not in ("hash", "set", "del"):
        raise typer.BadParameter(
            "expected 'hash', 'set', 'del' or 'list'"
        )
    if len(args) < 2:
        raise typer.BadParameter(f"expected '{op} USER ...'")
    key, scopes = args[1], args[2:]
    env_part, _, user = key.rpartition("/")
    if (
        not _NAME_RE.fullmatch(user)
        or (env_part and not _NAME_RE.fullmatch(env_part))
        or ("/" in user)
    ):
        raise typer.BadParameter(f"invalid client key {key!r}")
    if op == "del":
        if _registry(config).remove_client(key):
            typer.echo(f"{key}: removed")
        else:
            typer.echo(f"{key}: not found", err=True)
            raise typer.Exit(1)
        return
    raw = sys.stdin.read().strip()
    if not raw:
        raise typer.BadParameter(f"pipe the {'password' if op == 'hash' else 'H1 credential'} via stdin")
    if op == "hash":
        # H1 binds the bare username — env prefixes are vault-side
        # namespacing only; the client presents `user`, not `env/user`.
        # Pure hashing — works on client installs too (provisioning
        # happens on the keeper owner, the hash can be computed anywhere).
        typer.echo(clients_mod.client_credential(user, raw))
        return
    for scope in scopes:
        if scope != "*":
            _check_scope(scope)
    _registry(config).set_client(key, clients_mod.hash_credential(raw), scopes or None)
    typer.echo(f"{key}: credential stored (scopes: {', '.join(scopes or ['*'])})")


# ----------------------------------------------------------------------
# Ephemeral envs — file-owner view of what the daemon's /envs serves.
# Workers go through the daemon (`pkeeper env create|release`, the
# stdlib client); these work on registry.yaml directly.
# ----------------------------------------------------------------------


@app.command("env")
def env_cmd(
    args: Annotated[
        list[str],
        typer.Argument(
            help="list | create GROUP | release G/E | reap — ephemeral "
            "envs (keeper-named, TTL-bound throwaway stacks)",
            metavar="OP [ARGS]",
        ),
    ],
    ttl: Annotated[
        int | None,
        typer.Option("--ttl", help="create: lifetime in seconds"),
    ] = None,
    config: ConfigOption = None,
) -> None:
    """Manage ephemeral envs (list/create/release/reap)."""
    import time

    op, rest = args[0], args[1:]
    url = _client_url(config)
    if url is not None:
        # Client install — the daemon owns envs; `reap` is owner-only.
        if op == "reap":
            raise typer.BadParameter(
                "env reap is registry-owner only — this install is a "
                "client (server_url set)"
            )
        try:
            if op == "list":
                envs = client_env_list(server_url=url, wait=3.0)
                if not envs:
                    typer.echo("no ephemeral envs")
                    return
                now = int(time.time())
                for e in envs:
                    ports = " ".join(
                        f"{r}={p}" for r, p in e["ports"].items()
                    )
                    left = max(0, e["expires_at"] - now) // 60
                    typer.echo(
                        f"{e['group']}/{e['env']}\texpires in {left}m\t{ports}"
                    )
                return
            if op == "release":
                group, env = _split_args(rest, "release GROUP/ENV", 2)
                _check_names([group, env])
                try:
                    client_env_release(group, env, server_url=url)
                except ServiceNotFoundError:
                    typer.echo(
                        f"{group}/{env}: no such ephemeral env", err=True
                    )
                    raise typer.Exit(1) from None
                typer.echo(f"{group}/{env}: released")
                return
            if op == "create":
                if len(rest) != 1:
                    raise typer.BadParameter("expected 'create GROUP'")
                group = rest[0]
                _check_names([group])
                entry = client_env_create(group, ttl, server_url=url)
                typer.echo(json.dumps(entry, indent=2))
                return
        except PortKeeperError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from exc
        raise typer.BadParameter("expected list, create, release or reap")
    reg = _registry(config)
    if op == "list":
        envs = reg.storage.envs
        if not envs:
            typer.echo("no ephemeral envs")
            return
        now = int(time.time())
        for e in envs.values():
            ports = " ".join(
                f"{r}={p}" for r, p in reg.env_ports(e.group, e.env).items()
            )
            left = max(0, e.expires_at - now) // 60
            typer.echo(f"{e.group}/{e.env}\texpires in {left}m\t{ports}")
        return
    if op == "reap":
        reaped = reg.reap_expired()
        typer.echo("\n".join(f"{k}: reaped" for k in reaped) or "nothing expired")
        return
    if op == "release":
        group, env = _split_args(rest, "release GROUP/ENV", 2)
        _check_names([group, env])
        if not reg.release_env(group, env):
            typer.echo(f"{group}/{env}: no such ephemeral env", err=True)
            raise typer.Exit(1)
        typer.echo(f"{group}/{env}: released")
        return
    if op == "create":
        if len(rest) != 1:
            raise typer.BadParameter("expected 'create GROUP'")
        group = rest[0]
        _check_names([group])
        eph = load_settings(config).ephemeral
        tpl = eph.templates.get(group)
        if tpl is None:
            typer.echo(f"no ephemeral env template for {group!r}", err=True)
            raise typer.Exit(1)
        ttl_s = min(ttl or tpl.default_ttl, tpl.max_ttl)
        try:
            entry, key = reg.create_env(
                group, tpl.prefix, tpl.roles, tpl.grants, ttl_s, eph.max_envs
            )
        except (EnvLimitError, AllocationError) as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from exc
        typer.echo(json.dumps({
            **entry.model_dump(),
            "ports": reg.env_ports(group, entry.env),
            "minter_key": key,
        }, indent=2))
        return
    raise typer.BadParameter("expected list, create, release or reap")
