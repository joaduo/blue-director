"""One Devin CLI session on a shared `devin acp` connection.

Wraps `session/new` / `session/load` / `session/prompt` /
`session/cancel`, the `_cognition.ai/revert/*` extension (step
listing, session fork) and normalizes `session/update` notifications
into a small neutral event vocabulary. Subscribers receive
`{seq, kind, data}` frames; persisted events additionally go through
`store.add_event`.

Neutral event kinds:

    user_message       {"text": str}                     the prompt we sent
    message_delta      {"text": str}                     live assistant text chunk
    message            {"role": "assistant", "text": str} flushed text block
    thought            {"text": str}                     flushed reasoning block
    tool_call          {"tool_call_id", "name", "input", "title"}
    tool_result        {"tool_call_id", "content", "is_error", "status"}
                       content is the best display text the update
                       offered — see _tool_result_text for what Devin
                       actually sends. May repeat for the same
                       tool_call_id when a late ACP `terminal_update`
                       delivers real output after the result already
                       shipped (ACP doesn't order the two); consumers
                       correlate by id and take the last frame.
    tool_call_update   {"tool_call_id", "status", "title"} live, non-terminal only
    permission_request  {"request_id", "tool_name", "input", "description", "options"}
    permission_resolved {"request_id", "decision", "tool_name", "option_id", "option_name"}
    turn_result        {"stop_reason", "duration_ms", "text", "usage"}
    interrupted        {}
    error              {"message": str}
    status             {"status": "idle"|"running"|"error"}  live only
    <raw kind>         any other sessionUpdate kind (plan, usage_update,
                       available_commands_update, current_mode_update,
                       session_info_update, config_option_update, ...) is
                       forwarded live under its own kind name with the raw
                       ACP update payload as data — for monitoring
                       consumers; adapters can drop them. The two terminal
                       kinds are the exception: `terminal_update` /
                       `terminal_output_chunk` are consumed into terminal
                       state (they'd flood live consumers with base64
                       anyway — their content lands in `tool_result`).

`message_delta`, non-terminal `tool_call_update`, `status` and the raw
`<kind>` events are live-only (seq 0, never persisted). Everything else
is persisted via `store.add_event` — after passing through
`SessionConfig.event_adapter` when one is configured (adapter returns
`None` to drop the event entirely).

Permission checks arrive as `session/request_permission` agent→client
requests carrying an explicit options list (allow_once / allow_always /
reject_once ...). `respond_to_permission` answers with the picked
optionId; the CLI itself persists "always" grants.
"""
import asyncio
import base64
import contextlib
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from .acp import AcpConnection, AcpError, model_config_option

log = logging.getLogger("devin_acp.session")

# ACP session modes (`session/set_mode`); the CLI's interactive "normal"
# mode is not one of them — "accept-edits" is its closest sibling.
DEVIN_MODES = ("accept-edits", "smart", "ask", "plan", "bypass")

# (kind, data) -> (kind, data) | None — translate/drop emitted events.
EventAdapter = Callable[[str, dict], "tuple[str, dict] | None"]

_DECISION_TO_KIND = {
    "allow": "allow_once",
    "auto": "allow_once",
    "always": "allow_always",
    "deny": "reject_once",
}

# ACP extension methods of the revert/fork surface — negotiated by
# advertising `clientCapabilities._meta["cognition.ai/revert"]` at
# initialize; the agent echoes it when the methods are callable.
LIST_STEPS_METHOD = "_cognition.ai/revert/listSteps"
FORK_FROM_STEP_METHOD = "_cognition.ai/revert/forkFromStep"


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _normalize_step(raw: Any) -> dict:
    """One `_cognition.ai/revert/listSteps` entry, camelCase keys
    re-cased to snake_case (`forkTargetNodeId` → `fork_target_node_id`,
    and so on for any future fields)."""
    if not isinstance(raw, dict):
        return {}
    return {_snake(k): v for k, v in raw.items()}


def _fork_node_id(target: Any) -> int:
    """The `targetNodeId` for forkFromStep — a raw node id, or a
    `list_steps` step dict whose `fork_target_node_id` is used."""
    if isinstance(target, dict):
        target = target.get("fork_target_node_id", target.get("forkTargetNodeId"))
    if isinstance(target, bool) or not isinstance(target, int):
        raise ValueError(
            "fork target must be a node id or a step with "
            "fork_target_node_id"
        )
    return target


