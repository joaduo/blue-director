from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .models import parse_grant

APP_NAME = "port-keeper"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 3000
DEFAULT_PORT_RANGE = (8000, 9000)
DEFAULT_CHUNK_SIZE = 10
CONFIG_ENV_VAR = "PORT_KEEPER_CONFIG"
# Comma-separated hosts (IP or domain; `.suffix` for subdomains, `*`
# for any) a browser page may call the daemon from. Loopback names are
# always allowed; requests without an Origin header are not checked.
ALLOW_ORIGIN_ENV_VAR = "PKEEPER_SERVER_ALLOW_ORIGIN"


class ConfigError(Exception):
    """port_keeper.yaml is missing required structure or has invalid values."""


_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SECRET_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class EnvTemplate:
    """Shape of one group's ephemeral envs (`env create GROUP`).

    ``roles`` get a port each in the env's chunk. ``grants`` are
    ``(caller_role, target)`` pairs seeded at create: ``target`` is a
    bare role (inside the same env) or a full ``g/e/r[:NAME]`` outside
    it — the keeper owner writes the template, so external reads (e.g.
    the shared STT token) are owner-approved, never caller-chosen.
    ``target`` may also be a ``{action: [...], resource: ...}``
    mapping (or a parsed :class:`port_keeper.models.Grant`) to hand
    the env's roles write verbs — e.g. the director's secret-write
    grant on its own env roles."""

    prefix: str
    roles: tuple[str, ...]
    grants: tuple[tuple[str, object], ...] = ()
    default_ttl: int = 24 * 3600
    max_ttl: int = 7 * 24 * 3600


@dataclass(frozen=True)
class EphemeralSettings:
    """`ephemeral:` block — `env create` is unauthenticated (localhost
    only), so the concurrent-env cap and the TTL sweeper are what keep
    it from exhausting the port range."""

    max_envs: int = 8
    sweep_interval: int = 60  # seconds between daemon reaps
    templates: dict[str, EnvTemplate] = field(default_factory=dict)


# Built-in template: the Blue Secretary stack (mirrors
# run_blue_director.sh seed_grants, plus the voice server's read of the
# shared STT token). The `:*` grants hand each role the canonical
# secrets stored on its `shared` mirror (API keys, CLI tokens) — the
# services fall back to them when their own role has no such secret.
# A config `ephemeral.templates` block replaces the built-ins wholesale.
DEFAULT_ENV_TEMPLATES: dict[str, EnvTemplate] = {
    "blue-secretary": EnvTemplate(
        prefix="dev",
        roles=(
            "voice-server",
            "blue-director",
            "blue-agent",
            "blue-agent-secretary",
            "blue-web-client",
        ),
        grants=(
            ("voice-server", "blue-director"),
            ("voice-server", "blue-secretary/shared/stt-server"),
            # The director owns the uploaded-take intake now — it
            # calls the shared STT service itself (detect-speech
            # preflight + transcribe).
            ("blue-director", "blue-secretary/shared/stt-server"),
            ("blue-director", "blue-agent"),
            ("blue-director", "blue-agent-secretary"),
            ("voice-server", "blue-secretary/shared/voice-server:*"),
            ("blue-director", "blue-secretary/shared/blue-director:*"),
            ("blue-agent", "blue-secretary/shared/blue-agent:*"),
            # Same package as blue-agent — reads the same canonical copy.
            ("blue-agent-secretary", "blue-secretary/shared/blue-agent:*"),
            # The env's secrets UI brokers writes through the director —
            # on the env's own roles only, never the shared mirror.
            (
                "blue-director",
                {
                    "action": ["create", "update", "delete"],
                    "resource": "*:*",
                },
            ),
        ),
    ),
}


def _check_name(value: object, what: str) -> str:
    if not isinstance(value, str) or not _NAME_RE.fullmatch(value):
        raise ConfigError(f"ephemeral: invalid {what} {value!r}")
    return value


def _check_target(target: str) -> str:
    key, sep, secret = target.partition(":")
    parts = key.split("/")
    if len(parts) not in (1, 3):
        raise ConfigError(
            f"ephemeral: grant target {target!r} must be ROLE or g/e/r[:NAME]"
        )
    for p in parts:
        if p != "*":
            _check_name(p, "grant target component")
    if sep and secret != "*" and not _SECRET_RE.fullmatch(secret):
        raise ConfigError(f"ephemeral: invalid secret name in {target!r}")
    return target


def _parse_template(group: str, raw: object) -> EnvTemplate:
    if not isinstance(raw, dict):
        raise ConfigError(f"ephemeral.templates.{group} must be a mapping")
    prefix = _check_name(raw.get("prefix", "eph"), "prefix")
    roles_raw = raw.get("roles")
    if not isinstance(roles_raw, list) or not roles_raw:
        raise ConfigError(f"ephemeral.templates.{group}.roles must be a non-empty list")
    roles = tuple(_check_name(r, "role") for r in roles_raw)
    grants = []
    for item in raw.get("grants") or []:
        # "CALLER TARGET" string or a [CALLER, TARGET] pair — TARGET a
        # bare resource (read grant) or an {action, resource} mapping.
        pair = item.split() if isinstance(item, str) else item
        if not isinstance(pair, list | tuple) or len(pair) != 2:
            raise ConfigError(
                f"ephemeral.templates.{group}.grants: expected 'CALLER TARGET', got {item!r}"
            )
        caller = _check_name(pair[0], "grant caller role")
        if caller not in roles:
            raise ConfigError(
                f"ephemeral.templates.{group}.grants: caller {caller!r} is not a template role"
            )
        target = pair[1]
        if isinstance(target, dict):
            resource = _check_target(str(target.get("resource") or ""))
            try:
                grant = parse_grant({**target, "resource": resource})
            except ValueError as exc:
                raise ConfigError(
                    f"ephemeral.templates.{group}.grants: {exc}"
                ) from exc
            grants.append((caller, grant))
        else:
            grants.append((caller, _check_target(str(target))))
    default_ttl = int(raw.get("default_ttl", 24 * 3600))
    max_ttl = int(raw.get("max_ttl", 7 * 24 * 3600))
    if not (60 <= default_ttl <= max_ttl):
        raise ConfigError(
            f"ephemeral.templates.{group}: need 60 <= default_ttl <= max_ttl"
        )
    return EnvTemplate(prefix, roles, tuple(grants), default_ttl, max_ttl)


