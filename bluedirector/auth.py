"""Server-auth plumbing shared by the bluedirector servers.

Each server wraps its FastAPI app in `net_access.AuthGate` with two
client kinds:

- **services**: `Authorization: Bearer <token>` — the server's own
  PortKeeper access token (or an explicit `PKEEPER_ACCESS_TOKEN`).
- **human clients**: `user:H1` via Basic or `?user=&password=` —
  `keeper.verify_client` forwards the client-side hash (H1) to the
  daemon's `/clients/verify`; no secret lives in this process.

Open mode is explicit: `BLUEDIRECTOR_NO_AUTH=1` builds the gate with
`open=True` for development/tests. With no token and no keeper
identity, `gate_kwargs()` refuses to build the gate — and a gate built
without credentials denies every non-public request anyway: running
open by accident is not allowed. With a token but no usable keeper
identity key it boots Bearer-only and logs a loud warning — every
human login would 401.
"""

from __future__ import annotations

import logging

from . import keeper

log = logging.getLogger(__name__)

ACCESS_TOKEN_ENV_VAR = "PKEEPER_ACCESS_TOKEN"
NO_AUTH_ENV_VAR = "BLUEDIRECTOR_NO_AUTH"

# 0640 not 0600: the file lives in the agent user's home (setgid →
# inherits the shared group, e.g. blueagents) and secretary-tools runs
# AS that agent user — group-read is what lets it authenticate.
_AUTH_FILE_MODE = 0o640


def gate_kwargs(load_config=None, env=None) -> dict:
    """`AuthGate` kwargs: {"tokens", "verify", "open"}.

    `load_config` is the server's config loader (used only to warn on
    a deprecated `auth:` block); `env` is `os.environ` (injectable for
    tests).
    """
    import os

    env = os.environ if env is None else env
    if env.get(NO_AUTH_ENV_VAR) in ("1", "true", "yes"):
        log.warning(
            "%s set — authentication DISABLED (dev/test only)",
            NO_AUTH_ENV_VAR,
        )
        return {"tokens": (), "verify": None, "open": True}
    token = env.get(ACCESS_TOKEN_ENV_VAR) or keeper.own_token()
    # Env identity/key (imperative stack) or the seeded
    # identity/identity_key (docker credentials.json).
    keeper_identity = keeper.live_identity() is not None
    if load_config is not None:
        try:
            auth = (load_config() or {}).get("auth") or {}
        except Exception as exc:  # config may not exist in tests
            log.debug("auth config load failed: %s", exc)
            auth = {}
        if auth.get("user") or auth.get("password"):
            log.warning(
                "config `auth:` is no longer supported and is IGNORED "
                "— provision clients with `pkeeper client` instead"
            )
    # Client verify goes live to the keeper — it needs the service's
    # identity key to authenticate the call.
    verify = keeper.verify_client if keeper_identity else None
    if not token and verify is None:
        raise RuntimeError(
            "no credentials available: PortKeeper identity unset or "
            "unreachable — set "
            f"{NO_AUTH_ENV_VAR}=1 to run unauthenticated"
        )
    if verify is None:
        log.warning(
            "CLIENT AUTH UNAVAILABLE: no PortKeeper identity key "
            "(seeded identity_key or %s) — every human client login "
            "will be refused (401); only service Bearer tokens are "
            "accepted",
            keeper.IDENTITY_KEY_ENV,
        )
    return {
        "tokens": (token,) if token else (),
        "verify": verify,
        "open": False,
    }


def write_service_token(path, token: "str | None") -> None:
    """Drop the server's own Bearer token at `path` (0640 — the agent
    user shares the home's group) for local tools: `secretary-tools`
    authenticates as the service itself, not as a client user."""
    from pathlib import Path

    path = Path(path)
    if not token:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return
    fd = path.open("w")
    fd.write(f"{token}\n")
    fd.close()
    path.chmod(_AUTH_FILE_MODE)
