from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .access import origin_allowed
from .models import (
    ClientVerifyRequest,
    ClientVerifyResponse,
    CredentialRequest,
    CredentialResponse,
    EnvCreated,
    EnvCreateRequest,
    EnvEntry,
    EnvPublic,
    IdentityRequest,
    IdentityResponse,
    RegisterRequest,
    ResolveRequest,
    SecretName,
    SecretNamesResponse,
    SecretWriteRequest,
    SecretWriteResponse,
    ServicePublic,
    ServiceResolved,
)
from .registry import (
    MASTER,
    AllocationError,
    EnvLimitError,
    GrantDeniedError,
    Registry,
    SecretExistsError,
    SecretMissingError,
)
from .settings import Settings, load_launch_profile, load_settings
from .storage import RegistryCorruptError, Storage

log = logging.getLogger(__name__)


def _bearer(request: Request) -> str | None:
    auth = request.headers.get("authorization") or ""
    scheme, _, value = auth.partition(" ")
    if scheme.lower() == "bearer" and value:
        return value
    # Browser/WebSocket callers that cannot set headers may carry
    # the key as a query param.
    return request.query_params.get("key") or None


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    storage = Storage(settings.registry_path)
    storage.load()  # aborts startup on corrupt registry
    registry = Registry(storage, settings.port_range, settings.chunk_size)
    eph = settings.ephemeral

    async def sweeper() -> None:
        """Reap ephemeral envs past their TTL — a launcher that died
        without `env release` must not pin its port block forever."""
        while True:
            await asyncio.sleep(eph.sweep_interval)
            try:
                storage.maybe_reload()
                await asyncio.to_thread(registry.reap_expired)
            except Exception:  # keep sweeping; next tick retries
                log.exception("ephemeral env sweep failed")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task = asyncio.create_task(sweeper())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(title="Port Keeper", version="0.3.0", lifespan=lifespan)

    @app.middleware("http")
    async def origin_gate(request: Request, call_next):
        # Browser protection: a page on another site must not drive
        # the daemon. Non-browser callers send no Origin and pass.
        if not origin_allowed(request.headers.get("origin")):
            return JSONResponse(
                {"detail": "origin not allowed"}, status_code=403
            )
        return await call_next(request)

    def fresh_registry() -> Registry:
        try:
            storage.maybe_reload()
        except RegistryCorruptError as exc:
            raise HTTPException(500, f"registry file is corrupt: {exc}") from exc
        return registry

    Reg = Depends(fresh_registry)

    def caller(request: Request, reg: Registry) -> str | None:
        return reg.caller_of(_bearer(request))

    def authorized_for(
        request: Request, reg: Registry,
        group: str, env: str, role: str, name: str | None = None,
    ) -> bool:
        return reg.authorized(caller(request, reg), group, env, role, name)

    @app.post("/register", response_model=ServiceResolved)
    def register(
        req: RegisterRequest, request: Request, reg: Registry = Reg
    ) -> ServiceResolved:
        try:
            rec = reg.register(req.group, req.env, req.role, req.want_token)
        except AllocationError as exc:
            raise HTTPException(507, str(exc)) from exc
        # The access token only leaves the vault for an authenticated
        # caller with a grant (or self / master).
        if rec.token and not authorized_for(
            request, reg, req.group, req.env, req.role
        ):
            return ServiceResolved(
                group=rec.group, env=rec.env, role=rec.role,
                port=rec.port, token=None,
            )
        return rec

    @app.get("/services", response_model=list[ServicePublic])
    def list_services(reg: Registry = Reg) -> list[ServicePublic]:
        return reg.list()

    @app.get("/services/{group}/{env}/{role}", response_model=ServicePublic)
    def get_service(group: str, env: str, role: str, reg: Registry = Reg):
        rec = reg.get(group, env, role)
        if rec is None:
            raise HTTPException(404, "service not found")
        return rec

    @app.post("/resolve", response_model=ServiceResolved)
    def resolve(
        req: ResolveRequest, request: Request, reg: Registry = Reg
    ) -> ServiceResolved:
        rec = reg.get(req.group, req.env, req.role)
        if rec is None:
            raise HTTPException(404, "service not found")
        if rec.token and not authorized_for(
            request, reg, req.group, req.env, req.role
        ):
            return ServiceResolved(
                group=rec.group, env=rec.env, role=rec.role,
                port=rec.port, token=None,
            )
        return rec

    # --------------------------------------------------------------
    # Credential vault — identity mint + ACL-filtered dispatch
    # --------------------------------------------------------------

    @app.post("/identity", response_model=IdentityResponse)
    def identity(
        req: IdentityRequest, request: Request, reg: Registry = Reg
    ) -> IdentityResponse:
        """Mint (or return) a role's identity key — the master, or a
        minter whose ``minters`` scope covers ``g/e/r``. It is the
        launcher's provisioning path at stack boot."""
        if not reg.can_mint(
            caller(request, reg), req.group, req.env, req.role
        ):
            raise HTTPException(
                403,
                "identity mint requires the master key or a minter "
                f"scoped to {req.group}/{req.env}/{req.role}",
            )
        return IdentityResponse(
            group=req.group,
            env=req.env,
            role=req.role,
            identity_key=reg.mint_identity(req.group, req.env, req.role),
        )

    @app.post("/credentials", response_model=CredentialResponse)
    def credentials(
        req: CredentialRequest, request: Request, reg: Registry = Reg
    ) -> CredentialResponse:
        """Read a credential: the role's access token (``name``
        omitted) or one of its named secrets — the requester presents
        its own identity key and the grants list filters."""
        if caller(request, reg) is None:
            raise HTTPException(401, "a Bearer identity key is required")
        if not authorized_for(
            request, reg, req.group, req.env, req.role, req.name
        ):
            raise HTTPException(403, "credential not granted to this caller")
        value = reg.credential(req.group, req.env, req.role, req.name)
        if value is None:
            raise HTTPException(404, "credential not found")
        return CredentialResponse(
            group=req.group,
            env=req.env,
            role=req.role,
            name=req.name or "token",
            value=value,
        )

    # --------------------------------------------------------------
    # Secret writes — write-grant verbs (create/update/delete) on
    # `grants:` entries; the value never leaves the vault in a
    # response, and every change lands in the audit file.
    # --------------------------------------------------------------

    @app.put(
        "/credentials/{group}/{env}/{role}/{name}",
        response_model=SecretWriteResponse,
    )
    def secret_write(
        group: str, env: str, role: str, name: SecretName,
        req: SecretWriteRequest, request: Request, reg: Registry = Reg,
    ) -> SecretWriteResponse:
        """Create or update one named secret. The caller presents its
        own identity key; the applied verb (``created``/``updated``)
        is derived from the current state unless ``req.mode`` pins it
        — and the matching verb must be granted on ``target:name`` or
        ``target:*``."""
        who = caller(request, reg)
        if who is None:
            raise HTTPException(401, "a Bearer identity key is required")
        try:
            verb = reg.write_secret(
                who, group, env, role, name, req.value, mode=req.mode
            )
        except SecretExistsError as exc:
            raise HTTPException(409, str(exc)) from exc
        except SecretMissingError as exc:
            raise HTTPException(404, str(exc)) from exc
        except GrantDeniedError as exc:
            raise HTTPException(403, str(exc)) from exc
        return SecretWriteResponse(
            group=group, env=env, role=role, name=name, verb=verb
        )

    @app.delete(
        "/credentials/{group}/{env}/{role}/{name}",
        response_model=SecretWriteResponse,
    )
    def secret_delete(
        group: str, env: str, role: str, name: SecretName,
        request: Request, reg: Registry = Reg,
    ) -> SecretWriteResponse:
        """Delete one named secret — needs a ``delete`` grant on
        ``target:name`` or ``target:*``."""
        who = caller(request, reg)
        if who is None:
            raise HTTPException(401, "a Bearer identity key is required")
        try:
            reg.delete_secret(who, group, env, role, name)
        except SecretMissingError as exc:
            raise HTTPException(404, str(exc)) from exc
        except GrantDeniedError as exc:
            raise HTTPException(403, str(exc)) from exc
        return SecretWriteResponse(
            group=group, env=env, role=role, name=name, verb="deleted"
        )

    @app.get(
        "/credentials/{group}/{env}/{role}/secrets",
        response_model=SecretNamesResponse,
    )
    def secret_names(
        group: str, env: str, role: str,
        request: Request, reg: Registry = Reg,
    ) -> SecretNamesResponse:
        """Which secret names a role holds — metadata for status UIs;
        values stay vault-side. Callers: master, the role itself, or
        anyone holding a grant on the role."""
        who = caller(request, reg)
        if who is None:
            raise HTTPException(401, "a Bearer identity key is required")
        if not reg.can_inspect(who, group, env, role):
            raise HTTPException(403, "role not granted to this caller")
        return SecretNamesResponse(
            group=group, env=env, role=role,
            secrets=reg.secret_names(group, env, role),
        )

    @app.post("/clients/verify", response_model=ClientVerifyResponse)
    def clients_verify(
        req: ClientVerifyRequest, request: Request, reg: Registry = Reg
    ) -> ClientVerifyResponse:
        """Verify a human client credential (the client-side H1) for
        the calling service — the requester presents its identity key;
        the hash never leaves the vault."""
        if caller(request, reg) is None:
            raise HTTPException(401, "a Bearer identity key is required")
        return ClientVerifyResponse(
            ok=reg.verify_client(
                req.user, req.credential, req.group, req.env, req.role
            )
        )

    # --------------------------------------------------------------
    # Ephemeral envs — self-serve throwaway stacks
    # --------------------------------------------------------------

    def env_public(reg: Registry, entry: EnvEntry) -> EnvPublic:
        return EnvPublic(
            **entry.model_dump(), ports=reg.env_ports(entry.group, entry.env)
        )

    @app.post("/envs", response_model=EnvCreated)
    def env_create(req: EnvCreateRequest, reg: Registry = Reg) -> EnvCreated:
        """Create an ephemeral env from the group's template.

        Unauthenticated (loopback-only daemon, browser origins gated):
        the keeper picks the name, the minter is scoped to that env
        alone, and the env cap + TTL sweeper bound the damage."""
        template = eph.templates.get(req.group)
        if template is None:
            raise HTTPException(
                404, f"no ephemeral env template for group {req.group!r}"
            )
        ttl = min(req.ttl_seconds or template.default_ttl, template.max_ttl)
        try:
            entry, key = reg.create_env(
                req.group, template.prefix, template.roles,
                template.grants, ttl, eph.max_envs,
            )
        except EnvLimitError as exc:
            raise HTTPException(429, str(exc)) from exc
        except AllocationError as exc:
            raise HTTPException(507, str(exc)) from exc
        return EnvCreated(
            **env_public(reg, entry).model_dump(), minter_key=key
        )

    @app.get("/envs", response_model=list[EnvPublic])
    def env_list(reg: Registry = Reg) -> list[EnvPublic]:
        return [env_public(reg, e) for e in reg.storage.envs.values()]

    @app.get("/envs/{group}/{env}", response_model=EnvPublic)
    def env_get(group: str, env: str, reg: Registry = Reg) -> EnvPublic:
        entry = reg.get_env(group, env)
        if entry is None:
            raise HTTPException(404, "env not found")
        return env_public(reg, entry)

    @app.delete("/envs/{group}/{env}")
    def env_release(
        group: str, env: str, request: Request, reg: Registry = Reg
    ) -> dict:
        """Release an ephemeral env — its own minter key (or the
        master) only."""
        who = caller(request, reg)
        if who is None:
            raise HTTPException(401, "a Bearer minter key is required")
        entry = reg.get_env(group, env)
        if entry is None:
            raise HTTPException(404, "env not found")
        if who not in (MASTER, entry.minter):
            raise HTTPException(403, "only the env's own minter may release it")
        reg.release_env(group, env)
        return {"group": group, "env": env, "released": True}

    @app.get("/launch/{group}/{env}")
    def launch(group: str, env: str) -> dict:
        profile = load_launch_profile(settings.config_path, group, env)
        if profile is None:
            raise HTTPException(404, "no launch profile")
        return profile

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
