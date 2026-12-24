"""Shared `devin acp` subprocess: ACP (Agent Client Protocol) JSON-RPC
over NDJSON stdio.

One connection multiplexes sessions by `sessionId`. Devin session state
lives in the CLI's own session DB, not the proc — on a crash the
connection respawns and `session/load` re-attaches each session.
"""
import asyncio
import contextlib
import json
import logging
import os
import pwd
import shutil
import time
from collections import deque
from typing import Any, Awaitable, Callable

log = logging.getLogger("devin_acp.acp")

# Max protocol version offered in `initialize`. v2 is still a draft —
# a v1-only agent answers 1 and nothing changes, but the day it
# supports v2 we pick up its improvements (e.g. `terminal_update` with
# real exec output) with no further change here.
ACP_PROTOCOL_VERSION = 2
# Floor retried only when the agent rejects the offer outright
# (-32022) instead of answering its best version ≤ it.
ACP_MIN_PROTOCOL_VERSION = 1

# Global ACP wrapper installed once by `bsec user add` — normalizes
# HOME/USER/umask for the target OS user, then `exec "$@"`. Spawned
# instead of the bare binary whenever `run_as` is set; reached through
# `sudo -n -u` only when the target differs from the caller.
DEFAULT_ACP_WRAPPER = "/usr/local/libexec/blue-agent/devin-acp"


def _current_user() -> str:
    """Real uid's account name — not $USER (sudo may preserve env)."""
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get("USER", "")


def _self_identity(run_as: str | None) -> bool:
    """``run_as`` selects this process' own identity — literally, or
    because the container's only write-capable identity is root:
    under BLUE_AGENT_DOCKER with euid 0 the VM share maps the
    workspace to uid 0 (Colima virtiofs), so the agent stack runs as
    root whatever name the config uses."""
    if not run_as or run_as == _current_user():
        return True
    return (
        os.environ.get("BLUE_AGENT_DOCKER") == "1"
        and os.geteuid() == 0
    )

SessionUpdateHandler = Callable[[dict], None]
# (method, params, request_id) -> result dict; raise AcpError for a
# JSON-RPC error response.
SessionRequestHandler = Callable[[str, dict, Any], Awaitable[dict]]


def devin_credentials_path() -> str:
    return os.path.expanduser(
        os.environ.get(
            "DEVIN_CREDENTIALS", "~/.local/share/devin/credentials.toml"
        )
    )


def devin_api_key() -> str | None:
    """API key for the ACP `authenticate` handshake.

    The ACP server deliberately ignores local `devin auth login`
    credentials and env vars — the host must call `authenticate`. Env
    wins, else the `windsurf_api_key` devin stores at login.
    """
    for var in ("DEVIN_ACP_API_KEY", "DEVIN_API_KEY"):
        if key := os.environ.get(var):
            return key
    try:
        text = open(devin_credentials_path()).read()
    except OSError:
        return None
    # Minimal TOML scan — avoids the tomllib version dependency.
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("windsurf_api_key"):
            _, _, value = line.partition("=")
            return value.strip().strip('"').strip("'") or None
    return None


class AcpError(RuntimeError):
    def __init__(self, code: int, message: str, agent: str = "devin acp"):
        super().__init__(f"{agent} error {code}: {message}")
        self.code = code
        self.message = message


def model_config_option(config_options: Any) -> dict | None:
    """The "model" select among an ACP `configOptions` list (from
    session/new, session/load, set_config_option results or a
    config_option_update), or None."""
    for opt in config_options or []:
        if not isinstance(opt, dict):
            continue
        if "model" in str(opt.get("id") or "").lower() and (
            opt.get("options") or opt.get("currentValue")
        ):
            return opt
    return None


def flatten_model_options(options: Any) -> list[dict]:
    """ACP select options may be flat ``{value, name}`` entries or
    groups ``{group, name, options: [...]}`` — flatten to entries."""
    out: list[dict] = []
    for o in options or []:
        if not isinstance(o, dict):
            continue
        if isinstance(o.get("options"), list):
            out.extend(flatten_model_options(o["options"]))
        elif o.get("value") is not None:
            out.append(o)
    return out


