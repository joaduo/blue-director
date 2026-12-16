import dataclasses
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

# Identity names: letters, digits, '.', '_' and '-'; '/' is reserved as
# the CLI key separator (group/env/role). Mirrors _NAME_RE in client.py.
Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")]


class ServiceRecord(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    group: Name
    env: Name
    role: Name
    port: int = Field(ge=1, le=65535)
    token: str | None = None


class RegisterRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    group: Name
    env: Name
    role: Name
    want_token: bool = False


class ResolveRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    group: Name
    env: Name
    role: Name


class ServicePublic(BaseModel):
    """Registry view without the token."""

    group: Name
    env: Name
    role: Name
    port: int


class ServiceResolved(ServicePublic):
    """Full view including the token (null when none was issued)."""

    token: str | None = None


# ----------------------------------------------------------------------
# Credential vault (registry.yaml `credentials:` / `grants:` / `master:`)
# ----------------------------------------------------------------------

# A grant target: a bare "g/e/r" names that role's access token;
# "g/e/r:NAME" names one of its secrets.
SECRET_NAME_RE = r"^[A-Za-z_][A-Za-z0-9_]*$"

SecretName = Annotated[str, Field(pattern=SECRET_NAME_RE)]

# Grant verbs, in canonical file order. "read" is the legacy read
# grant; "create"/"update"/"delete" gate the secret write path.
GRANT_ACTIONS = ("read", "create", "update", "delete")


@dataclasses.dataclass(frozen=True)
class Grant:
    """One entry of ``grants[caller]`` — the actions the caller may
    perform on ``resource`` (``g/e/r`` = the role's access token,
    ``g/e/r:NAME`` one named secret, ``g/e/r:*`` every named secret).
    Each ``g/e/r`` component may be ``*`` (any value).

    The YAML form is either a bare string — ``g/e/r[:NAME|*]``,
    normalized to ``{"read"}`` — or a mapping
    ``{action: [...], resource: "g/e/r[:NAME|*]"}`` listing any subset
    of :data:`GRANT_ACTIONS`. Read grants and write grants are
    separate scopes: "read" never implies a write verb.
    """

    actions: frozenset
    resource: str

    def allows(self, *verbs: str) -> bool:
        return any(v in self.actions for v in verbs)

    def dump(self) -> "str | dict":
        """YAML-serializable form — the bare string for read-only
        grants (backwards compatible, keeps the file tidy)."""
        if self.actions == frozenset({"read"}):
            return self.resource
        ordered = [a for a in GRANT_ACTIONS if a in self.actions]
        return {"action": ordered, "resource": self.resource}


def parse_grant(raw: object) -> Grant:
    """Normalize one ``grants`` entry — bare string or
    ``{action: [...], resource: ...}`` mapping — into a Grant.
    Raises ValueError on malformed entries (unknown actions, a
    missing resource)."""
    if isinstance(raw, str):
        if not raw:
            raise ValueError("empty grant resource")
        return Grant(frozenset({"read"}), raw)
    if not isinstance(raw, dict):
        raise ValueError(f"grant must be a string or a mapping, got {raw!r}")
    resource = raw.get("resource")
    if not isinstance(resource, str) or not resource:
        raise ValueError(f"grant mapping needs a 'resource' string: {raw!r}")
    actions = raw.get("action")
    if isinstance(actions, str):
        actions = [actions]
    if not isinstance(actions, list) or not all(
        isinstance(a, str) for a in actions
    ):
        raise ValueError(
            f"grant 'action' must be a list of verbs: {raw!r}"
        )
    unknown = set(actions) - set(GRANT_ACTIONS)
    if unknown:
        raise ValueError(
            f"unknown grant action(s) {sorted(unknown)} in {raw!r} "
            f"— expected a subset of {list(GRANT_ACTIONS)}"
        )
    if not actions:
        raise ValueError(f"grant 'action' must not be empty: {raw!r}")
    return Grant(frozenset(actions), resource)


class CredentialEntry(BaseModel):
    """Per-role credential record — the service's identity key (its
    login against Port Keeper, never shared) plus arbitrary named
    secrets (external API keys, env values). The access token lives on
    the service record."""

    model_config = ConfigDict(str_strip_whitespace=True)

    identity_key: str | None = None
    secrets: dict[str, str] = Field(default_factory=dict)


class IdentityRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    group: Name
    env: Name
    role: Name


class IdentityResponse(BaseModel):
    group: Name
    env: Name
    role: Name
    identity_key: str


class CredentialRequest(BaseModel):
    """Ask for a credential: no ``name`` → the role's access token;
    ``name`` → ``secrets[name]`` of that role."""

    model_config = ConfigDict(str_strip_whitespace=True)

    group: Name
    env: Name
    role: Name
    name: SecretName | None = None


class CredentialResponse(BaseModel):
    group: Name
    env: Name
    role: Name
    name: str  # "token" for the access token
    value: str


# ----------------------------------------------------------------------
# Human clients (registry.yaml `clients:`) — the two-hash scheme in
# port_keeper.clients: users send H1 as their credential, the vault
# stores scrypt(H1) and verifies without ever disclosing it.
# ----------------------------------------------------------------------


class ClientEntry(BaseModel):
    """One human client: H2 hash plus the service scopes (``g/e/r``
    patterns, ``*`` per component) this user may authenticate to."""

    model_config = ConfigDict(str_strip_whitespace=True)

    hash: str
    scopes: list[str] = Field(default_factory=lambda: ["*"])


class ClientVerifyRequest(BaseModel):
    """Service-side check: ``group/env/role`` is the CALLING service
    (scope check); ``credential`` is the H1 the client presented."""

    model_config = ConfigDict(str_strip_whitespace=True)

    group: Name
    env: Name
    role: Name
    user: str
    credential: str


class ClientVerifyResponse(BaseModel):
    ok: bool


# ----------------------------------------------------------------------
# Secret writes (PUT/DELETE /credentials/{g}/{e}/{r}/{name}) — gated by
# the write verbs on `grants:` entries; the value never comes back out.
# ----------------------------------------------------------------------


class SecretWriteRequest(BaseModel):
    """Write one named secret. ``mode`` pins the verb: ``create``
    fails when the secret exists, ``update`` fails when it is absent;
    unset picks the verb from the current state (the grant decides
    which of the two the caller may do)."""

    model_config = ConfigDict(str_strip_whitespace=True)

    value: str = Field(min_length=1)
    mode: Literal["create", "update"] | None = None


class SecretWriteResponse(BaseModel):
    group: str
    env: str
    role: str
    name: str
    verb: str  # "created" | "updated" | "deleted"


class SecretNamesResponse(BaseModel):
    """Which secret names a role holds — metadata only, never values."""

    group: str
    env: str
    role: str
    secrets: list[str]


# ----------------------------------------------------------------------
# Ephemeral envs (registry.yaml `envs:`) — keeper-minted throwaway
# stacks: a generated env name, its role port block, a minter scoped to
# exactly that env and the template's grants. Reaped past `expires_at`.
# ----------------------------------------------------------------------


class EnvEntry(BaseModel):
    """Bookkeeping for one ephemeral env — what `env release` and the
    sweeper need to tear it down. Keyed ``group/env`` in the registry."""

    model_config = ConfigDict(str_strip_whitespace=True)

    group: Name
    env: Name
    ephemeral: bool = True
    created_at: int  # epoch seconds
    expires_at: int  # epoch seconds
    minter: str  # g/e/r of the env's launcher identity


class EnvCreateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    group: Name
    # Lifetime in seconds; None → the template's default, always
    # clamped to the configured maximum.
    ttl_seconds: int | None = Field(default=None, ge=60)


class EnvPublic(BaseModel):
    """Env view without the minter key."""

    group: Name
    env: Name
    ephemeral: bool
    created_at: int
    expires_at: int
    minter: str
    ports: dict[str, int]


class EnvCreated(EnvPublic):
    """`env create` answer — the only time the minter key leaves the
    vault. The launcher keeps it for the launch and `env release`."""

    minter_key: str