def _parse_ephemeral(raw: object) -> EphemeralSettings:
    if raw is None:
        return EphemeralSettings(templates=dict(DEFAULT_ENV_TEMPLATES))
    if not isinstance(raw, dict):
        raise ConfigError("ephemeral must be a mapping")
    max_envs = int(raw.get("max_envs", 8))
    sweep = int(raw.get("sweep_interval", 60))
    if max_envs < 0 or sweep < 1:
        raise ConfigError("ephemeral: max_envs >= 0 and sweep_interval >= 1")
    if "templates" in raw:
        templates_raw = raw.get("templates") or {}
        if not isinstance(templates_raw, dict):
            raise ConfigError("ephemeral.templates must be a mapping")
        templates = {
            _check_name(g, "group"): _parse_template(g, t)
            for g, t in templates_raw.items()
        }
    else:
        templates = dict(DEFAULT_ENV_TEMPLATES)
    return EphemeralSettings(max_envs, sweep, templates)


def default_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / APP_NAME


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    port_range: tuple[int, int]
    chunk_size: int
    registry_path: Path
    config_path: Path
    # Daemon URL for clients that can't read the registry file
    # (e.g. agent users seeded with a minimal port_keeper.yaml).
    server_url: str | None = None
    # Launcher's master key — mints identity keys and reads any
    # credential. Kept in this config (launcher-owned), never in the
    # registry copy a service sees. A scoped minter's identity key
    # rides in the same slot: it mints only within its `minters`
    # scope. $PKEEPER_MASTER_KEY wins.
    master_key: str | None = None
    # Ephemeral env limits + per-group templates (`env create`).
    ephemeral: EphemeralSettings = field(
        default_factory=lambda: EphemeralSettings(
            templates=dict(DEFAULT_ENV_TEMPLATES)
        )
    )


def resolve_config_path(config_path: Path | None = None) -> Path:
    if config_path is not None:
        return Path(config_path).expanduser()
    env = os.environ.get(CONFIG_ENV_VAR)
    if env:
        return Path(env).expanduser()
    return default_config_dir() / "port_keeper.yaml"


def load_settings(config_path: Path | None = None) -> Settings:
    path = resolve_config_path(config_path)
    raw: dict = {}
    if path.exists():
        try:
            raw = yaml.safe_load(path.read_text()) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"{path}: expected a YAML mapping")

    port_range_raw = raw.get("port_range", list(DEFAULT_PORT_RANGE))
    if not (isinstance(port_range_raw, list | tuple) and len(port_range_raw) == 2):
        raise ConfigError("port_range must be a two-item list [start, end]")
    start, end = int(port_range_raw[0]), int(port_range_raw[1])
    if not (1 <= start <= end <= 65535):
        raise ConfigError(f"invalid port_range {port_range_raw!r}")

    host = str(raw.get("host", DEFAULT_HOST))
    if host != DEFAULT_HOST:
        raise ConfigError(f"host must be {DEFAULT_HOST}: Port Keeper is localhost-only")

    port = int(raw.get("port", DEFAULT_PORT))
    if not (1 <= port <= 65535):
        raise ConfigError(f"invalid port {port!r}")

    chunk_size = int(raw.get("chunk_size", DEFAULT_CHUNK_SIZE))
    if chunk_size < 1:
        raise ConfigError(f"invalid chunk_size {chunk_size!r}")

    registry_raw = raw.get("registry")
    registry_path = (
        Path(registry_raw).expanduser()
        if registry_raw
        else default_config_dir() / "registry.yaml"
    )

    server_url_raw = raw.get("server_url")
    server_url = str(server_url_raw).rstrip("/") if server_url_raw else None

    master_key_raw = raw.get("master_key")
    master_key = (
        os.environ.get("PKEEPER_MASTER_KEY")
        or (str(master_key_raw) if master_key_raw else None)
    )

    return Settings(
        host=host,
        port=port,
        port_range=(start, end),
        chunk_size=chunk_size,
        registry_path=registry_path,
        config_path=path,
        server_url=server_url,
        master_key=master_key,
        ephemeral=_parse_ephemeral(raw.get("ephemeral")),
    )


def load_launch_profile(
    config_path: Path, group: str, env: str
) -> dict | None:
    """Return the `groups -> group -> env` launch block, or None.

    Read fresh from disk on every call: the file is small and launch
    profiles are meant to be hand-edited without restarting the daemon.
    """
    path = Path(config_path)
    if not path.exists():
        return None
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(raw, dict):
        return None
    profile = ((raw.get("groups") or {}).get(group) or {}).get(env)
    return profile if isinstance(profile, dict) else None
