"""The shared Port Keeper client for `bsec` — the checkout's vendored
``port-keeper/src/port_keeper/client.py`` loaded by path, so every
consumer (host and container) runs the same implementation: HTTP to
the running daemon first, the ``pkeeper`` CLI as fallback, with
combined error detail.

``client_module()`` returns None where the file is absent — callers
then keep their no-keeper behavior (deterministic fallback ports,
seeded-credentials-only flows)."""
from __future__ import annotations

import importlib.util
import shutil
from functools import lru_cache
from pathlib import Path

from .users import _repo_root


def _client_src() -> Path:
    return (
        _repo_root() / "port-keeper" / "src" / "port_keeper" / "client.py"
    )


@lru_cache(maxsize=None)
def client_module():
    """port_keeper.client loaded by path; None when the checkout
    doesn't ship it."""
    src = _client_src()
    if not src.is_file():
        return None
    spec = importlib.util.spec_from_file_location(
        "bsec_pk_client", src
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def client(**kw):
    """A ``client.Keeper`` bound to this process — None when the
    vendored client.py is unavailable."""
    mod = client_module()
    return mod.Keeper(**kw) if mod is not None else None


def pkeeper_bin() -> str | None:
    mod = client_module()
    if mod is not None:
        return mod.pkeeper_bin()
    found = shutil.which("pkeeper")
    if found:
        return found
    candidate = Path("~/.local/bin/pkeeper").expanduser()
    return str(candidate) if candidate.exists() else None


def available(wait: float = 1.0) -> bool:
    """Any usable Port Keeper path — the :3000 daemon (HTTP) or the
    `pkeeper` CLI."""
    k = client(wait=wait)
    if k is not None:
        return k.available()
    return pkeeper_bin() is not None
