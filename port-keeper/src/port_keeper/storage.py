from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import yaml
from pydantic import ValidationError

from .models import (
    ClientEntry,
    CredentialEntry,
    EnvEntry,
    Grant,
    ServiceRecord,
    parse_grant,
)

try:
    import fcntl
except ImportError:  # non-POSIX: no file locking
    fcntl = None

REGISTRY_VERSION = 3


class RegistryCorruptError(Exception):
    """registry.yaml contains invalid data."""


class Storage:
    """YAML-backed service registry with mtime-based hot reload.

    Holds these sections — ``services`` (port records, ``token`` is the
    role's access token), ``credentials`` (per-role identity key +
    named secrets), ``grants`` (caller → :class:`~.models.Grant`
    entries — ``g/e/r[:NAME]`` targets with an action set), ``minters``
    (caller → ``g/e/r`` scope patterns it may mint identities for),
    ``clients`` (human credentials), ``envs`` (ephemeral env
    bookkeeping, keyed ``group/env``) and ``master`` (the launcher's
    mint key). All hot-reload together; writes always round-trip the
    whole state.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._services: list[ServiceRecord] = []
        self._credentials: dict[str, CredentialEntry] = {}
        self._grants: dict[str, list[Grant]] = {}
        self._minters: dict[str, list[str]] = {}
        self._clients: dict[str, ClientEntry] = {}
        self._envs: dict[str, EnvEntry] = {}
        self._master_key: str | None = None
        self._signature: tuple[int, int] | None = None

    @property
    def services(self) -> list[ServiceRecord]:
        return self._services

    @property
    def credentials(self) -> dict[str, CredentialEntry]:
        return self._credentials

    @property
    def grants(self) -> dict[str, list[Grant]]:
        return self._grants

    @property
    def minters(self) -> dict[str, list[str]]:
        return self._minters

    @property
    def clients(self) -> dict[str, ClientEntry]:
        return self._clients

    @property
    def envs(self) -> dict[str, EnvEntry]:
        return self._envs

    @property
    def master_key(self) -> str | None:
        return self._master_key

    @master_key.setter
    def master_key(self, value: str | None) -> None:
        self._master_key = value

    @property
    def audit_path(self) -> Path:
        """Append-only JSONL audit trail for secret writes — one
        ``{ts, actor, verb, target, name}`` line per change; values
        are never recorded."""
        return self.path.with_name(f"{self.path.stem}.audit.jsonl")

    def append_audit(self, record: dict) -> None:
        """Append one audit line; failures degrade to a silent skip —
        a read-only filesystem must not break secret writes."""
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_path.open("a") as fh:
                fh.write(json.dumps(record) + "\n")
        except OSError:
            pass

    def load(self) -> None:
        """Initial load at startup. Raises RegistryCorruptError on bad data."""
        self._apply(self._parse())
        self._signature = self._stat()

    def maybe_reload(self) -> bool:
        """Re-parse if the file changed on disk. Returns True if reloaded.

        On corrupt data the previous in-memory state is preserved.
        """
        signature = self._stat()
        if signature == self._signature:
            return False
        self._apply(self._parse())
        return True

    def write(self, services: list[ServiceRecord] | None = None) -> None:
        """Atomically replace the registry file and refresh the signature.

        ``services`` replaces the service list when given; the
        credential sections always serialize their current state.
        """
        if services is not None:
            self._services = list(services)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict = {
            "version": REGISTRY_VERSION,
            "services": [
                s.model_dump(exclude_none=True) for s in self._services
            ],
        }
        if self._credentials:
            payload["credentials"] = {
                key: entry.model_dump(exclude_none=True, exclude_defaults=True)
                for key, entry in self._credentials.items()
            }
        if self._grants:
            payload["grants"] = {
                caller: [g.dump() for g in grants]
                for caller, grants in self._grants.items()
            }
        if self._minters:
            payload["minters"] = dict(self._minters)
        if self._clients:
            payload["clients"] = {
                key: entry.model_dump(exclude_none=True, exclude_defaults=True)
                for key, entry in self._clients.items()
            }
        if self._envs:
            payload["envs"] = {
                key: entry.model_dump() for key, entry in self._envs.items()
            }
        if self._master_key:
            payload["master"] = {"key": self._master_key}
        fd, tmp_name = tempfile.mkstemp(
            dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w") as fh:
                yaml.safe_dump(payload, fh, sort_keys=False)
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self.path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        self._signature = self._stat()

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Exclusive cross-process lock for read-modify-write sections.

        Uses a sibling ``registry.yaml.lock`` file (flock on the registry
        itself would be racy — ``os.replace`` swaps the inode). No-op on
        platforms without ``fcntl``.
        """
        if fcntl is None:
            yield
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(f"{self.path.name}.lock")
        with open(lock_path, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _stat(self) -> tuple[int, int] | None:
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _apply(
        self,
        parsed: tuple[
            list[ServiceRecord],
            dict[str, CredentialEntry],
            dict[str, list[Grant]],
            dict[str, list[str]],
            dict[str, ClientEntry],
            dict[str, EnvEntry],
            str | None,
        ],
    ) -> None:
        (
            self._services,
            self._credentials,
            self._grants,
            self._minters,
            self._clients,
            self._envs,
            self._master_key,
        ) = parsed
        self._signature = self._stat()

    def _parse(
        self,
    ) -> tuple[
        list[ServiceRecord],
        dict[str, CredentialEntry],
        dict[str, list[Grant]],
        dict[str, list[str]],
        dict[str, ClientEntry],
        dict[str, EnvEntry],
        str | None,
    ]:
        if not self.path.exists():
            return [], {}, {}, {}, {}, {}, None
        try:
            data = yaml.safe_load(self.path.read_text())
        except yaml.YAMLError as exc:
            raise RegistryCorruptError(f"{self.path}: invalid YAML: {exc}") from exc
        if data is None:
            return [], {}, {}, {}, {}, {}, None
        if not isinstance(data, dict) or not isinstance(data.get("services"), list):
            raise RegistryCorruptError(
                f"{self.path}: expected a mapping with a 'services' list"
            )
        try:
            services = [
                ServiceRecord.model_validate(item) for item in data["services"]
            ]
            raw_credentials = data.get("credentials") or {}
            if not isinstance(raw_credentials, dict):
                raise TypeError("'credentials' must be a mapping")
            credentials = {
                str(key): CredentialEntry.model_validate(value or {})
                for key, value in raw_credentials.items()
            }
            raw_grants = data.get("grants") or {}
            if not isinstance(raw_grants, dict):
                raise TypeError("'grants' must be a mapping")
            grants = {}
            for caller, targets in raw_grants.items():
                if not isinstance(targets, list):
                    raise ValueError(
                        f"grants[{caller!r}] must be a list of "
                        "'g/e/r[:NAME]' or {action, resource} entries"
                    )
                grants[str(caller)] = [
                    parse_grant(t) for t in targets
                ]
            raw_minters = data.get("minters") or {}
            if not isinstance(raw_minters, dict):
                raise TypeError("'minters' must be a mapping")
            minters = {}
            for caller, scopes in raw_minters.items():
                if not isinstance(scopes, list) or not all(
                    isinstance(t, str) for t in scopes
                ):
                    raise ValueError(
                        f"minters[{caller!r}] must be a list of 'g/e/r'"
                    )
                minters[str(caller)] = [str(t) for t in scopes]
            master = data.get("master") or {}
            if not isinstance(master, dict):
                raise TypeError("'master' must be a mapping")
            master_key = master.get("key")
            if master_key is not None and not isinstance(master_key, str):
                raise ValueError("master.key must be a string")
            raw_clients = data.get("clients") or {}
            if not isinstance(raw_clients, dict):
                raise TypeError("'clients' must be a mapping")
            clients = {
                str(key): ClientEntry.model_validate(value or {})
                for key, value in raw_clients.items()
            }
            raw_envs = data.get("envs") or {}
            if not isinstance(raw_envs, dict):
                raise TypeError("'envs' must be a mapping")
            envs = {
                str(key): EnvEntry.model_validate(value or {})
                for key, value in raw_envs.items()
            }
        except (ValidationError, TypeError, ValueError) as exc:
            raise RegistryCorruptError(
                f"{self.path}: invalid entry: {exc}"
            ) from exc
        return services, credentials, grants, minters, clients, envs, master_key
