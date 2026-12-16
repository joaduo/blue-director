"""Host probes — HTTP health, port occupancy and listener ownership.

Health is probed, never inferred from screen sessions or process lists:
another OS user's processes are invisible, but their ports answer."""
from __future__ import annotations

import os
import socket
import subprocess
import urllib.error
import urllib.request


def http_ok(port: int, path: str = "/", timeout: float = 1.5) -> bool:
    """True when 127.0.0.1:<port><path> answers with a non-5xx status
    (a 401/404 still proves a live HTTP server)."""
    if not port:
        return False
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}{path}", timeout=timeout
        ) as res:
            return res.status < 500
    except urllib.error.HTTPError as e:
        return e.code < 500
    except Exception:
        return False


def port_in_use(port: int, timeout: float = 0.5) -> bool:
    if not port:
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex(("127.0.0.1", port)) == 0


def ssh_banner(port: int, timeout: float = 1.5) -> str:
    """The sshd banner on 127.0.0.1:<port> ('SSH-2.0-...') or '' —
    distinguishes a real ssh endpoint (the shared gitserver) from any
    other listener squatting on the keeper port."""
    if not port:
        return ""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
            s.settimeout(timeout)
            banner = s.recv(255).splitlines()[0].decode("ascii", "replace")
    except (OSError, IndexError):
        return ""
    return banner if banner.startswith("SSH-") else ""


def listener_uid(port: int) -> int | None:
    """uid of the process listening on the port — None when unknown
    (no lsof, or another user's process lsof can't inspect)."""
    try:
        out = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fu"],
            capture_output=True, text=True, timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        if line.startswith("u") and line[1:].isdigit():
            return int(line[1:])
    return None


def ownership(port: int) -> str:
    """'mine' | 'foreign' | 'unknown' for a listening port."""
    uid = listener_uid(port)
    if uid is None:
        return "unknown"
    return "mine" if uid == os.getuid() else "foreign"
