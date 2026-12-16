"""Port Keeper — through the repo's vendored stdlib client
(``port-keeper/src/port_keeper/client.py``), the same implementation
every consumer shares: the running daemon over HTTP first, the
``pkeeper`` CLI as fallback — never the direct registry file: a
non-owner user must reach the host daemon as a client, never through
a competing local registry."""
from __future__ import annotations

import importlib.util
from functools import lru_cache

from . import paths


@lru_cache(maxsize=None)
def client_module(path: str | None = None):
    src = path or str(paths.keeper_client())
    spec = importlib.util.spec_from_file_location("bdocker_pk_client", src)
    if spec is None or spec.loader is None:
        raise ImportError(f"port-keeper client not found: {src}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class KeeperError(RuntimeError):
    pass


class Keeper:
    """Thin wrapper over the shared ``client.Keeper``. ``wait`` is
    short: an absent daemon is a reportable state, not something to
    block on."""

    def __init__(self, group: str = paths.GROUP, server_url: str | None = None,
                 wait: float = 1.0, client=None):
        self.group = group
        self.wait = wait
        self.pk = client or client_module().Keeper(
            server_url=server_url, wait=wait)

    def address(self) -> tuple[str, int]:
        return self.pk.address()

    def port(self) -> int:
        return self.pk.port()

    def reachable(self) -> bool:
        return self.pk.reachable()

    def register(self, env: str, role: str) -> int:
        try:
            return self.pk.register(self.group, env, role).port
        except Exception as e:
            raise KeeperError(f"keeper register {self.group}/{env}/{role}: {e}") from e

    def resolve(self, env: str, role: str) -> int | None:
        try:
            return self.pk.resolve(self.group, env, role).port
        except Exception:
            return None

    def launch(self, env: str) -> dict:
        """The keeper ``groups:`` launch profile (folder / sidecar_dir /
        pkeeper_dir / home_dir — the same metadata bdirector eval'd);
        {} when no profile exists."""
        try:
            return self.pk.launch(self.group, env) or {}
        except Exception:
            return {}

    def env_create(self, ttl: int | None = None) -> dict:
        try:
            return self.pk.env_create(self.group, ttl)
        except Exception as e:
            raise KeeperError(
                f"keeper env create {self.group} failed ({e}) — env cap "
                "reached? see `pkeeper env list`") from e

    def env_get(self, env: str) -> dict | None:
        try:
            return self.pk.env_get(self.group, env)
        except Exception:
            return None

    def env_release(self, env: str, key: str) -> bool:
        try:
            self.pk.env_release(self.group, env, key=key)
            return True
        except Exception:
            return False

    def env_list(self) -> list[dict]:
        try:
            return [e for e in self.pk.env_list()
                    if e.get("group") == self.group]
        except Exception:
            return []