def _current_model(result: Any) -> str | None:
    """currentValue of the "model" config select in an ACP result /
    update carrying ``configOptions``."""
    if not isinstance(result, dict):
        return None
    opt = model_config_option(result.get("configOptions"))
    cur = (opt or {}).get("currentValue")
    return str(cur) if cur else None


class SessionStore(Protocol):
    """Persistence contract for session metadata + the event log.

    The session row is a plain dict; DevinSession reads `cwd`,
    `cli_session_id`, `permission_mode` and `model` from it. Any
    object with these four methods satisfies the protocol — including
    `MemoryStore` below.
    """

    def get_session(self, sid: str) -> dict | None: ...

    def set_cli_session_id(self, sid: str, cli_session_id: str | None) -> None: ...

    def set_title(self, sid: str, title: str) -> None: ...

    def add_event(self, sid: str, kind: str, data: dict) -> int: ...


class MemoryStore:
    """In-memory `SessionStore` — for consumers that don't need SQLite.

    `sessions` holds plain dicts keyed by sid (see `create_session`);
    `events` holds `{seq, kind, data}` frames per sid. Setters upsert —
    unlike a SQL UPDATE they create the row when missing.
    """

    def __init__(self) -> None:
        self.sessions: dict[str, dict] = {}
        self.events: dict[str, list[dict]] = {}
        self._seq = 0

    def create_session(self, sid: str, **fields: Any) -> dict:
        session = {"id": sid, **fields}
        self.sessions[sid] = session
        return session

    def get_session(self, sid: str) -> dict | None:
        return self.sessions.get(sid)

    def set_cli_session_id(self, sid: str, cli_session_id: str | None) -> None:
        self.sessions.setdefault(sid, {})["cli_session_id"] = cli_session_id

    def set_title(self, sid: str, title: str) -> None:
        session = self.sessions.setdefault(sid, {})
        if not session.get("title"):
            session["title"] = title

    def add_event(self, sid: str, kind: str, data: dict) -> int:
        self._seq += 1
        self.events.setdefault(sid, []).append(
            {"seq": self._seq, "kind": kind, "data": data}
        )
        return self._seq

    def events_for(self, sid: str, after_seq: int = 0) -> list[dict]:
        return [
            e for e in self.events.get(sid, []) if e["seq"] > after_seq
        ]


@dataclass(frozen=True)
class SessionConfig:
    """Tunables for `DevinSession`."""

    # Fallback cwd when the session row doesn't carry one.
    default_cwd: str = ""
    # Seconds before an unanswered permission request is auto-denied.
    permission_timeout: float = 120.0
    # Optional (kind, data) -> (kind, data) | None translator applied to
    # every emitted event (persisted and live). Return None to drop.
    event_adapter: EventAdapter | None = None


def _diff_text(block: dict) -> str:
    """Render an ACP ``diff`` tool-call content block as text — edit/
    write results carry old/new file text, not stdout."""
    lines = [f"diff {block.get('path') or ''}".rstrip()]
    old, new = block.get("oldText"), block.get("newText")
    if isinstance(old, str):
        lines += [f"- {l}" for l in old.splitlines()]
    if isinstance(new, str):
        lines += [f"+ {l}" for l in new.splitlines()]
    return "\n".join(lines)