class AcpConnection:
    """One `<cli> acp` child process serving many sessions.

    `run_as` selects the OS user the server runs as:

    - ``None`` — direct `<cli> acp` as the caller (legacy/standalone).
    - same as caller — `<wrapper> <cli> acp` (HOME/umask normalized).
    - different user — `sudo -n -u <user> <wrapper> <cli> acp`; the
      sudoers rule must allow exactly that argv (plus `--version` for
      the preflight).

    ``child_env`` — optional ``() -> dict`` returning the env the
    spawned chain sees. The broker passes its allowlist filter so a
    same-user spawn can't inherit sidecar credentials; unset means the
    caller env is inherited (standalone use).

    ``AGENT_LABEL`` names the backend in errors/logs ("devin acp") —
    subclasses for other ACP servers (e.g. `opencode acp`) override
    it plus the ``_preflight``/``_authenticate`` hooks.
    """

    AGENT_LABEL = "devin acp"

    def __init__(
        self,
        bin_path: str,
        api_key: str | None,
        *,
        run_as: str | None = None,
        acp_wrapper: str = DEFAULT_ACP_WRAPPER,
        child_env: Callable[[], dict[str, str]] | None = None,
    ):
        self.bin_path = bin_path
        self.api_key = api_key
        self.run_as = run_as
        self.acp_wrapper = acp_wrapper
        self.child_env = child_env
        self.proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._pending: dict[Any, asyncio.Future] = {}
        self._update_cbs: dict[str, SessionUpdateHandler] = {}
        self._request_cbs: dict[str, SessionRequestHandler] = {}
        self._down_cbs: set[Callable[[], None]] = set()
        self._reader: asyncio.Task | None = None
        self._write_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        # Sessions this proc has attached (session/new or session/load) —
        # cleared on respawn so callers re-attach.
        self.loaded_sessions: set[str] = set()
        # Last JSON-RPC traffic in either direction (monotonic) — the
        # broker's idle reaper reads it; a turn in flight keeps it
        # fresh via streaming updates and permission round-trips.
        self.last_activity = time.monotonic()
        # Latest "model" config-option select seen on any session —
        # account-scoped model list for the UI dropdown.
        self.model_options: list[dict] = []
        # currentValue of that select on a fresh session — the
        # account's default model (None until a session/new reports).
        self.model_default: str | None = None
        # Protocol version the agent chose in `initialize` — nothing
        # branches on it yet (no v2-only flow), but future code can.
        self.protocol_version: int | None = None
        # Whether the agent echoed our `cognition.ai/revert` client
        # capability back in `agentCapabilities._meta` — gates the
        # `_cognition.ai/revert/*` extension methods (step listing,
        # session fork). None until `initialize` runs.
        self.revert_supported: bool | None = None
        # Last stderr lines — surfaced in "process exited" errors so
        # spawn failures (sudo denied, missing wrapper/binary) are
        # diagnosable from the client side.
        self._stderr_tail: deque[str] = deque(maxlen=30)

    def _err(self, code: int, message: str) -> AcpError:
        """AcpError tagged with this backend's label."""
        return AcpError(code, message, self.AGENT_LABEL)

    # -- spawn argv ---------------------------------------------------------------

    def _spawn_argv(self) -> list[str]:
        if not self.run_as:
            return [self.bin_path, "acp"]
        if _self_identity(self.run_as):
            return [self.acp_wrapper, self.bin_path, "acp"]
        return [
            "sudo", "-n", "-u", self.run_as,
            self.acp_wrapper, self.bin_path, "acp",
        ]

    def _check_argv(self) -> list[str]:
        """Same chain as `_spawn_argv` but `--version` instead of `acp` —
        exercises sudo + user switch + wrapper + devin binary without
        starting the ACP server."""
        argv = self._spawn_argv()
        argv[-1] = "--version"
        return argv

    def _spawn_env(self) -> dict[str, str] | None:
        """Env for the spawned chain — `child_env()` when configured,
        None (inherit) otherwise. Evaluated per spawn so respawns see
        the current filter."""
        return self.child_env() if self.child_env is not None else None

    def _runas_cwd(self) -> str | None:
        """Neutral cwd for `sudo -u <run_as>` spawns — the agent's
        home, then /tmp, then /. The inherited cwd can be a private
        dir the agent can't traverse, and anything calling getcwd in
        the child (git does it unconditionally) dies before doing any
        work. None for direct/self spawns — the caller can always
        read its own cwd."""
        if _self_identity(self.run_as):
            return None
        try:
            home = pwd.getpwnam(self.run_as).pw_dir
        except KeyError:
            home = None
        for cand in (home, "/tmp", "/"):
            if cand and os.path.isdir(cand) and os.access(cand, os.X_OK):
                return cand
        return None

    async def _spawn_check(self) -> None:
        """Fail fast with a clear error when the spawn chain is broken
        (missing sudoers entry, missing wrapper, bad binary path)."""
        if not self.run_as:
            return
        if not (os.path.isfile(self.acp_wrapper) and os.access(self.acp_wrapper, os.X_OK)):
            raise self._err(
                -32004,
                f"ACP wrapper not installed/executable: {self.acp_wrapper} "
                "(run `bsec user add` once)",
            )
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._check_argv(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                cwd=self._runas_cwd(),
                env=self._spawn_env(),
            )
            _, err = await asyncio.wait_for(proc.communicate(), timeout=15)
        except (asyncio.TimeoutError, OSError) as e:
            raise self._err(-32004, f"spawn check failed for {self.run_as!r}: {e}") from e
        if proc.returncode != 0:
            detail = err.decode(errors="replace").strip()[:300]
            raise self._err(
                -32004,
                f"cannot run {self.AGENT_LABEL} as {self.run_as!r} (rc={proc.returncode}): "
                f"{detail or 'no stderr'} — check sudoers/wrapper setup",
            )

    # -- lifecycle -----------------------------------------------------------

    def _preflight(self) -> None:
        """Pre-spawn checks — devin resolves its API key (the
        `authenticate` RPC after initialize carries it); subclasses
        override for their own credential model."""
        if self.api_key is None:
            self.api_key = devin_api_key()
        if not self.api_key:
            raise self._err(
                -32001,
                "no Devin API key — run `devin auth login` or set "
                "DEVIN_ACP_API_KEY / DEVIN_API_KEY",
            )
        if shutil.which(self.bin_path) is None:
            raise self._err(
                -32002, f"devin binary not found: {self.bin_path}"
            )

    async def _authenticate(self) -> None:
        """Post-initialize handshake — devin's ACP server requires an
        explicit `authenticate`; backends that authenticate out of
        band (e.g. `opencode auth login`) override with a no-op."""
        await self.request(
            "authenticate",
            {
                "methodId": "devin-browser",
                "_meta": {"api_key": self.api_key},
            },
        )

    async def ensure_started(self) -> None:
        async with self._start_lock:
            if self.proc and self.proc.returncode is None:
                return
            self._preflight()
            await self._spawn_check()
            run_cwd = self._runas_cwd()
            if run_cwd:
                log.info(
                    "%s: running as %s from %s (caller's cwd "
                    "may be unreadable by that user)",
                    self.AGENT_LABEL, self.run_as, run_cwd,
                )
            self.proc = await asyncio.create_subprocess_exec(
                *self._spawn_argv(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024,
                cwd=run_cwd,
                env=self._spawn_env(),
            )
            self.loaded_sessions.clear()
            self._reader = asyncio.create_task(self._read_loop(self.proc))
            asyncio.create_task(self._drain_stderr(self.proc))
            try:
                await self._initialize()
                await self._authenticate()
            except Exception:
                await self._kill()
                raise

    async def _initialize(self) -> None:
        """Version negotiation: offer our max, record the agent's pick
        on `self.protocol_version`. A v1-only agent answers 1; one that
        rejects the offer outright (-32022) gets a retry at the floor
        and the connection carries on as v1."""
        caps = {
            # No fs/terminal/auth.terminal caps — the agent uses its
            # own tools and brokers every gated action via
            # session/request_permission.
            "clientCapabilities": {
                # Advertise the revert/fork extension — the agent
                # echoes the flag in `agentCapabilities._meta` when
                # `_cognition.ai/revert/*` is callable.
                "_meta": {"cognition.ai/revert": True},
            },
        }
        try:
            result = await self.request(
                "initialize",
                {"protocolVersion": ACP_PROTOCOL_VERSION, **caps},
            )
        except AcpError as e:
            if e.code != -32022:
                raise
            result = await self.request(
                "initialize",
                {"protocolVersion": ACP_MIN_PROTOCOL_VERSION, **caps},
            )
        self.protocol_version = (
            result.get("protocolVersion") or ACP_MIN_PROTOCOL_VERSION
        )
        agent_caps = result.get("agentCapabilities") or {}
        self.revert_supported = bool(
            (agent_caps.get("_meta") or {}).get("cognition.ai/revert")
        )
        log.info(
            "%s: negotiated protocol v%s (revert=%s)",
            self.AGENT_LABEL,
            self.protocol_version,
            self.revert_supported,
        )

    async def shutdown(self) -> None:
        await self._kill()

    async def _kill(self) -> None:
        proc, self.proc = self.proc, None
        if self._reader:
            self._reader.cancel()
            self._reader = None
        if proc and proc.returncode is None:
            proc.terminate()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), 5)
            if proc.returncode is None:
                proc.kill()
        self.loaded_sessions.clear()
        self.protocol_version = None
        self.revert_supported = None

    def on_down(self, cb: Callable[[], None]) -> None:
        self._down_cbs.add(cb)

    def off_down(self, cb: Callable[[], None]) -> None:
        self._down_cbs.discard(cb)

    # -- transport ------------------------------------------------------------

    async def _write(self, frame: dict) -> None:
        proc = self.proc
        if not proc or proc.returncode is not None or not proc.stdin:
            raise self._err(-32003, f"{self.AGENT_LABEL} process is not running")
        async with self._write_lock:
            try:
                proc.stdin.write((json.dumps(frame) + "\n").encode())
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionError) as e:
                raise self._err(-32003, f"{self.AGENT_LABEL} write failed: {e}")
            self.last_activity = time.monotonic()

    async def request(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self._write(
            {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        )
        try:
            msg = await fut
        finally:
            self._pending.pop(rid, None)
        if "error" in msg:
            err = msg["error"] or {}
            raise AcpError(err.get("code", -32000), err.get("message", "error"))
        return msg.get("result") or {}

    async def notify(self, method: str, params: dict | None = None) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params or {}})

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        """Forward the agent's stderr to the server log (lines may contain
        file paths but not secrets — the API key only ever travels over
        stdin JSON-RPC)."""
        assert proc.stderr
        async for raw in proc.stderr:
            line = raw.decode(errors="replace").rstrip()
            if line:
                self._stderr_tail.append(line[:400])
                log.info("%s: %s", self.AGENT_LABEL, line[:400])

    async def _read_loop(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout
        try:
            async for raw in proc.stdout:
                line = raw.decode(errors="replace").strip()
                if not line:
                    continue
                self.last_activity = time.monotonic()
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    log.warning(
                        "non-JSON line from %s: %s",
                        self.AGENT_LABEL, line[:200],
                    )
                    continue
                if "method" in msg and "id" in msg:
                    asyncio.create_task(self._handle_agent_request(msg))
                elif "method" in msg:
                    self._dispatch_notification(msg)
                elif "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        fut.set_result(msg)
        finally:
            rc = await proc.wait()
            tail = " | ".join(self._stderr_tail)
            err = f"{self.AGENT_LABEL} exited (rc {rc})"
            if tail:
                err += f" — stderr tail: {tail[-400:]}"
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(self._err(-32003, err))
            self._pending.clear()
            self.loaded_sessions.clear()
            if self.proc is proc:
                self.proc = None
            for cb in self._down_cbs:
                cb()

    def _dispatch_notification(self, msg: dict) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "session/update":
            update = params.get("update") or {}
            if update.get("sessionUpdate") == "config_option_update":
                self._capture_model_options(update)
            cb = self._update_cbs.get(params.get("sessionId") or "")
            if cb:
                cb(params)
        # Everything else (`_cognition.ai/*`, mcp notices) is ignored —
        # turn stats arrive inside the prompt result anyway.

    def _capture_model_options(self, update: dict) -> None:
        opt = model_config_option(update.get("configOptions"))
        if opt and opt.get("options"):
            self.model_options = opt["options"]

    async def _handle_agent_request(self, msg: dict) -> None:
        """Agent→client request (session/request_permission, fs/*, terminal/*)."""
        method = msg.get("method") or ""
        params = msg.get("params") or {}
        rid = msg.get("id")
        try:
            if method == "session/request_permission":
                cb = self._request_cbs.get(params.get("sessionId") or "")
                if not cb:
                    raise AcpError(-32601, "no session handler")
                result = await cb(method, params, rid)
            else:
                # fs/*, terminal/*, elicitation — undeclared caps should
                # never arrive; refuse cleanly if they do.
                raise AcpError(-32601, f"{method} not implemented")
            await self._write({"jsonrpc": "2.0", "id": rid, "result": result})
        except AcpError as e:
            await self._write(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {"code": e.code, "message": e.message},
                }
            )
        except Exception as e:  # keep the loop alive on handler bugs
            log.exception("agent request %s failed", method)
            await self._write(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {"code": -32603, "message": str(e)},
                }
            )

    # -- session registration --------------------------------------------------

    def register_session(
        self,
        cli_session_id: str,
        on_update: SessionUpdateHandler,
        on_request: SessionRequestHandler,
    ) -> None:
        self._update_cbs[cli_session_id] = on_update
        self._request_cbs[cli_session_id] = on_request

    def unregister_session(self, cli_session_id: str) -> None:
        self._update_cbs.pop(cli_session_id, None)
        self._request_cbs.pop(cli_session_id, None)

    # -- model list -------------------------------------------------------------

    async def ensure_model_options(self, cwd: str) -> list[dict]:
        """Model select options from a throwaway session/new — the only
        auth-compatible way to list account models (`devin models list`
        needs `devin auth login`, which API-key users don't have)."""
        if self.model_options:
            return self.model_options
        await self.ensure_started()
        res = await self.request(
            "session/new", {"cwd": cwd, "mcpServers": []}
        )
        sid = res.get("sessionId")
        opt = model_config_option(res.get("configOptions"))
        if opt:
            if opt.get("options"):
                self.model_options = opt["options"]
            if opt.get("currentValue"):
                self.model_default = str(opt["currentValue"])
        if sid:
            with contextlib.suppress(Exception):
                await self.request("session/delete", {"sessionId": sid})
        return self.model_options
