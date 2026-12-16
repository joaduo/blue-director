from __future__ import annotations

import logging
import secrets
import socket
import threading
import time

from . import clients as clients_mod
from .models import (
    GRANT_ACTIONS,
    ClientEntry,
    CredentialEntry,
    EnvEntry,
    Grant,
    ServiceRecord,
    parse_grant,
)
from .storage import Storage

log = logging.getLogger(__name__)

BIND_HOST = "127.0.0.1"
MASTER = "master"  # caller id for the launcher's key


class AllocationError(Exception):
    """No port could be allocated (chunk full or range exhausted)."""


class PinConflictError(Exception):
    """The requested port is already assigned to another service."""


class EnvLimitError(Exception):
    """The concurrent ephemeral env cap is reached."""


class GrantDeniedError(Exception):
    """The caller holds no grant covering this verb on the target."""


class SecretExistsError(Exception):
    """A create-mode write found the secret already present."""


class SecretMissingError(Exception):
    """An update/delete write found no such secret."""


# Role name of an ephemeral env's launcher identity — the env-scoped
# minter (`g/<env>/launcher`, mint scope `g/<env>/*`).
ENV_LAUNCHER_ROLE = "launcher"


def port_is_free(port: int, host: str = BIND_HOST) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def _new_token() -> str:
    return secrets.token_urlsafe(32)