def _text_from_content(content: Any) -> str:
    """Flatten ACP tool-call content blocks into display text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        if content.get("type") == "diff":
            return _diff_text(content)
        for key in ("content", "resource"):
            text = _text_from_content(content.get(key))
            if text:
                return text
        return ""
    if isinstance(content, list):
        return "\n".join(t for t in (_text_from_content(c) for c in content) if t)
    return ""


# -- agent-owned terminals (ACP v2 terminal_update / terminal_output_chunk) -----

# Display cap for captured terminal output — defense in depth: a pty
# can stream megabytes, so only the tail ships in `tool_result`.
TERMINAL_OUTPUT_MAX_CHARS = 3072
# Accumulation cap per terminal — a little slack over the display cap
# so the shown tail is complete after ANSI/control cleanup.
_TERMINAL_KEEP_BYTES = TERMINAL_OUTPUT_MAX_CHARS * 4

# CSI / OSC / single-char escape sequences — stripped for display;
# content lands in chat bubbles, not a pty emulator.
_ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"              # CSI
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"   # OSC (BEL or ST terminated)
    r"|\x1b[@-Z\\-_]"                        # Fe escapes, charset selects
)


def _b64(data: Any) -> bytes:
    """Decode one RFC 4648 base64 field; malformed input yields b""."""
    if not isinstance(data, str) or not data:
        return b""
    try:
        return base64.b64decode(data)
    except ValueError:
        return b""


def _terminal_ids(content: Any) -> list[str]:
    """terminalIds of ``{type: "terminal"}`` blocks inside an ACP
    content structure (possibly nested under content/resource)."""
    if isinstance(content, dict):
        if content.get("type") == "terminal" and content.get("terminalId"):
            return [str(content["terminalId"])]
        out: list[str] = []
        for key in ("content", "resource"):
            out += _terminal_ids(content.get(key))
        return out
    if isinstance(content, list):
        out = []
        for c in content:
            out += _terminal_ids(c)
        return out
    return []


def _terminal_text(term: dict | None) -> str:
    """Display text for accumulated terminal state — decoded, ANSI-
    stripped, tail-truncated with a notice."""
    if not term:
        return ""
    text = term.get("output", b"").decode("utf-8", errors="replace")
    text = _ANSI_RE.sub("", text).replace("\r\n", "\n")
    # \r without \n is a progress-bar carriage return — keep the last
    # rewrite of each line.
    if "\r" in text:
        text = "\n".join(
            seg.rsplit("\r", 1)[-1] for seg in text.split("\n")
        )
    if len(text) > TERMINAL_OUTPUT_MAX_CHARS:
        text = (
            f"[… output truncated — last "
            f"{TERMINAL_OUTPUT_MAX_CHARS} of {len(text)} chars]\n"
            + text[-TERMINAL_OUTPUT_MAX_CHARS:]
        )
    return text


def _terminal_result_text(term: dict | None) -> str:
    """Terminal-state display text for a tool_result — output, else
    the exit-status note (a command that exits silent is a result)."""
    text = _terminal_text(term)
    if not text and term and term.get("exit_code") is not None:
        return f"Exited with code {term['exit_code']}"
    return text


def _tool_result_text(update: dict, terminal: dict | None = None) -> str:
    """Best display text for a terminal ``tool_call_update``.

    Preference order: ACP ``rawOutput`` > captured ``terminal_update``
    output > ``_meta["cognition.ai/terminalPreview"]`` > content text
    > an honest exit-code note.

    Devin's completed updates carry a summary text block ("42 lines"
    for read, "Exited with code N" for exec), a ``diff`` block
    (edit/write — flattened by ``_text_from_content``), or an
    agent-owned ``terminal`` block keyed by ``terminalId``. The v1
    ``terminal/*`` methods that could pull that output are
    client-hosted (declaring the capability would run the agent's
    commands as the sidecar's OS user), but ACP v2's display-only
    ``terminal_update`` updates deliver it for free — ``terminal`` is
    the session's accumulated state for the referenced id.
    """
    raw = update.get("rawOutput")
    if isinstance(raw, str) and raw:
        return raw
    if isinstance(raw, (dict, list)):
        text = _text_from_content(raw)
        if text:
            return text
    term_text = _terminal_text(terminal)
    if term_text:
        return term_text
    text = _text_from_content(update.get("content"))
    meta = update.get("_meta") or {}
    preview = meta.get("cognition.ai/terminalPreview")
    if isinstance(preview, str) and preview and (
        not text or text.startswith("Exited with code")
    ):
        return preview
    if text:
        return text
    exit_code = None
    exit_meta = meta.get("terminal_exit")
    if isinstance(exit_meta, dict):
        exit_code = exit_meta.get("exit_code")
    if exit_code is None and terminal:
        exit_code = terminal.get("exit_code")
    if exit_code is not None:
        suffix = "" if terminal else " (terminal output not sent over ACP)"
        return f"Exited with code {exit_code}{suffix}"
    return ""


class DevinSession:
    """One CLI session on a shared ACP connection.

    ``VALID_MODES`` names the backend's `session/set_mode` vocabulary —
    subclasses for other ACP servers (e.g. `opencode acp`) override it
    with that backend's mode ids."""

    VALID_MODES = DEVIN_MODES

    def __init__(
        self,
        sid: str,
        store: SessionStore,
        conn: AcpConnection,
        config: SessionConfig | None = None,
    ):
        self.sid = sid
        self.store = store
        self.conn = conn
        self.config = config or SessionConfig()
        self.status = "idle"  # idle | running | error
        self.subscribers: set[asyncio.Queue] = set()
        self._cli_sid: str | None = None
        # request_id -> {"future": ..., "options": ..., "tool_name": ...}
        self._pending: dict[str, dict] = {}
        self._pending_timers: dict[str, asyncio.Task] = {}
        # toolCallId -> {name, input, title} — permission requests and
        # tool_call_updates reference calls by id.
        self._tools: dict[str, dict] = {}
        # terminalId -> accumulated agent-terminal state
        # {"command", "output": bytes, "exit_code"} — fed by
        # terminal_update/terminal_output_chunk.
        self._terminals: dict[str, dict] = {}
        # terminalId -> toolCallId — from `terminal` content blocks.
        self._terminal_calls: dict[str, str] = {}
        # toolCallId -> emitted tool_result data — a late
        # terminal_update for one of these triggers a supplemental
        # tool_result (ACP doesn't order terminal vs tool updates).
        self._results_done: dict[str, dict] = {}
        self._msg_buf: list[str] = []
        self._thought_buf: list[str] = []
        self._reply_texts: list[str] = []
        self._turn_ms: float | None = None
        self._prompt_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._cancelled = False
        self._interrupted_emitted = False
        conn.on_down(self._on_conn_down)

    # -- pub/sub -----------------------------------------------------------------
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)

    def _adapt(self, kind: str, data: dict) -> "tuple[str, dict] | None":
        adapter = self.config.event_adapter
        return adapter(kind, data) if adapter else (kind, data)

    def _emit(self, kind: str, data: dict) -> None:
        adapted = self._adapt(kind, data)
        if adapted is None:
            return
        kind, data = adapted
        seq = self.store.add_event(self.sid, kind, data)
        msg = {"seq": seq, "kind": kind, "data": data}
        for q in self.subscribers:
            q.put_nowait(msg)

    def _emit_live(self, kind: str, data: dict) -> None:
        """Transient frame — forwarded to subscribers, not persisted."""
        adapted = self._adapt(kind, data)
        if adapted is None:
            return
        kind, data = adapted
        msg = {"seq": 0, "kind": kind, "data": data}
        for q in self.subscribers:
            q.put_nowait(msg)

    def _set_status(self, status: str) -> None:
        self.status = status
        self._emit_live("status", {"status": status})

    # -- session attach -----------------------------------------------------------
    async def _ensure_cli_session(self) -> None:
        session = self.store.get_session(self.sid) or {}
        cwd = session.get("cwd") or self.config.default_cwd
        cli_sid = session.get("cli_session_id")
        if cli_sid and cli_sid in self.conn.loaded_sessions:
            self._bind(cli_sid)
            return
        if cli_sid:
            try:
                res = await self.conn.request(
                    "session/load",
                    {"sessionId": cli_sid, "cwd": cwd, "mcpServers": []},
                )
                self.conn.loaded_sessions.add(cli_sid)
                self._bind(cli_sid)
                await self._sync_loaded_model(session, res)
                return
            except AcpError as e:
                log.warning("session/load %s failed, starting fresh: %s", cli_sid, e)
                self.store.set_cli_session_id(self.sid, None)
        res = await self.conn.request(
            "session/new", {"cwd": cwd, "mcpServers": []}
        )
        cli_sid = res["sessionId"]
        self.store.set_cli_session_id(self.sid, cli_sid)
        self.conn.loaded_sessions.add(cli_sid)
        self._bind(cli_sid)
        await self._apply_options(session, res)

    def _bind(self, cli_sid: str) -> None:
        self._cli_sid = cli_sid
        self.conn.register_session(cli_sid, self._on_update, self._on_agent_request)

    async def _apply_options(self, session: dict, new_result: dict) -> None:
        """Spawn-time options: ACP mode via session/set_mode, model via
        session/set_config_option (the "model" config select)."""
        mode = session.get("permission_mode")
        if mode in self.VALID_MODES:
            try:
                await self.conn.request(
                    "session/set_mode",
                    {"sessionId": self._cli_sid, "modeId": mode},
                )
            except AcpError as e:
                log.warning("session/set_mode %s failed: %s", mode, e)
        model = session.get("model")
        current = _current_model(new_result)
        if current and not model and getattr(self.conn, "model_default", "") is None:
            # A no-model session/new reports the account default.
            self.conn.model_default = current
        if model and model != current:
            await self._apply_model(model)
        else:
            self._report_model(current)

    async def _sync_loaded_model(self, session: dict, load_result: Any) -> None:
        """After session/load: re-assert a requested model the loaded
        session doesn't report (a change made while detached), else
        record what it runs."""
        model = session.get("model")
        current = _current_model(load_result)
        if model and current and model != current:
            await self._apply_model(model)
        else:
            self._report_model(current or None)

    async def _apply_model(self, model: str) -> bool:
        """session/set_config_option for the "model" select — hot on
        a live session. Records the model the result reports (falls
        back to the requested one)."""
        try:
            res = await self.conn.request(
                "session/set_config_option",
                {
                    "sessionId": self._cli_sid,
                    "configId": "model",
                    "value": model,
                },
            )
        except AcpError as e:
            log.warning("session/set_config_option model failed: %s", e)
            return False
        self._report_model(_current_model(res) or model)
        return True

    def _report_model(self, model: Any) -> None:
        setter = getattr(self.store, "set_effective_model", None)
        if model and setter is not None:
            setter(self.sid, str(model))

    async def set_model(self, model: str | None) -> str:
        """Change the session's model. Persisted on the row; applied
        hot via set_config_option when the CLI session is attached
        (``"live"``), else on the next attach (``"reconnect"``)."""
        setter = getattr(self.store, "set_model", None)
        if setter is not None:
            setter(self.sid, model)
        else:
            row = self.store.get_session(self.sid)
            if row is not None:
                row["model"] = model
        if (
            model
            and self._cli_sid
            and self._cli_sid in self.conn.loaded_sessions
        ):
            if await self._apply_model(model):
                return "live"
        return "reconnect"

    # -- revert/fork extension ---------------------------------------------------
    def _require_revert(self) -> None:
        # None = capability unknown (pre-initialize conn or a stub) —
        # let the request itself fail rather than refuse blindly.
        if getattr(self.conn, "revert_supported", None) is False:
            raise AcpError(
                -32601,
                f"{getattr(self.conn, 'AGENT_LABEL', 'devin acp')} does "
                "not support the revert/fork extension "
                "(no cognition.ai/revert capability)",
            )

    async def list_steps(self) -> list[dict]:
        """Conversation steps the session can be reverted/forked at —
        `_cognition.ai/revert/listSteps`, normalized to snake_case.
        Each step carries `step_id`, `step_number`, `kind`,
        `summary` and the anchor ids (`revert_target_node_id`,
        `fork_target_node_id`)."""
        self._require_revert()
        await self.conn.ensure_started()
        await self._ensure_cli_session()
        res = await self.conn.request(
            LIST_STEPS_METHOD, {"sessionId": self._cli_sid}
        )
        return [_normalize_step(s) for s in res.get("steps") or []]

    async def fork_from_step(self, target: Any) -> str:
        """Fork the session's conversation at a step —
        `_cognition.ai/revert/forkFromStep`. `target` is a node id or
        a `list_steps` step dict (its `fork_target_node_id` is used).
        Returns the new CLI session id; this session is unchanged —
        the fork attaches separately via `session/load`."""
        node_id = _fork_node_id(target)
        self._require_revert()
        if self.status == "running":
            raise RuntimeError("session is busy")
        await self.conn.ensure_started()
        await self._ensure_cli_session()
        res = await self.conn.request(
            FORK_FROM_STEP_METHOD,
            {"sessionId": self._cli_sid, "targetNodeId": node_id},
        )
        forked = res.get("forkedSessionId")
        if not forked:
            raise AcpError(
                -32000,
                "revert/forkFromStep returned no forkedSessionId",
            )
        return str(forked)

    # -- update normalization -------------------------------------------------------
    def _on_update(self, params: dict) -> None:
        # Outside a running turn the updates are session replays (from
        # session/load) or config chatter — the stored event log already
        # covers history, so they're dropped.
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        if kind == "config_option_update":
            # Model switches (ours or the CLI's own) — keep the
            # recorded effective model honest, running or not.
            self._report_model(_current_model(update))
        if self.status != "running":
            return
        if kind == "agent_message_chunk":
            text = (update.get("content") or {}).get("text") or ""
            if not text:
                return
            self._flush_thought()
            self._msg_buf.append(text)
            self._emit_live("message_delta", {"text": text})
        elif kind == "agent_thought_chunk":
            text = (update.get("content") or {}).get("text") or ""
            if not text:
                return
            self._flush_text()
            self._thought_buf.append(text)
        elif kind == "tool_call":
            self._flush_buffers()
            meta = update.get("_meta") or {}
            name = (
                meta.get("cognition.ai/inferenceToolName")
                or update.get("kind")
                or update.get("title")
                or "tool"
            )
            raw = update.get("rawInput") or {}
            tcid = update.get("toolCallId") or ""
            for tid in _terminal_ids(update.get("content")):
                self._terminal_calls[tid] = tcid
            self._tools[tcid] = {
                "name": name,
                "input": raw,
                "title": update.get("title"),
            }
            self._emit(
                "tool_call",
                {
                    "tool_call_id": tcid,
                    "name": name,
                    "input": raw,
                    "title": update.get("title"),
                },
            )
        elif kind == "tool_call_update":
            status = update.get("status")
            tcid = update.get("toolCallId") or ""
            if status in ("completed", "failed", "cancelled"):
                tids = _terminal_ids(update.get("content"))
                for tid in tids:
                    self._terminal_calls[tid] = tcid
                terminal = next(
                    (self._terminals[t] for t in tids if t in self._terminals),
                    None,
                )
                result = {
                    "tool_call_id": tcid,
                    "content": _tool_result_text(update, terminal),
                    "is_error": status != "completed",
                    "status": status,
                }
                self._results_done[tcid] = result
                self._emit("tool_result", result)
            elif status:
                self._emit_live(
                    "tool_call_update",
                    {
                        "tool_call_id": tcid,
                        "status": status,
                        "title": update.get("title"),
                    },
                )
        elif kind in ("terminal_update", "terminal_output_chunk"):
            self._on_terminal_update(update)
        elif kind:
            # plan, usage_update, available_commands_update,
            # current_mode_update, session_info_update,
            # config_option_update, ... — forwarded raw for monitoring
            # consumers; adapters can drop them.
            self._emit_live(kind, update)

    def _flush_text(self) -> None:
        if not self._msg_buf:
            return
        text = "".join(self._msg_buf)
        self._msg_buf.clear()
        self._reply_texts.append(text)
        self._emit("message", {"role": "assistant", "text": text})

    def _flush_thought(self) -> None:
        if not self._thought_buf:
            return
        text = "".join(self._thought_buf)
        self._thought_buf.clear()
        self._emit("thought", {"text": text})

    def _flush_buffers(self) -> None:
        self._flush_thought()
        self._flush_text()

    # -- agent-owned terminals --------------------------------------------------------
    def _on_terminal_update(self, update: dict) -> None:
        """Accumulate ACP v2 agent-terminal state (display-only).

        ``terminal_update`` is an upsert keyed by ``terminalId`` —
        ``command``/``cwd``/``exitStatus`` patch (null clears),
        ``output.data`` is an authoritative base64 snapshot replacing
        prior bytes. ``terminal_output_chunk`` appends one
        independently-encoded base64 chunk. Chunks for unseen ids
        create the entry (updates can precede the tool_call reference
        — the spec allows either order).
        """
        tid = update.get("terminalId")
        if not tid:
            return
        term = self._terminals.setdefault(
            tid, {"command": None, "output": b"", "exit_code": None}
        )
        if update.get("sessionUpdate") == "terminal_output_chunk":
            term["output"] = (
                term["output"] + _b64(update.get("data"))
            )[-_TERMINAL_KEEP_BYTES:]
            return
        if "command" in update:
            term["command"] = update["command"]
        if "output" in update:
            term["output"] = _b64(
                (update.get("output") or {}).get("data")
            )[-_TERMINAL_KEEP_BYTES:]
        if "exitStatus" in update:
            term["exit_code"] = (update.get("exitStatus") or {}).get(
                "exitCode"
            )
        # A completed tool_call_update can win the race against the
        # terminal's final upsert. Re-emit tool_result (same
        # tool_call_id — consumers correlate by id, last frame wins)
        # so the journal ends up with the real output instead of the
        # "not sent" note. Emitted only when the content improves;
        # _results_done tracks the latest so successive late upserts
        # don't duplicate frames.
        tcid = self._terminal_calls.get(tid)
        prev = self._results_done.get(tcid) if tcid else None
        if prev is not None:
            content = _terminal_result_text(term)
            if content and content != prev["content"]:
                result = {**prev, "content": content}
                self._results_done[tcid] = result
                self._emit("tool_result", result)

    # -- turn -----------------------------------------------------------------------
    async def send(self, text: str) -> None:
        async with self._lock:
            if self.status == "running":
                raise RuntimeError("session is busy")
            try:
                await self.conn.ensure_started()
                await self._ensure_cli_session()
            except AcpError as e:
                self._emit("error", {"message": str(e)})
                self._set_status("error")
                return
            self._emit("user_message", {"text": text})
            self.store.set_title(self.sid, text[:80])
            self._set_status("running")
            self._cancelled = False
            self._interrupted_emitted = False
            self._msg_buf.clear()
            self._thought_buf.clear()
            self._reply_texts.clear()
            self._turn_ms = time.monotonic()
            self._prompt_task = asyncio.create_task(self._run_prompt(text))

    async def _run_prompt(self, text: str) -> None:
        try:
            result = await self.conn.request(
                "session/prompt",
                {
                    "sessionId": self._cli_sid,
                    "prompt": [{"type": "text", "text": text}],
                },
            )
        except asyncio.CancelledError:
            self._emit_interrupted()
            return
        except Exception as e:
            if self._cancelled or self._interrupted_emitted:
                self._emit_interrupted()
            elif self.status == "running":
                log.exception("%s prompt failed", getattr(self.conn, "AGENT_LABEL", "devin acp"))
                self._flush_buffers()
                self._emit("error", {"message": str(e)})
                self._set_status("error")
            return
        if self._cancelled or (result or {}).get("stopReason") == "cancelled":
            self._emit_interrupted()
            return
        self._flush_buffers()
        duration_ms = (
            (time.monotonic() - self._turn_ms) * 1000
            if self._turn_ms is not None
            else None
        )
        usage = result.get("usage") or {}
        self._emit(
            "turn_result",
            {
                "stop_reason": (result or {}).get("stopReason"),
                "duration_ms": duration_ms,
                "text": "".join(self._reply_texts),
                "usage": usage or None,
            },
        )
        self._set_status("idle")

    def _emit_interrupted(self) -> None:
        if self._interrupted_emitted:
            return
        self._interrupted_emitted = True
        self._flush_buffers()
        self._emit("interrupted", {})
        self._set_status("idle")

    async def interrupt(self) -> None:
        self._deny_all_pending()
        self._cancelled = True
        if self._cli_sid and self.status == "running":
            with contextlib.suppress(AcpError):
                await self.conn.notify(
                    "session/cancel", {"sessionId": self._cli_sid}
                )
        # Emit immediately — the prompt response resolves on its own but
        # the UI shouldn't wait on it. _run_prompt dedupes via the flag.
        self._emit_interrupted()

    async def close(self) -> None:
        # Detach only: the CLI session stays in devin's DB (it can be
        # re-attached later via session/load).
        self.conn.off_down(self._on_conn_down)
        self._deny_all_pending()
        if self._cli_sid:
            self.conn.unregister_session(self._cli_sid)
            if self.status == "running":
                with contextlib.suppress(AcpError):
                    await self.conn.notify(
                        "session/cancel", {"sessionId": self._cli_sid}
                    )
            self._cli_sid = None
        if self._prompt_task and not self._prompt_task.done():
            self._prompt_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._prompt_task
        self._set_status("idle")

    def _on_conn_down(self) -> None:
        """The shared proc died: pending prompts fail via their futures;
        surface it here so subscribers see the error even if none was
        in flight. Sessions re-attach via session/load on next send."""
        if self._cli_sid:
            self.conn.unregister_session(self._cli_sid)
        self._cli_sid = None
        self._deny_all_pending()
        if self.status == "running":
            label = getattr(self.conn, "AGENT_LABEL", "devin acp")
            self._emit("error", {"message": f"{label} process exited"})
            self._set_status("error")

    # -- interactive permissions -----------------------------------------------------
    async def _on_agent_request(
        self, method: str, params: dict, request_id: Any
    ) -> dict:
        if method != "session/request_permission":
            raise AcpError(-32601, f"{method} not implemented")
        options = params.get("options") or []
        tool_call = params.get("toolCall") or {}
        tcid = tool_call.get("toolCallId") or ""
        tool = self._tools.get(tcid) or {}
        meta = tool_call.get("_meta") or {}
        rid = str(request_id)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = {
            "future": fut,
            "options": options,
            "tool_name": tool.get("name") or "tool",
        }
        self._emit(
            "permission_request",
            {
                "request_id": rid,
                "tool_name": tool.get("name") or "tool",
                "input": tool.get("input") or {},
                "description": meta.get("cognition.ai/editableCommand")
                or tool.get("title"),
                "options": options,
            },
        )
        self._pending_timers[rid] = asyncio.create_task(
            self._permission_timeout(rid)
        )
        try:
            outcome = await fut
        finally:
            timer = self._pending_timers.pop(rid, None)
            if timer:
                timer.cancel()
        if outcome.get("option_id"):
            return {
                "outcome": {
                    "outcome": "selected",
                    "optionId": outcome["option_id"],
                }
            }
        return {"outcome": {"outcome": "cancelled"}}

    async def _permission_timeout(self, rid: str) -> None:
        await asyncio.sleep(self.config.permission_timeout)
        entry = self._pending.get(rid)
        if entry is None:
            return
        self._resolve_permission(rid, "deny", None, None)
        if not entry["future"].done():
            entry["future"].set_result({"cancelled": True})

    async def respond_to_permission(
        self,
        rid: str,
        decision: str,
        message: str | None = None,
        option_id: str | None = None,
    ) -> None:
        entry = self._pending.get(rid)
        if entry is None:
            return  # already resolved — first answer wins (multi-tab safe)
        options = entry.get("options") or []
        chosen = None
        if option_id:
            chosen = next(
                (o for o in options if o.get("optionId") == option_id), None
            )
        if chosen is None:
            want = _DECISION_TO_KIND.get(decision, "reject_once")
            chosen = next(
                (o for o in options if o.get("kind") == want), None
            ) or next(
                (o for o in options if o.get("optionId") == want), None
            )
        kind = (chosen or {}).get("kind") or ""
        if kind.startswith("reject"):
            bucket = "deny"
        elif kind == "allow_always":
            bucket = "always"
        else:
            bucket = "allow" if chosen else "deny"
        self._resolve_permission(
            rid, bucket, (chosen or {}).get("optionId"), (chosen or {}).get("name")
        )
        fut = entry["future"]
        if not fut.done():
            if chosen:
                fut.set_result({"option_id": chosen["optionId"]})
            else:
                fut.set_result({"cancelled": True})

    def _resolve_permission(
        self,
        rid: str,
        decision: str,
        option_id: str | None,
        option_name: str | None,
    ) -> None:
        entry = self._pending.pop(rid, None)
        timer = self._pending_timers.pop(rid, None)
        if timer:
            timer.cancel()
        if entry is None:
            return
        self._emit(
            "permission_resolved",
            {
                "request_id": rid,
                "decision": decision,
                "tool_name": entry.get("tool_name"),
                "option_id": option_id,
                "option_name": option_name,
            },
        )

    def _deny_all_pending(self) -> None:
        for rid in list(self._pending):
            entry = self._pending.get(rid)
            self._resolve_permission(rid, "deny", None, None)
            if entry and not entry["future"].done():
                entry["future"].set_result({"cancelled": True})
