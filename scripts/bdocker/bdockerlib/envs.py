"""Environment model.

Three classes:

- ``fixed``     — the ``dev`` / ``beta`` singletons (keeper-registered
                  ports, persistent home under ~/.local/share).
- ``custom``    — any other operator-chosen name (e.g. ``dev_e2e``);
                  behaves like a fixed env.
- ``ephemeral`` — keeper-allocated (``env create``): the keeper names it
                  (``dev-<hex>``), allocates its ports in a fresh chunk
                  and hands back a scoped minter key. State is per
                  worktree under ``<repo>/.bdocker-env/``.

The compose project of an env is its name (``bsec docker up`` renders
``docker compose -p <env>``) — unique for ephemeral envs by keeper
construction, and fixed names never collide with ``dev-<hex>``.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config, paths

FIXED = ("dev", "beta")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
EPHEMERAL_RE = re.compile(r"^dev-[0-9a-f]{4,}$")

# Per-env Tailscale Serve https ports — the "out of the box" mapping
# bdirector already applies (beta → 443, dev → 8443). Custom and
# ephemeral envs stay unpublished without an explicit --ts-port.
TS_PORTS = {"beta": "443", "dev": "8443"}

# Keeper role -> host launcher -p key (host-service delegation;
# "legacy" refers to the blauncher service table, kept for
# the legacy_* symbol names — the delegation target is scripts/blauncher).
LEGACY_PORT_KEYS = {
    "voice-server": "vo",
    "blue-director": "dr",
    "blue-agent": "wk",
    "blue-agent-secretary": "sec",
    "blue-web-client": "web",
    "blue-sms-client": "sms",
    "stt-server": "stt",
}


class EnvError(ValueError):
    pass


def validate_name(name: str) -> str:
    if not _NAME_RE.match(name or ""):
        raise EnvError(
            f"invalid env name {name!r} — lowercase letters, digits, '-' "
            "or '_', starting with a letter")
    return name


def classify(name: str) -> str:
    if name in FIXED:
        return "fixed"
    if EPHEMERAL_RE.match(name):
        return "ephemeral"
    return "custom"


def compose_project(name: str) -> str:
    return validate_name(name)


def resolve_ts_port(name: str, kind: str, cli_value: str, enabled: bool,
                    config_value=None, host_env: bool = False) -> str:
    """Effective Tailscale Serve https port for an env.

    ``--no-tailscale`` (``enabled=False``) opts out entirely. An
    explicit ``--ts-port`` always wins — on Linux too (the historical
    "no tailscale on Linux" stance assumed host envs were loopback
    test beds; a real Linux host on the tailnet IS a server). Then
    the env's ``bdocker.tailscale`` config (``false`` → unpublished,
    ``true``/``auto`` → the default port, a number → that port);
    fixed envs take their ``TS_PORTS`` default; Linux host envs
    default to :443 — a headless host env lives to be published.
    Custom/ephemeral envs on other platforms stay unpublished — they
    need a manual port decision.
    """
    if not enabled:
        return ""
    if cli_value:
        return cli_value
    if config_value is not None:
        if config_value in (False, "false", "off", "no"):
            return ""
        if config_value in (True, "true", "auto", "yes"):
            return TS_PORTS.get(name, "443")
        return str(config_value)
    if kind == "fixed":
        return TS_PORTS.get(name, "")
    if host_env and platform.system() == "Linux":
        return "443"
    return ""


@dataclass
class EnvSpec:
    name: str
    kind: str
    home: Path
    home_explicit: bool = False
    ports: dict = field(default_factory=dict)   # keeper role -> port
    minter_key: str | None = None
    expires_at: float | None = None
    state_root: Path | None = None              # ephemeral only

    @property
    def agent_config(self) -> Path:
        return paths.env_config_files(self.name)[0]

    @property
    def voice_config(self) -> Path:
        return paths.env_config_files(self.name)[1]

    @property
    def compose_project(self) -> str:
        return compose_project(self.name)

    @property
    def compose_dir(self) -> Path:
        return paths.docker_project_dir(self.name)

    def shim_dir(self) -> Path:
        """Directory holding this worktree's HTTP-only ``pkeeper`` shim.

        Ephemeral envs keep it beside their keeper state; fixed/custom
        envs use the user-level bdocker state. The shim is private to
        bdocker's child processes — the operator's own ``pkeeper`` is
        never modified."""
        return self.state_root / "bin" if self.state_root else paths.state_dir() / "bin"

    def subprocess_env(self) -> dict:
        """Extra env for every child: BLUEDIRECTOR_ENV, the HTTP-only
        pkeeper shim first on PATH, and — ephemeral envs — the minter
        key (launch-only; the host launcher unsets it after minting)."""
        extra = {"BLUEDIRECTOR_ENV": self.name}
        shim = self.shim_dir()
        extra["PATH"] = f"{shim}:{os.environ.get('PATH', '')}"
        if self.minter_key:
            extra["PKEEPER_MASTER_KEY"] = self.minter_key
        return extra


def resolve_home(name: str, cli_home: str | None, cfg: dict | None) -> tuple[Path, bool]:
    """--home > agent.secretary.user.path > default data dir.
    ``user.path`` follows the agent-relative contract — ``~`` is the
    declared account's home (``config.resolve_user_path``).
    Returns (home, explicit)."""
    if cli_home:
        return Path(cli_home).expanduser().resolve(), True
    u = config.secretary_user(cfg)
    p = u.get("path")
    if p:
        return config.resolve_user_path(
            str(u.get("name") or ""), str(p)).resolve(), False
    return config.default_home(name).resolve(), False


# -- ephemeral state (per worktree) -------------------------------------------


def ephemeral_root(repo: Path = paths.REPO) -> Path:
    return repo / ".bdocker-env"


def default_ephemeral_home(repo: Path = paths.REPO) -> Path:
    return repo / ".bdocker-home"


def load_ephemeral(repo: Path = paths.REPO) -> dict | None:
    f = ephemeral_root(repo) / "state.json"
    if not f.is_file():
        return None
    try:
        data = json.loads(f.read_text())
    except json.JSONDecodeError:
        return None
    if not data.get("env") or not data.get("minter_key"):
        return None
    return data


def save_ephemeral(data: dict, repo: Path = paths.REPO) -> Path:
    root = ephemeral_root(repo)
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    f = root / "state.json"
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
    os.chmod(f, 0o600)
    return f


def install_shim(repo: Path = paths.REPO, root: Path | None = None) -> Path:
    """Install a private ``pkeeper`` shim backed by the stdlib HTTP client.

    It shadows a full CLI only inside bdocker's child environments; the
    full CLI prefers the user's local registry file when one exists,
    which would split fixed envs away from the shared keeper daemon."""
    d = root or ephemeral_root(repo) / "bin"
    d.mkdir(parents=True, exist_ok=True)
    shim = d / "pkeeper"
    text = f'#!/bin/sh\nexec python3 "{paths.keeper_client(repo)}" "$@"\n'
    if not shim.is_file() or shim.read_text() != text:
        shim.write_text(text)
    shim.chmod(0o755)
    return shim


def ephemeral_spec(data: dict, repo: Path = paths.REPO) -> EnvSpec:
    if data["env"] in FIXED:
        raise EnvError(f"refusing ephemeral state naming fixed env {data['env']!r}")
    return EnvSpec(
        name=validate_name(data["env"]), kind="ephemeral",
        home=Path(data["home"]), home_explicit=True,
        ports=dict(data.get("ports") or {}),
        minter_key=data["minter_key"], expires_at=data.get("expires_at"),
        state_root=ephemeral_root(repo),
    )


# -- last-up fingerprints (drift detection) -----------------------------------


def config_fingerprint(spec: EnvSpec) -> str:
    h = hashlib.sha256()
    for p in (spec.agent_config, spec.voice_config):
        h.update(str(p).encode())
        h.update(p.read_bytes() if p.is_file() else b"<missing>")
    h.update(str(spec.home).encode())
    return h.hexdigest()


def _record_file(name: str) -> Path:
    return paths.state_dir() / f"{name}.json"


def record_up(spec: EnvSpec, **extra) -> None:
    f = _record_file(spec.name)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({
        "env": spec.name, "kind": spec.kind, "home": str(spec.home),
        "config_sha": config_fingerprint(spec), "up_at": time.time(),
        "ports": spec.ports, **extra,
    }, indent=2, sort_keys=True))


def last_up(name: str) -> dict | None:
    f = _record_file(name)
    try:
        return json.loads(f.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def forget_up(name: str) -> None:
    _record_file(name).unlink(missing_ok=True)