class Registry:
    """Port allocation and lookup over the loaded service records."""

    def __init__(
        self, storage: Storage, port_range: tuple[int, int], chunk_size: int
    ) -> None:
        self.storage = storage
        self.start, self.end = port_range
        self.chunk_size = chunk_size
        self._lock = threading.Lock()

    def get(self, group: str, env: str, role: str) -> ServiceRecord | None:
        for rec in self.storage.services:
            if rec.group == group and rec.env == env and rec.role == role:
                return rec
        return None

    def list(self) -> list[ServiceRecord]:
        return list(self.storage.services)

    def register(
        self, group: str, env: str, role: str, want_token: bool = False
    ) -> ServiceRecord:
        # threading.Lock serializes in-process callers; the file lock
        # serializes concurrent CLI processes and the daemon.
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            existing = self.get(group, env, role)
            if existing is not None:
                if want_token and existing.token is None:
                    existing.token = _new_token()
                    self.storage.write(self.storage.services)
                return existing
            record = ServiceRecord(
                group=group,
                env=env,
                role=role,
                port=self._allocate(group, env),
                token=_new_token() if want_token else None,
            )
            self.storage.write([*self.storage.services, record])
            return record

    def pin(
        self, group: str, env: str, role: str, port: int, force: bool = False
    ) -> ServiceRecord:
        """Assign an exact port to a service, bypassing chunk allocation.

        Re-pinning an existing record updates its port (token kept).
        A port already held by another record raises PinConflictError
        unless ``force`` evicts it. Out-of-range ports are allowed and do
        not consume chunk slots.
        """
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            services = self.storage.services
            holder = next(
                (
                    s
                    for s in services
                    if s.port == port
                    and not (
                        s.group == group and s.env == env and s.role == role
                    )
                ),
                None,
            )
            if holder is not None:
                if not force:
                    raise PinConflictError(
                        f"port {port} is already assigned to "
                        f"{holder.group}/{holder.env}/{holder.role} "
                        "(pass force to take it over)"
                    )
                services.remove(holder)
            existing = self.get(group, env, role)
            if existing is not None:
                existing.port = port
                self.storage.write(services)
                return existing
            record = ServiceRecord(
                group=group, env=env, role=role, port=port
            )
            self.storage.write([*services, record])
            return record

    def release(self, group: str, env: str, role: str) -> bool:
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            services = self.storage.services
            kept = [
                s
                for s in services
                if not (s.group == group and s.env == env and s.role == role)
            ]
            if len(kept) == len(services):
                return False
            self.storage.write(kept)
            return True

    # --------------------------------------------------------------
    # Credential vault — identity keys, access tokens, secrets, grants
    # --------------------------------------------------------------

    @staticmethod
    def _key(group: str, env: str, role: str) -> str:
        return f"{group}/{env}/{role}"

    def caller_of(self, key: str | None) -> str | None:
        """Map a Bearer key to its caller id: ``"master"``, a
        ``"g/e/r"`` identity, or None when the key matches nothing."""
        if not key:
            return None
        if self.storage.master_key and key == self.storage.master_key:
            return MASTER
        for triple, entry in self.storage.credentials.items():
            if entry.identity_key and key == entry.identity_key:
                return triple
        return None

    @staticmethod
    def _grant_covers(
        grant: Grant, group: str, env: str, role: str, name: str | None
    ) -> bool:
        """Whether the grant's ``resource`` reaches ``g/e/r[:name]``.

        The resource's key part follows mint-scope rules — exactly
        three components, ``*`` matching any single component. The
        ``:sec`` suffix pins one secret name or ``*`` for all of them;
        a bare ``g/e/r`` resource reaches the role's access token only
        (``name`` None), never a named secret.
        """
        key, sep, sec = grant.resource.partition(":")
        parts = key.split("/")
        if len(parts) != 3 or not all(
            pat == "*" or pat == val
            for pat, val in zip(parts, (group, env, role))
        ):
            return False
        if name is None:
            return not sep
        return bool(sep) and (sec == "*" or sec == name)

    def _grant_actions(
        self, caller: str, group: str, env: str, role: str,
        name: str | None = None,
    ) -> set[str]:
        """The union of actions ``grants[caller]`` gives on the target."""
        return {
            action
            for grant in self.storage.grants.get(caller) or []
            if self._grant_covers(grant, group, env, role, name)
            for action in grant.actions
        }

    def authorized(
        self, caller: str | None, group: str, env: str, role: str,
        name: str | None = None,
    ) -> bool:
        """Read ACL: the master reads everything; a role reads its own
        credentials; anything else needs a ``read`` grant covering
        ``target[:name]``. A ``target:*`` grant covers every named
        secret of the target (never its access token) — the shape used
        to hand a whole env the canonical ``g/shared/<role>`` secrets."""
        if caller is None:
            return False
        if caller == MASTER:
            return True
        target = self._key(group, env, role)
        if caller == target:
            return True  # self-read is implicit
        return "read" in self._grant_actions(caller, group, env, role, name)

    def can_write(
        self,
        caller: str | None,
        group: str,
        env: str,
        role: str,
        name: str,
        verb: str,
    ) -> bool:
        """Write ACL: the master writes anything; everyone else needs
        the verb (``create``/``update``/``delete``) granted on
        ``target:name`` or ``target:*``. Unlike reads there is no
        implicit self-write — secret writes are always explicit
        grants, so a compromised role cannot clobber even its own
        vault entry."""
        if not caller or verb not in ("create", "update", "delete"):
            return False
        if caller == MASTER:
            return True
        return verb in self._grant_actions(caller, group, env, role, name)

    def can_inspect(
        self, caller: str | None, group: str, env: str, role: str
    ) -> bool:
        """Whether the caller may see *which* secrets a role holds
        (names only — metadata, never values): master, the role
        itself, or any caller holding some grant on that role."""
        if not caller:
            return False
        if caller == MASTER or caller == self._key(group, env, role):
            return True
        return any(
            self._scope_matches(
                grant.resource.partition(":")[0], group, env, role
            )
            for grant in self.storage.grants.get(caller) or []
        )

    def secret_names(self, group: str, env: str, role: str) -> list[str]:
        """The role's secret names, sorted — values stay vault-side."""
        entry = self.storage.credentials.get(self._key(group, env, role))
        return sorted(entry.secrets) if entry else []

    @staticmethod
    def _scope_matches(
        scope: str, group: str, env: str, role: str
    ) -> bool:
        """A mint scope is ``g/e/r`` where ``*`` matches any single
        component (e.g. ``blue-secretary/dev/*`` covers every role in
        the dev env of that group — and nothing else)."""
        parts = scope.split("/")
        if len(parts) != 3:
            return False
        return all(
            pat == "*" or pat == val
            for pat, val in zip(parts, (group, env, role))
        )

    def can_mint(
        self, caller: str | None, group: str, env: str, role: str
    ) -> bool:
        """Whether ``caller`` may mint ``g/e/r``'s identity key — the
        master always; a service identity only within a scope listed
        under ``minters[caller]``. Scoped minters let a per-env
        launcher (e.g. the dev stack's) mint its own stack's roles
        without holding the global master key."""
        if caller == MASTER:
            return True
        if not caller:
            return False
        return any(
            self._scope_matches(scope, group, env, role)
            for scope in self.storage.minters.get(caller) or []
        )

    def mint_identity(self, group: str, env: str, role: str) -> str:
        """Return the role's identity key, creating it on first ask."""
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            key = self._key(group, env, role)
            entry = self.storage.credentials.get(key)
            if entry is None:
                entry = CredentialEntry()
                self.storage.credentials[key] = entry
            if entry.identity_key is None:
                entry.identity_key = _new_token()
                self.storage.write()
            return entry.identity_key

    def credential(
        self, group: str, env: str, role: str, name: str | None = None
    ) -> str | None:
        """The role's access token (``name`` None) or one named
        secret. Returns None when there is no such credential; the
        access token is minted on demand for a registered service."""
        if name is None:
            with self._lock, self.storage.locked():
                self.storage.maybe_reload()
                rec = self.get(group, env, role)
                if rec is None:
                    return None
                if rec.token is None:
                    rec.token = _new_token()
                    self.storage.write(self.storage.services)
                return rec.token
        entry = self.storage.credentials.get(self._key(group, env, role))
        if entry is None:
            return None
        return entry.secrets.get(name)

    def _set_locked(
        self,
        group: str,
        env: str,
        role: str,
        name: str,
        value: str,
        actor: str,
    ) -> str:
        """Locked-section write; audits and returns the applied verb."""
        key = self._key(group, env, role)
        entry = self.storage.credentials.get(key)
        if entry is None:
            entry = CredentialEntry()
            self.storage.credentials[key] = entry
        verb = "updated" if name in entry.secrets else "created"
        entry.secrets[name] = value
        self.storage.write()
        self._audit(actor, verb, key, name)
        return verb

    def _audit(self, actor: str, verb: str, target: str, name: str) -> None:
        """One append-only audit line per secret change — who, what
        verb, which ``g/e/r:name``; the value is never recorded."""
        record = {
            "ts": int(time.time()),
            "actor": actor,
            "verb": verb,
            "target": target,
            "name": name,
        }
        self.storage.append_audit(record)
        log.info("secret %s: %s:%s by %s", verb, target, name, actor)

    def set_secret(
        self,
        group: str,
        env: str,
        role: str,
        name: str,
        value: str,
        *,
        actor: str = "owner",
    ) -> str:
        """Unconditional owner-path write — the file-owner CLI.
        Returns the applied verb (``created``/``updated``)."""
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            return self._set_locked(group, env, role, name, value, actor)

    def remove_secret(
        self,
        group: str,
        env: str,
        role: str,
        name: str,
        *,
        actor: str = "owner",
    ) -> bool:
        """Owner-path delete; False when no such secret exists."""
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            key = self._key(group, env, role)
            entry = self.storage.credentials.get(key)
            if entry is None or name not in entry.secrets:
                return False
            del entry.secrets[name]
            self.storage.write()
            self._audit(actor, "deleted", key, name)
            return True

    def write_secret(
        self,
        caller: str | None,
        group: str,
        env: str,
        role: str,
        name: str,
        value: str,
        *,
        mode: str | None = None,
    ) -> str:
        """ACL-checked secret write (the daemon path). ``mode`` pins
        the verb — ``create`` fails on an existing secret
        (:class:`SecretExistsError`), ``update`` on a missing one
        (:class:`SecretMissingError`); unset, the verb follows the
        current state. The caller needs the verb's grant on
        ``target:name`` or ``target:*`` — :class:`GrantDeniedError`
        otherwise. Returns the applied verb."""
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            entry = self.storage.credentials.get(
                self._key(group, env, role)
            )
            exists = entry is not None and name in entry.secrets
            if mode == "create" and exists:
                raise SecretExistsError(
                    f"{group}/{env}/{role}:{name} already exists"
                )
            if mode == "update" and not exists:
                raise SecretMissingError(
                    f"{group}/{env}/{role}:{name} is not set"
                )
            verb = mode or ("update" if exists else "create")
            if not self.can_write(caller, group, env, role, name, verb):
                raise GrantDeniedError(
                    f"no {verb} grant on {group}/{env}/{role}:{name}"
                )
            return self._set_locked(
                group, env, role, name, value, str(caller)
            )

    def delete_secret(
        self, caller: str | None, group: str, env: str, role: str,
        name: str,
    ) -> None:
        """ACL-checked secret delete (the daemon path) — the caller
        needs a ``delete`` grant on ``target:name`` or ``target:*``."""
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            key = self._key(group, env, role)
            entry = self.storage.credentials.get(key)
            if entry is None or name not in entry.secrets:
                raise SecretMissingError(f"{key}:{name} is not set")
            if not self.can_write(caller, group, env, role, name, "delete"):
                raise GrantDeniedError(f"no delete grant on {key}:{name}")
            del entry.secrets[name]
            self.storage.write()
            self._audit(str(caller), "deleted", key, name)

    def add_grant(
        self, caller: str, target: str, actions=("read",)
    ) -> bool:
        """Append ``Grant(actions, target)`` to ``grants[caller]``;
        False when an identical entry is already listed. ``actions``
        defaults to read-only — write verbs go through ``--action`` on
        the CLI or the mapping form in registry.yaml."""
        unknown = set(actions) - set(GRANT_ACTIONS)
        if unknown:
            raise ValueError(
                f"unknown grant action(s) {sorted(unknown)} "
                f"— expected a subset of {list(GRANT_ACTIONS)}"
            )
        entry = Grant(frozenset(actions), target)
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            listed = self.storage.grants.setdefault(caller, [])
            if entry in listed:
                return False
            listed.append(entry)
            self.storage.write()
            return True

    def add_mint_grant(self, caller: str, scope: str) -> bool:
        """Append ``scope`` (a ``g/e/r`` pattern, ``*`` per component)
        to ``minters[caller]``; False when already listed."""
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            listed = self.storage.minters.setdefault(caller, [])
            if scope in listed:
                return False
            listed.append(scope)
            self.storage.write()
            return True

    # --------------------------------------------------------------
    # Human clients — verify-only; the vault never discloses hashes
    # --------------------------------------------------------------

    def set_client(
        self, user: str, credential_hash: str, scopes: list[str] | None
    ) -> None:
        """Store a human client's H2 hash plus its service scopes."""
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            self.storage.clients[user] = ClientEntry(
                hash=credential_hash,
                scopes=scopes or ["*"],
            )
            self.storage.write()

    def remove_client(self, user: str) -> bool:
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            if self.storage.clients.pop(user, None) is None:
                return False
            self.storage.write()
            return True

    def verify_client(
        self,
        user: str,
        credential: str,
        group: str,
        env: str,
        role: str,
    ) -> bool:
        """Whether ``credential`` (the client-side H1) authenticates
        ``user`` for the calling service ``group/env/role`` — the
        client's scope must cover that service.

        Client keys may be env-namespaced (``env/user``): an entry for
        the caller's env shadows a bare ``user`` entry (the global,
        env-agnostic form), so the same username can hold a different
        password per environment."""
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            entry = self.storage.clients.get(
                f"{env}/{user}"
            ) or self.storage.clients.get(user)
            if entry is None:
                return False
            if not any(
                scope == "*"
                or self._scope_matches(scope, group, env, role)
                for scope in entry.scopes
            ):
                return False
            return clients_mod.verify_credential(entry.hash, credential)

    def ensure_master(self) -> str:
        """The launcher's mint key — created on first call."""
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            if not self.storage.master_key:
                self.storage.master_key = _new_token()
                self.storage.write()
            return self.storage.master_key

    # --------------------------------------------------------------
    # Ephemeral envs — keeper-named throwaway stacks
    # --------------------------------------------------------------

    def env_ports(self, group: str, env: str) -> dict[str, int]:
        return {
            s.role: s.port
            for s in self.storage.services
            if s.group == group and s.env == env
        }

    def create_env(
        self,
        group: str,
        prefix: str,
        roles: tuple[str, ...] | list[str],
        grants: tuple | list,
        ttl: int,
        max_envs: int,
        now: int | None = None,
    ) -> tuple[EnvEntry, str]:
        """Create an ephemeral env: a keeper-generated name, one port
        per role in a fresh chunk, an env-scoped minter identity
        (``g/<env>/launcher`` → mint scope ``g/<env>/*`` only) and the
        template grants. Returns the entry and the minter's key.

        Expired envs are reaped first so the cap counts live ones."""
        now = int(time.time()) if now is None else now
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            self._reap_locked(now)
            live = sum(1 for e in self.storage.envs.values() if e.ephemeral)
            if live >= max_envs:
                raise EnvLimitError(
                    f"ephemeral env limit reached ({live}/{max_envs}) — "
                    "release one first"
                )
            env = self._new_env_name(group, prefix)
            services = self.storage.services
            added: list[ServiceRecord] = []
            try:
                for role in roles:
                    rec = ServiceRecord(
                        group=group, env=env, role=role,
                        port=self._allocate(group, env),
                    )
                    services.append(rec)
                    added.append(rec)
            except AllocationError:
                for rec in added:
                    services.remove(rec)
                raise
            minter = self._key(group, env, ENV_LAUNCHER_ROLE)
            key = _new_token()
            self.storage.credentials[minter] = CredentialEntry(identity_key=key)
            self.storage.minters[minter] = [f"{group}/{env}/*"]
            for caller_role, raw_target in grants:
                caller = self._key(group, env, caller_role)
                grant = (
                    raw_target
                    if isinstance(raw_target, Grant)
                    else parse_grant(raw_target)
                )
                resource = grant.resource
                if "/" not in resource.partition(":")[0]:
                    resource = self._key(group, env, resource)
                entry = Grant(grant.actions, resource)
                listed = self.storage.grants.setdefault(caller, [])
                if entry not in listed:
                    listed.append(entry)
            entry = EnvEntry(
                group=group, env=env, created_at=now,
                expires_at=now + ttl, minter=minter,
            )
            self.storage.envs[f"{group}/{env}"] = entry
            self.storage.write()
            return entry, key

    def get_env(self, group: str, env: str) -> EnvEntry | None:
        return self.storage.envs.get(f"{group}/{env}")

    def release_env(self, group: str, env: str) -> bool:
        """Drop an ephemeral env: its ports, identities/secrets, grants
        (as caller and as target), minter entries and bookkeeping.
        False when no such ephemeral env exists."""
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            return self._release_locked(group, env)

    def reap_expired(self, now: int | None = None) -> list[str]:
        """Release every ephemeral env past ``expires_at``; returns
        their ``group/env`` keys."""
        now = int(time.time()) if now is None else now
        with self._lock, self.storage.locked():
            self.storage.maybe_reload()
            return self._reap_locked(now)

    def _reap_locked(self, now: int) -> list[str]:
        expired = [
            (e.group, e.env)
            for e in self.storage.envs.values()
            if e.ephemeral and e.expires_at <= now
        ]
        for group, env in expired:
            self._release_locked(group, env)
            log.info("reaped expired ephemeral env %s/%s", group, env)
        return [f"{g}/{e}" for g, e in expired]

    def _release_locked(self, group: str, env: str) -> bool:
        st = self.storage
        if st.envs.pop(f"{group}/{env}", None) is None:
            return False
        prefix = f"{group}/{env}/"

        def inside(ref: str) -> bool:
            return ref.partition(":")[0].startswith(prefix)

        kept_services = [
            s for s in st.services if not (s.group == group and s.env == env)
        ]
        for mapping in (st.credentials, st.minters):
            for k in [k for k in mapping if k.startswith(prefix)]:
                del mapping[k]
        for caller in list(st.grants):
            if caller.startswith(prefix):
                del st.grants[caller]
                continue
            kept = [g for g in st.grants[caller] if not inside(g.resource)]
            if kept:
                st.grants[caller] = kept
            else:
                del st.grants[caller]
        st.write(kept_services)
        return True

    def _new_env_name(self, group: str, prefix: str) -> str:
        taken = {s.env for s in self.storage.services if s.group == group}
        for _ in range(64):
            env = f"{prefix}-{secrets.token_hex(3)}"
            if env not in taken and f"{group}/{env}" not in self.storage.envs:
                return env
        raise AllocationError("could not generate a free env name")

    def _allocate(self, group: str, env: str) -> int:
        used = {s.port for s in self.storage.services}
        group_ports = sorted(
            s.port
            for s in self.storage.services
            if s.group == group and s.env == env and self.start <= s.port <= self.end
        )
        if group_ports:
            # Existing (group, env): allocate inside its single chunk.
            index = self._chunk_index(group_ports[0])
            port = self._free_port_in_chunk(index, used)
            if port is None:
                raise AllocationError(
                    f"port chunk for {group}/{env} is full or unreachable"
                )
            return port
        # New (group, env): claim the first fully-free chunk.
        for index in range(self._chunk_count):
            if all(self._chunk_index(p) != index for p in used):
                port = self._free_port_in_chunk(index, used)
                if port is not None:
                    return port
                log.warning("skipping chunk %d: no bindable free port", index)
        raise AllocationError(
            f"no free port chunks in range {self.start}-{self.end}"
        )

    @property
    def _chunk_count(self) -> int:
        total = self.end - self.start + 1
        return (total + self.chunk_size - 1) // self.chunk_size

    def _chunk_index(self, port: int) -> int:
        return (port - self.start) // self.chunk_size

    def _chunk_ports(self, index: int) -> range:
        lo = self.start + index * self.chunk_size
        return range(lo, min(lo + self.chunk_size - 1, self.end) + 1)

    def _free_port_in_chunk(self, index: int, used: set[int]) -> int | None:
        for port in self._chunk_ports(index):
            if port in used:
                continue
            if port_is_free(port):
                return port
            log.warning("port %d is unassigned but not bindable; skipping", port)
        return None
