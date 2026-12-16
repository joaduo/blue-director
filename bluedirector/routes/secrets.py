"""``/secrets`` — the human-facing secret write path into Port Keeper.

The web client's credentials UI lists the writable secrets
(``agent.secrets`` in config), writes a value, or deletes it. The
director brokers every call with its own service identity — Port
Keeper never sees the human — so:

- the AuthGate must have stamped ``{"kind": "client"}`` (or ``"open"``
  in dev mode) into the request scope — service Bearer tokens are
  refused here;
- the *which* of the write is a config allowlist: ``agent.secrets``
  entries map a secret NAME to a target role, nothing else is
  writable through this surface;
- values transit this process only — never logged, never returned.

Audit: each applied write lands one JSONL record in
``<home>/secrets-audit.jsonl`` (user, verb, name, target — no value);
the keeper keeps its own record keyed by the director identity.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .. import keeper
from ..config import home_dir, load_config

log = logging.getLogger(__name__)

router = APIRouter()

_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_COMPONENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
AUDIT_FILE = "secrets-audit.jsonl"


class SecretValue(BaseModel):
    value: str = Field(min_length=1)
    mode: Optional[Literal["create", "update"]] = None


def _human(request: Request) -> str:
    """The verified human behind the request — ``/secrets`` is a
    human surface: service Bearer tokens get 403 (they write through
    the keeper directly, with their own grants)."""
    auth = request.scope.get("auth") or {}
    if auth.get("kind") not in ("client", "open"):
        raise HTTPException(403, "secrets writes require a human login")
    return auth.get("user") or "anonymous"


def _resolve_target(
    target: str, group: str, env: str, own_role: str
) -> "tuple[str, str, str] | None":
    """``target`` shorthand → ``(g, e, r)``: a bare role resolves in
    the director's own env, ``shared/<role>`` to the shared mirror,
    and a full ``g/e/r`` is taken as-is (the keeper's ACL still
    decides whether the director may actually write it)."""
    if "/" not in target:
        return (group, env, target) if _COMPONENT_RE.fullmatch(target) else None
    parts = target.split("/")
    if len(parts) == 2 and parts[0] == keeper.SHARED_ENV:
        return (group, keeper.SHARED_ENV, parts[1])
    if len(parts) == 3 and all(_COMPONENT_RE.fullmatch(p) for p in parts):
        return parts[0], parts[1], parts[2]
    return None


def _allowlist() -> "dict[str, tuple[str, str, str]]":
    """secret NAME → ``(g, e, r)`` a human may write, from
    ``agent.secrets: [{name, target?}]`` (target defaults to the
    director's own role). Malformed entries are dropped, never
    fatal."""
    ident = keeper.identity() or keeper.seeded_identity()
    if ident is None:
        return {}
    group, env, own_role = ident
    cfg = load_config()
    raw = ((cfg.get("agent") or {}).get("secrets")) or []
    out: dict[str, tuple[str, str, str]] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if not _NAME_RE.fullmatch(name):
            continue
        resolved = _resolve_target(
            str(item.get("target") or own_role), group, env, own_role
        )
        if resolved is None:
            log.warning("agent.secrets %s: bad target — skipped", name)
            continue
        out[name] = resolved
    return out


def _audit(user: str, verb: str, name: str, target: tuple) -> None:
    """One JSONL record per applied write — the keeper records the
    director as actor; this file records the human."""
    record = {
        "ts": int(time.time()),
        "user": user,
        "verb": verb,
        "name": name,
        "target": "/".join(target),
    }
    try:
        with (home_dir() / AUDIT_FILE).open("a") as fh:
            fh.write(json.dumps(record) + "\n")
    except OSError as exc:
        log.warning("secrets audit write failed: %s", exc)
    log.info("secret %s: %s:%s by user %s", verb, "/".join(target), name, user)


def _refresh_env(target: tuple, name: str, value: "str | None") -> None:
    """Refresh the director's own env when the written slot is one it
    would read itself — its own env role or its shared mirror —
    so file→env→keeper resolution sees the new value immediately."""
    g, e, r = target
    ident = keeper.identity() or keeper.seeded_identity()
    if ident is None or g != ident[0] or r != ident[2]:
        return
    if e not in (ident[1], keeper.SHARED_ENV):
        return
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


def _http_status(exc: keeper.SecretWriteError) -> int:
    """Pass keeper 4xx verdicts through; anything else is a broker
    failure (502/503 style)."""
    return exc.status if 400 <= exc.status < 500 else 502


@router.get("/secrets")
def list_secrets(request: Request) -> dict:
    """The writable secrets and whether each is currently set —
    names + status only, never values. ``set`` stays null when the
    keeper can't answer for that target."""
    _human(request)
    allow = _allowlist()
    out = []
    for name, target in sorted(allow.items()):
        entry = {"name": name, "target": "/".join(target), "set": None}
        try:
            entry["set"] = name in keeper.secret_names(*target)
        except keeper.SecretWriteError as exc:
            log.debug("secret status for %s unavailable: %s", name, exc)
        out.append(entry)
    return {"secrets": out}


@router.put("/secrets/{name}")
def put_secret(name: str, req: SecretValue, request: Request) -> dict:
    """Create or update one allowlisted secret — ``mode`` pins the
    verb (``create`` fails on an existing secret, ``update`` on a
    missing one); unset, the keeper derives it from current state."""
    user = _human(request)
    target = _allowlist().get(name)
    if target is None:
        raise HTTPException(404, f"secret {name!r} is not writable here")
    try:
        verb = keeper.write_secret(*target, name, req.value, mode=req.mode)
    except keeper.SecretWriteError as exc:
        raise HTTPException(_http_status(exc), exc.detail)
    _refresh_env(target, name, req.value)
    _audit(user, verb, name, target)
    return {"name": name, "target": "/".join(target), "verb": verb}


@router.delete("/secrets/{name}")
def delete_secret_route(name: str, request: Request) -> dict:
    """Delete one allowlisted secret — a separate grant verb on the
    keeper side; missing secrets map to 404."""
    user = _human(request)
    target = _allowlist().get(name)
    if target is None:
        raise HTTPException(404, f"secret {name!r} is not writable here")
    try:
        keeper.delete_secret(*target, name)
    except keeper.SecretWriteError as exc:
        raise HTTPException(_http_status(exc), exc.detail)
    _refresh_env(target, name, None)
    _audit(user, "deleted", name, target)
    return {"name": name, "target": "/".join(target), "verb": "deleted"}
