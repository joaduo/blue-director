"""Shared `opencode acp` subprocess — `devin_acp.AcpConnection`
specialized for OpenCode's native ACP server.

`opencode acp` is a native ACP server: JSON-RPC 2.0 over NDJSON stdio,
one process multiplexing sessions by ``sessionId`` — the same wire
shape `devin acp` speaks, so the transport, the ``run_as`` spawn chain
(sudo + libexec wrapper) and the pooled-conn model are inherited
unchanged. The differences:

- **No `authenticate` RPC.** OpenCode advertises an ``opencode-login``
  auth method but sessions work without calling it — authentication is
  out of band: `opencode auth login` / the TUI's ``/connect`` store the
  calling OS user's provider credentials in its own data dir
  (``~/.local/share/opencode/auth.json`` pre-2.6; the ``credential``
  table of ``opencode.db`` on 2.6.x — none travel the wire).
- **Auth is a diagnostic, not a spawn gate.** OpenCode ships
  provider-free models that answer prompts unauthenticated, so a
  missing auth store only logs a warning here — a provider-bound model
  surfaces its own error at prompt time. `opencode_auth_state` is what
  the broker's readiness report and `bsec user doctor` consume.
"""
import logging
import os
import shutil
import sqlite3
from pathlib import Path

from devin_acp.acp import AcpConnection

log = logging.getLogger("opencode_acp.acp")

# Env override — OpenCode's own key env (its hosted "zen" provider);
# reaches the spawned proc because it sits inside the OPENCODE_* env
# allowlist prefix. Third-party provider keys (OPENROUTER_API_KEY,
# OPENAI_API_KEY, ...) stay off the allowlist by design — `opencode
# auth login` is the credential path for those.
OPENCODE_AUTH_ENV = "OPENCODE_API_KEY"

# Auth store location relative to the spawning OS user's home — the
# file `opencode auth login` writes. OPENCODE_AUTH_DIR env overrides
# the directory for tests/custom installs.
OPENCODE_AUTH_REL = ".local/share/opencode"
OPENCODE_AUTH_DIR_ENV = "OPENCODE_AUTH_DIR"


def opencode_auth_path(home: str | None = None) -> Path:
    """The auth store `opencode auth login` writes for the OS user
    whose home is ``home`` (defaults to this process' home)."""
    base = os.environ.get(OPENCODE_AUTH_DIR_ENV)
    if base:
        return Path(base).expanduser() / "auth.json"
    return Path(home or os.path.expanduser("~")) / OPENCODE_AUTH_REL / "auth.json"


def _db_credential_state(db_path: Path) -> "tuple[str, str | None] | None":
    """Active provider credentials in ``opencode.db`` — the store
    ``/connect`` / `auth login` write on opencode 2.6.x. ``None`` when
    no db exists at all."""
    if not db_path.is_file():
        return None
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = db.execute(
                "select integration_id from credential where active=1"
            ).fetchall()
        finally:
            db.close()
    except (OSError, sqlite3.Error) as e:
        return "unknown", f"cannot inspect {db_path}: {e}"
    if rows:
        providers = sorted({str(r[0]) for r in rows if r[0]})
        return "ok", f"{db_path} credentials: {', '.join(providers)}"
    return "missing", f"no active credentials in {db_path}"


def opencode_auth_state(home: str | None = None) -> "tuple[str, str | None]":
    """Resolved auth source for an `opencode acp` spawn.

    ``home`` is the home of the OS user the proc runs as (the agent
    user under run_as; None → this process' home).

    Returns ``("ok", source)`` when a credential source resolves —
    the OPENCODE_API_KEY env override, a non-empty auth.json store, or
    active credentials in opencode.db — ``("missing", detail)`` when
    the store locations are positively inspectable and empty/absent, or
    ``("unknown", detail)`` when they can't be inspected at all (e.g.
    the agent user's home denies traversal — the spawned proc can still
    read them)."""
    if os.environ.get(OPENCODE_AUTH_ENV):
        return "ok", f"env:{OPENCODE_AUTH_ENV}"
    if home is None:
        home = os.path.expanduser("~")
    store = opencode_auth_path(home)
    try:
        if store.is_file() and store.stat().st_size > 0:
            return "ok", str(store)
    except OSError as e:
        return "unknown", f"cannot inspect {store}: {e}"
    db_state = _db_credential_state(store.parent / "opencode.db")
    if db_state is not None:
        return db_state
    if store.is_file():
        return "missing", f"empty auth store: {store}"
    return "missing", (
        f"no {store} — run `opencode auth login` as that user"
    )


class OpencodeConnection(AcpConnection):
    """One `opencode acp` child process multiplexing sessions — see the
    module docstring for what differs from `devin acp`.

    ``agent_home`` is the home the spawned proc authenticates in (the
    agent user's under ``run_as``); it only feeds the auth-state
    diagnostic, never the wire.
    """

    AGENT_LABEL = "opencode acp"

    def __init__(
        self,
        bin_path: str,
        *,
        agent_home: str | None = None,
        **kwargs,
    ):
        super().__init__(bin_path, None, **kwargs)
        self.agent_home = agent_home

    def _preflight(self) -> None:
        if shutil.which(self.bin_path) is None:
            raise self._err(
                -32002, f"opencode binary not found: {self.bin_path}"
            )
        state, detail = opencode_auth_state(self.agent_home)
        if state != "ok":
            log.warning(
                "opencode auth %s (%s) — provider-free models still "
                "work; `opencode auth login` as the session's user "
                "enables configured providers",
                state, detail,
            )

    async def _authenticate(self) -> None:
        # Out-of-band auth — `initialize` already succeeded; OpenCode's
        # authMethods advertisement is informational for interactive
        # clients, not a handshake the server requires.
        return None
