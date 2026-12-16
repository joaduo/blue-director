"""Misc routes — ``/config/reload``, ``/health``, ``/auth/check``,
``/version``."""

from fastapi import APIRouter, HTTPException

from ..app_state import state
from ..config import load_config
from ..version import checkout_version

router = APIRouter()


@router.post("/config/reload")
def reload_config():
    """Re-read config.yaml + agent_config.yaml and hot-apply — the
    manual trigger for what the file watcher does automatically."""
    try:
        return state.apply_runtime_config(load_config())
    except Exception as e:
        raise HTTPException(400, f"config reload failed: {e}")


@router.get("/health")
def health():
    return {"ok": True}


@router.get("/auth/check")
def auth_check():
    """Protected probe — reaching it proves the presented credentials
    passed the AuthGate (unlike `/health`, which is public)."""
    return {"ok": True}


@router.get("/version")
def version():
    """Which checkout the stack is running — {sha, branch, date,
    dirty?} frozen at first call so a checkout moving afterwards
    can't misreport this process's code. Same shape other services
    can expose; extensible (uptime, env, model can join later)."""
    v = state.version
    if v is None:
        v = checkout_version()
        state.version = v
    return v
