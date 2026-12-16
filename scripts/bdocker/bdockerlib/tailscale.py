"""Tailscale Serve — CLI resolution, allow-list env, `serve status` parsing.

The mounts live inside tailscaled (``serve --bg`` persists them), so the
only state to inspect is what ``tailscale serve status`` reports: one
``https://<host>[:<port>]`` block per published port with
``|-- /path proxy <target>`` mount lines.
"""
from __future__ import annotations

import os
import platform
import shutil
from pathlib import Path

APP_CLI = Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")
DEFAULT_TAILNET = "example.ts.net"


def cli(path: str | None = None) -> str | None:
    """The tailscale CLI — PATH first, the Tailscale.app bundle second.
    ``path`` overrides the PATH searched (the host launcher probes with
    its captured environ)."""
    found = shutil.which("tailscale", path=path)
    if found:
        return found
    if APP_CLI.is_file() and os.access(APP_CLI, os.X_OK):
        return str(APP_CLI)
    return None


def allow_env() -> dict:
    """TAILNET_NAME + the Host/Origin allow-list vars the stack needs on
    the tailnet — the same defaults bdirector exports; disabled on
    Linux. An operator's own value always wins."""
    if platform.system() == "Linux":
        return {}
    tailnet = os.environ.get("TAILNET_NAME", DEFAULT_TAILNET)
    out = {"TAILNET_NAME": tailnet}
    for var in ("BLUE_WEB_CLIENT_ALLOW_HOST", "BLUE_DIRECTOR_ALLOW_ORIGIN",
                "VOICE_SERVER_ALLOW_ORIGIN"):
        out[var] = os.environ.get(var, tailnet)
    return out


def _block_port(header: str) -> str:
    """The https port a `serve status` header line is bound to — the
    default 443 when the URL carries no explicit port."""
    host = header.split()[0].split("://", 1)[-1]
    return host.rsplit(":", 1)[-1] if ":" in host else "443"


def mounts(status: str, port) -> dict[str, str]:
    """path -> proxy target for the `serve status` block bound to :port."""
    out: dict[str, str] = {}
    on = False
    for line in status.splitlines():
        tok = line.split()
        if not tok:
            continue
        if tok[0].startswith(("https://", "http://")):
            on = _block_port(line) == str(port)
            continue
        if on and "proxy" in tok:
            i = tok.index("proxy")
            if i > 0 and i + 1 < len(tok):
                out[tok[i - 1]] = tok[i + 1]
    return out


def target_port(target: str) -> int:
    """The backend port of a proxy target ('' → 0)."""
    try:
        return int(target.rsplit(":", 1)[-1].rstrip("/"))
    except (ValueError, IndexError):
        return 0
