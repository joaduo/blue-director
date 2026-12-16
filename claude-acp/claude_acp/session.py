"""One Claude Code session via the official Claude Agent SDK.

Wraps `ClaudeSDKClient` (connect / query / receive_messages /
interrupt), the transcript fork helpers (`get_session_messages` /
`fork_session` for step listing and session fork) and normalizes SDK
messages into the same neutral event vocabulary `devin-acp` emits —
subscribers receive `{seq, kind, data}` frames; persisted events
additionally go through `store.add_event`.

Unlike `devin acp` there is no shared subprocess: each `ClaudeSession`
owns one `ClaudeSDKClient` (one bundled `claude` CLI process). Sessions
persist natively under `~/.claude/projects/<cwd-slug>/<session-id>.jsonl`
and are re-attached with `ClaudeAgentOptions(resume=...)`.

Neutral event kinds (identical to devin-acp):

    user_message        {"text": str}                     the prompt we sent
    message_delta       {"text": str}                     live assistant text chunk
    message             {"role": "assistant", "text": str} flushed text block
    thought             {"text": str}                     flushed reasoning block
    tool_call           {"tool_call_id", "name", "input", "title"}
    tool_result         {"tool_call_id", "content", "is_error", "status"}
    tool_call_update    {"tool_call_id", "status", "title"} live, non-terminal only
    permission_request  {"request_id", "tool_name", "input", "description", "options"}
    permission_resolved {"request_id", "decision", "tool_name", "option_id", "option_name"}
    task_started        {"task_id", "description", "tool_use_id", "task_type"}
    task_progress       {"task_id", "description", "last_tool_name", "usage"}
    task_notification   {"task_id", "status", "summary", "output_file", "usage"}
    task_updated        {"task_id", "status", "patch"}
    task_wakeup         {"text", "tasks"}   injected re-prompt after tasks finish
    turn_result         {"stop_reason", "duration_ms", "text", "usage",
                         "pending_tasks", "raw"}
    interrupted         {}
    error               {"message": str}
    status              {"status": "idle"|"running"|"error"}  live only
    system_<subtype>    any non-init, non-task SystemMessage subtype
                        (compact_boundary, hook_progress, ...) forwarded
                        live with the raw payload — for monitoring
                        consumers; adapters can drop them.

`message_delta`, `tool_call_update`, `status` and the `system_*` frames
are live-only (seq 0, never persisted). Everything else is persisted via
`store.add_event` — after passing through `SessionConfig.event_adapter`
when one is configured (adapter returns `None` to drop the event).

Permission checks arrive through the SDK `can_use_tool` callback when
Claude Code's permission rules evaluate to "ask". `respond_to_permission`
answers allow/always/deny; "always" additionally returns a session-scoped
`addRules` permission update (best-effort — the CLI owns the final say).
Note the callback is *not* invoked under `permission_mode=
"bypassPermissions"` — the SDK shadows it by design.

Background tasks (SDK Task*Messages — subagents, shell tasks, ...): a
`ResultMessage` does NOT end the turn while task ids are still active.
`_run_prompt` keeps consuming `receive_messages()` past the result —
the CLI queues task lifecycle notices on the same stream — and once
every tracked task reaches a terminal status (via `task_notification`
or a terminal `task_updated`) it injects a wake-up `query()` listing
the completions so the model consolidates and keeps working. The
follow-up turn is consumed the same way, so new tasks extend the wait
again. Status stays "running" the whole time (`send()` stays busy;
`interrupt()` cancels the wait immediately). `max_background_wait_s`
caps each post-result wait window: on expiry `turn_result` is emitted
anyway with `pending_tasks` listing what never finished.
"""
import asyncio
import contextlib
import itertools
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    PermissionUpdate,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TaskNotificationMessage,
    TaskProgressMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    fork_session,
    get_session_messages,
)
from claude_agent_sdk.types import (
    PermissionRuleValue,
    TERMINAL_TASK_STATUSES,
)

log = logging.getLogger("claude_acp.session")

# ClaudeAgentOptions.permission_mode values, plus a few aliases so callers
# can use the same spellings as devin-acp/ACP modes.
CLAUDE_MODES = (
    "default",
    "acceptEdits",
    "plan",
    "bypassPermissions",
    "dontAsk",
    "auto",
)

_MODE_ALIASES = {
    "normal": "default",
    "bypass": "bypassPermissions",
    "accept-edits": "acceptEdits",
    "auto-accept": "acceptEdits",
}

_PERMISSION_OPTIONS = [
    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
    {"optionId": "allow_always", "name": "Always allow", "kind": "allow_always"},
    {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
]

# (kind, data) -> (kind, data) | None — translate/drop emitted events.
EventAdapter = Callable[[str, dict], "tuple[str, dict] | None"]

_DECISION_TO_KIND = {
    "allow": "allow_once",
    "auto": "allow_once",
    "always": "allow_always",
    "deny": "reject_once",
}


class SessionStore(Protocol):
    """Persistence contract for session metadata + the event log.

    The session row is a plain dict; ClaudeSession reads `cwd`,
    `cli_session_id`, `permission_mode`, `model` and `allowed_tools`
    from it. Any object with these four methods satisfies the protocol —
    including `MemoryStore` below and blue-agent's journal store.
    """

    def get_session(self, sid: str) -> dict | None: ...

    def set_cli_session_id(self, sid: str, cli_session_id: str | None) -> None: ...

    def set_title(self, sid: str, title: str) -> None: ...

    def add_event(self, sid: str, kind: str, data: dict) -> int: ...


class MemoryStore:
    """In-memory `SessionStore` — for consumers that don't need a journal.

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
    """Tunables for `ClaudeSession`."""

    # Fallback cwd when the session row doesn't carry one.
    default_cwd: str = ""
    # Seconds before an unanswered permission request is auto-denied.
    permission_timeout: float = 120.0
    # Optional (kind, data) -> (kind, data) | None translator applied to
    # every emitted event (persisted and live). Return None to drop.
    event_adapter: EventAdapter | None = None
    # ClaudeAgentOptions passthrough — session-row values win when set.
    permission_mode: str | None = None
    allowed_tools: list[str] | None = None
    disallowed_tools: list[str] | None = None
    model: str | None = None
    system_prompt: Any = None
    max_turns: int | None = None
    # When False, `can_use_tool` is not installed and the CLI handles
    # permissions internally per `permission_mode` (no permission_request
    # events). A session-row `interactive_permissions` value wins over
    # this default when present. Default True: surface every check.
    interactive_permissions: bool = True
    # Ceiling on each post-ResultMessage wait for background tasks —
    # a hung task must not hold the turn forever. On expiry
    # `turn_result` is emitted with `pending_tasks` filled. None waits
    # indefinitely (until tasks end or interrupt()).
    max_background_wait_s: float | None = 600.0


def _norm_permission_mode(mode: str | None) -> str | None:
    if not mode:
        return None
    return _MODE_ALIASES.get(mode, mode)


def _flatten_text(content: Any) -> str:
    """Flatten SDK tool-result content (str | list[dict] | None) to text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif "content" in item:
                    nested = _flatten_text(item.get("content"))
                    if nested:
                        parts.append(nested)
        return "\n".join(p for p in parts if p)
    if isinstance(content, dict):
        text = content.get("text")
        if isinstance(text, str):
            return text
        return _flatten_text(content.get("content"))
    return ""


def _stream_delta_text(event: dict) -> str:
    """Extract streamed assistant text from a raw Anthropic stream event."""
    if event.get("type") != "content_block_delta":
        return ""
    delta = event.get("delta") or {}
    if delta.get("type") == "text_delta":
        return delta.get("text") or ""
    return ""


def _normalize_usage(usage: dict | None, cost_usd: float | None) -> dict | None:
    """Canonical usage shape shared with devin-acp consumers."""
    if not usage and cost_usd is None:
        return None
    usage = usage or {}
    return {
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "cache_read_tokens": usage.get("cache_read_input_tokens"),
        "cache_write_tokens": usage.get("cache_creation_input_tokens"),
        "cost_usd": cost_usd,
    }


def _step_from_message(msg: Any, index: int) -> dict:
    """One `list_steps` entry for a transcript message — same key
    vocabulary devin's revert steps use (`fork_target_node_id` is the
    anchor handed back to `fork_from_step`), so broker and callers
    handle both backends identically."""
    message = msg.message
    content = message.get("content") if isinstance(message, dict) else message
    summary = _flatten_text(content).replace("\n", " ").strip()
    return {
        "step_id": msg.uuid,
        "step_number": index + 1,
        "kind": msg.type,
        "summary": summary[:160],
        "fork_target_node_id": msg.uuid,
    }


def _fork_message_id(target: Any) -> str | None:
    """The `up_to_message_id` for `fork_session` — a raw message UUID,
    a `list_steps` step dict (its `fork_target_node_id` is used), or
    None for a full-transcript fork."""
    if isinstance(target, dict):
        target = (
            target.get("fork_target_node_id")
            or target.get("up_to_message_id")
            or target.get("step_id")
        )
    if target is not None and not isinstance(target, str):
        raise ValueError(
            "fork target must be a message uuid or a step with "
            "fork_target_node_id"
        )
    return target


def _claude_projects_dirs() -> list[Path]:
    dirs = [Path.home() / ".claude" / "projects"]
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if config_dir:
        dirs.append(Path(config_dir) / "projects")
    return dirs


def _transcript_exists(session_id: str) -> bool:
    """Whether ~/.claude/projects/*/<session-id>.jsonl exists — cheap
    pre-check so we don't attempt `resume` on a session the CLI never
    wrote (deleted transcripts, different machine, fresh config dir)."""
    for base in _claude_projects_dirs():
        try:
            for transcript in base.glob(f"*/{session_id}.jsonl"):
                if transcript.is_file():
                    return True
        except OSError:
            continue
    return False


def delete_session_transcripts(session_id: str) -> list[Path]:
    """Unlink every ``*/<session-id>.jsonl`` under the claude projects
    dirs — the real delete for a claude session (with the transcript
    gone, ``resume=`` has nothing to re-attach). Returns the removed
    paths."""
    removed: list[Path] = []
    for base in _claude_projects_dirs():
        try:
            hits = list(base.glob(f"*/{session_id}.jsonl"))
        except OSError:
            continue
        for transcript in hits:
            try:
                transcript.unlink()
                removed.append(transcript)
            except OSError:
                continue
    return removed


class ClaudeSession:
    def __init__(
        self,
        sid: str,
        store: SessionStore,
        *,
        config: SessionConfig | None = None,
        client_factory: Callable[[ClaudeAgentOptions], Any] | None = None,
    ):
        self.sid = sid
        self.store = store
        self.config = config or SessionConfig()
        self._client_factory = client_factory or ClaudeSDKClient
        self.status = "idle"  # idle | running | error
        self.subscribers: set[asyncio.Queue] = set()
        self._cli_sid: str | None = None
        self._client: Any = None
        self._client_options: ClaudeAgentOptions | None = None
        # request_id -> {"future", "tool_name", "input", "options"}
        self._pending: dict[str, dict] = {}
        self._pending_timers: dict[str, asyncio.Task] = {}
        self._perm_counter = itertools.count(1)
        self._msg_buf: list[str] = []
        self._thought_buf: list[str] = []
        self._reply_texts: list[str] = []
        self._turn_ms: float | None = None
        self._prompt_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._cancelled = False
        self._interrupted_emitted = False
        self._last_prompt = ""
        # Background-task lifecycle: task_id -> info while running,
        # task_id -> terminal record once finished (consumed by the
        # wake-up prompt). _awaiting_tasks marks the post-ResultMessage
        # window where the turn stays open on live tasks.
        self._active_tasks: dict[str, dict] = {}
        self._finished_tasks: dict[str, dict] = {}
        self._awaiting_tasks = False
        self._tasks_wait_deadline: float | None = None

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

    # -- client attach -------------------------------------------------------------
    @staticmethod
    def _session_system_prompt(session: dict) -> Any:
        """Session-row `system_prompt` maps to `--append-system-prompt`
        (the gtext-server semantic): a bare string becomes the SDK's
        preset-append form. A non-string value is passed through as-is
        (already an SDK SystemPrompt* shape)."""
        sp = session.get("system_prompt")
        if sp is None:
            return None
        if isinstance(sp, str):
            return {"type": "preset", "append": sp}
        return sp

    def _build_options(
        self, session: dict, cwd: str, resume: str | None
    ) -> ClaudeAgentOptions:
        interactive = session.get("interactive_permissions")
        if interactive is None:
            interactive = self.config.interactive_permissions
        system_prompt = self._session_system_prompt(session)
        if system_prompt is None:
            system_prompt = self.config.system_prompt
        return ClaudeAgentOptions(
            cwd=cwd,
            resume=resume,
            permission_mode=_norm_permission_mode(
                session.get("permission_mode") or self.config.permission_mode
            ),
            allowed_tools=(
                session.get("allowed_tools") or self.config.allowed_tools or []
            ),
            disallowed_tools=self.config.disallowed_tools or [],
            model=session.get("model") or self.config.model,
            system_prompt=system_prompt,
            max_turns=self.config.max_turns,
            can_use_tool=self._can_use_tool if interactive else None,
        )

    async def _connect(self, cwd: str, resume: str | None) -> None:
        session = self.store.get_session(self.sid) or {}
        options = self._build_options(session, cwd, resume)
        client = self._client_factory(options)
        await client.connect()
        self._client = client
        self._client_options = options

    async def _ensure_client(self) -> None:
        if self._client is not None:
            return
        session = self.store.get_session(self.sid) or {}
        cwd = session.get("cwd") or self.config.default_cwd
        cli_sid = session.get("cli_session_id")
        if cli_sid and not _transcript_exists(cli_sid):
            log.warning(
                "claude session %s has no transcript on disk, starting fresh",
                cli_sid,
            )
            self.store.set_cli_session_id(self.sid, None)
            cli_sid = None
        try:
            await self._connect(cwd, cli_sid)
        except Exception as e:
            if not cli_sid:
                raise
            log.warning("claude resume %s failed, starting fresh: %s", cli_sid, e)
            with contextlib.suppress(Exception):
                if self._client is not None:
                    await self._client.disconnect()
            self._client = None
            self.store.set_cli_session_id(self.sid, None)
            await self._connect(cwd, None)
        self._cli_sid = cli_sid

    # -- message normalization -------------------------------------------------------
    def _on_message(self, msg: Any) -> None:
        if isinstance(msg, TaskStartedMessage):
            self._on_task_started(msg)
        elif isinstance(msg, TaskProgressMessage):
            self._on_task_progress(msg)
        elif isinstance(msg, TaskNotificationMessage):
            self._on_task_notification(msg)
        elif isinstance(msg, TaskUpdatedMessage):
            self._on_task_updated(msg)
        elif isinstance(msg, SystemMessage):
            if msg.subtype == "init":
                sid = (msg.data or {}).get("session_id")
                if sid and sid != self._cli_sid:
                    self._cli_sid = sid
                    self.store.set_cli_session_id(self.sid, sid)
                self._report_model((msg.data or {}).get("model"))
            else:
                self._emit_live(
                    f"system_{msg.subtype}",
                    {"subtype": msg.subtype, "data": msg.data},
                )
        elif isinstance(msg, StreamEvent):
            # Raw API stream deltas — live preview only. The complete
            # AssistantMessage that follows carries the authoritative
            # text; buffering deltas too would double the "message".
            text = _stream_delta_text(msg.event or {})
            if not text:
                return
            self._flush_thought()
            self._emit_live("message_delta", {"text": text})
        elif isinstance(msg, AssistantMessage):
            if msg.error:
                self._emit("error", {"message": str(msg.error)})
            for block in msg.content or []:
                self._on_block(block)
            if msg.usage:
                self._emit_live("usage_update", {"usage": msg.usage})
        elif isinstance(msg, UserMessage):
            self._on_user_message(msg)

    def _on_block(self, block: Any) -> None:
        if isinstance(block, TextBlock):
            self._flush_thought()
            self._msg_buf.append(block.text)
        elif isinstance(block, ThinkingBlock):
            self._flush_text()
            self._thought_buf.append(block.thinking)
        elif isinstance(block, ToolUseBlock):
            self._flush_buffers()
            self._emit(
                "tool_call",
                {
                    "tool_call_id": block.id,
                    "name": block.name,
                    "input": block.input or {},
                    "title": getattr(block, "title", None),
                },
            )
        elif isinstance(block, ToolResultBlock):
            self._emit(
                "tool_result",
                {
                    "tool_call_id": block.tool_use_id,
                    "content": _flatten_text(block.content),
                    "is_error": bool(block.is_error),
                    "status": "failed" if block.is_error else "completed",
                },
            )
        else:
            # ServerToolUseBlock, MCP tool blocks, unknown future blocks —
            # surface the call itself so monitoring still sees activity.
            name = getattr(block, "name", None)
            bid = getattr(block, "id", None) or getattr(block, "tool_use_id", None)
            if name and bid:
                self._flush_buffers()
                self._emit(
                    "tool_call",
                    {
                        "tool_call_id": bid,
                        "name": f"server:{name}",
                        "input": getattr(block, "input", {}) or {},
                        "title": None,
                    },
                )

    def _on_user_message(self, msg: UserMessage) -> None:
        content = msg.content
        blocks: list[Any]
        if isinstance(content, str):
            blocks = [content]
        elif isinstance(content, list):
            blocks = list(content)
        else:
            blocks = []
        for block in blocks:
            if isinstance(block, ToolResultBlock):
                self._emit(
                    "tool_result",
                    {
                        "tool_call_id": block.tool_use_id,
                        "content": _flatten_text(block.content),
                        "is_error": bool(block.is_error),
                        "status": "failed" if block.is_error else "completed",
                    },
                )
            elif isinstance(block, dict) and block.get("type") == "tool_result":
                self._emit(
                    "tool_result",
                    {
                        "tool_call_id": block.get("tool_use_id") or block.get("id"),
                        "content": _flatten_text(block.get("content")),
                        "is_error": bool(block.get("is_error")),
                        "status": "failed" if block.get("is_error") else "completed",
                    },
                )
            else:
                # String/TextBlock content: our own prompt echo (matches
                # _last_prompt) or an injected turn — neither is re-emitted;
                # send() already logged user_message for ours.
                text = block if isinstance(block, str) else getattr(block, "text", None)
                if isinstance(text, str) and text != self._last_prompt:
                    log.debug("claude user message not echoed: %.80r", text)

    # -- background task lifecycle ------------------------------------------------
    def _on_task_started(self, msg: TaskStartedMessage) -> None:
        self._active_tasks[msg.task_id] = {
            "description": msg.description,
            "tool_use_id": msg.tool_use_id,
            "task_type": msg.task_type,
        }
        self._emit(
            "task_started",
            {
                "task_id": msg.task_id,
                "description": msg.description,
                "tool_use_id": msg.tool_use_id,
                "task_type": msg.task_type,
            },
        )

    def _on_task_progress(self, msg: TaskProgressMessage) -> None:
        # A progress notice for an id we never saw start still counts —
        # the task is alive until proven terminal.
        self._active_tasks.setdefault(
            msg.task_id,
            {"description": msg.description, "tool_use_id": msg.tool_use_id},
        )
        self._emit(
            "task_progress",
            {
                "task_id": msg.task_id,
                "description": msg.description,
                "last_tool_name": msg.last_tool_name,
                "usage": dict(msg.usage) if msg.usage else None,
            },
        )

    def _on_task_notification(self, msg: TaskNotificationMessage) -> None:
        self._complete_task(
            msg.task_id,
            status=msg.status,
            summary=msg.summary,
            output_file=msg.output_file,
        )
        self._emit(
            "task_notification",
            {
                "task_id": msg.task_id,
                "status": msg.status,
                "summary": msg.summary,
                "output_file": msg.output_file,
                "usage": dict(msg.usage) if msg.usage else None,
            },
        )

    def _on_task_updated(self, msg: TaskUpdatedMessage) -> None:
        # Some tasks report completion ONLY via a terminal task_updated
        # (e.g. TaskStop kills) — clear the active id on either channel.
        status = msg.status or (msg.patch or {}).get("status")
        if status in TERMINAL_TASK_STATUSES:
            self._complete_task(msg.task_id, status=status)
        elif status is not None:
            self._active_tasks.setdefault(msg.task_id, {})
        self._emit(
            "task_updated",
            {
                "task_id": msg.task_id,
                "status": status,
                "patch": msg.patch,
            },
        )

    def _complete_task(
        self,
        task_id: str,
        *,
        status: str | None,
        summary: str | None = None,
        output_file: str | None = None,
    ) -> None:
        started = self._active_tasks.pop(task_id, None) or {}
        entry = self._finished_tasks.setdefault(
            task_id,
            {"task_id": task_id, "description": started.get("description")},
        )
        entry["status"] = status
        if summary:
            entry["summary"] = summary
        if output_file:
            entry["output_file"] = output_file

    async def _wake_background_tasks(self) -> None:
        """Every tracked task reached a terminal state — re-prompt the
        model with the outcomes so it consolidates and continues."""
        entries = list(self._finished_tasks.values())
        self._finished_tasks.clear()
        self._awaiting_tasks = False
        self._tasks_wait_deadline = None
        lines = [
            "All background tasks launched in this turn have finished:"
        ]
        for e in entries:
            desc = e.get("description") or e["task_id"]
            line = f"- {desc} ({e['task_id']}): {e.get('status') or 'finished'}"
            if e.get("summary"):
                line += f" — {e['summary']}"
            if e.get("output_file"):
                line += f" [full output: {e['output_file']}]"
            lines.append(line)
        lines.append(
            "Review these results and continue — report back or take "
            "the next step without waiting for further input."
        )
        prompt = "\n".join(lines)
        self._last_prompt = prompt
        self._emit("task_wakeup", {"text": prompt, "tasks": entries})
        await self._client.query(prompt)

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

    # -- turn -----------------------------------------------------------------------
    async def send(self, text: str) -> None:
        async with self._lock:
            if self.status == "running":
                raise RuntimeError("session is busy")
            try:
                await self._ensure_client()
            except Exception as e:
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
            self._last_prompt = text
            self._active_tasks.clear()
            self._finished_tasks.clear()
            self._awaiting_tasks = False
            self._tasks_wait_deadline = None
            self._prompt_task = asyncio.create_task(self._run_prompt(text))

    async def _run_prompt(self, text: str) -> None:
        result: ResultMessage | None = None
        wait_timed_out = False
        stream = None
        try:
            await self._client.query(text)
            # One continuous receive_messages() stream for the whole
            # turn: unlike receive_response() it does not end at the
            # first ResultMessage, which is exactly what the background
            # task lifecycle notices arrive after.
            stream = self._client.receive_messages()
            while True:
                try:
                    if self._awaiting_tasks:
                        deadline = self._tasks_wait_deadline
                        if deadline is None:
                            msg = await anext(stream)
                        else:
                            msg = await asyncio.wait_for(
                                anext(stream),
                                max(0.0, deadline - time.monotonic()),
                            )
                    else:
                        msg = await anext(stream)
                except asyncio.TimeoutError:
                    wait_timed_out = True
                    break
                except StopAsyncIteration:
                    break
                if isinstance(msg, ResultMessage):
                    result = msg
                    if self._active_tasks:
                        # The model ended its turn but background tasks
                        # are still running: hold the turn open, flush
                        # what was said so far, and keep consuming —
                        # the tasks' completions re-wake it below.
                        self._flush_buffers()
                        self._awaiting_tasks = True
                        if (
                            self._tasks_wait_deadline is None
                            and self.config.max_background_wait_s is not None
                        ):
                            self._tasks_wait_deadline = (
                                time.monotonic()
                                + self.config.max_background_wait_s
                            )
                        continue
                    break
                self._on_message(msg)
                if (
                    self._awaiting_tasks
                    and not self._active_tasks
                    and not self._cancelled
                ):
                    await self._wake_background_tasks()
        except asyncio.CancelledError:
            self._emit_interrupted()
            return
        except Exception as e:
            if self._cancelled or self._interrupted_emitted:
                self._emit_interrupted()
            elif self.status == "running":
                log.exception("claude prompt failed")
                self._flush_buffers()
                self._emit("error", {"message": str(e)})
                self._set_status("error")
            return
        finally:
            if stream is not None:
                with contextlib.suppress(Exception):
                    await stream.aclose()
        if self._cancelled or (
            result is not None
            and result.terminal_reason in ("aborted_streaming", "aborted_tools")
        ):
            self._emit_interrupted()
            return
        self._flush_buffers()
        pending_tasks = [
            {"task_id": task_id, **info}
            for task_id, info in self._active_tasks.items()
        ]
        self._active_tasks.clear()
        self._finished_tasks.clear()
        self._awaiting_tasks = False
        self._tasks_wait_deadline = None
        duration_ms = (
            (time.monotonic() - self._turn_ms) * 1000
            if self._turn_ms is not None
            else None
        )
        if result is None:
            self._emit("error", {"message": "stream ended without result"})
            self._set_status("error")
            return
        usage = _normalize_usage(result.usage, result.total_cost_usd)
        self._emit(
            "turn_result",
            {
                "stop_reason": result.stop_reason or result.subtype,
                "duration_ms": duration_ms,
                "text": "".join(self._reply_texts),
                "usage": usage,
                "pending_tasks": pending_tasks,
                "raw": {
                    "subtype": result.subtype,
                    "is_error": result.is_error,
                    "num_turns": result.num_turns,
                    "errors": result.errors,
                    "terminal_reason": result.terminal_reason,
                    "session_id": result.session_id,
                    "total_cost_usd": result.total_cost_usd,
                    "sdk_usage": result.usage,
                    "background_wait_timed_out": wait_timed_out,
                },
            },
        )
        self._set_status("error" if result.is_error else "idle")

    def _emit_interrupted(self) -> None:
        if self._interrupted_emitted:
            return
        self._interrupted_emitted = True
        self._awaiting_tasks = False
        self._tasks_wait_deadline = None
        self._flush_buffers()
        self._emit("interrupted", {})
        self._set_status("idle")

    async def interrupt(self) -> None:
        self._deny_all_pending()
        self._cancelled = True
        if self._client is not None and self.status == "running":
            with contextlib.suppress(Exception):
                await self._client.interrupt()
        # Waiting on background tasks is the bridge's own state — the
        # SDK interrupt above does not unblock the receive loop, so
        # cancel the prompt task to end the wait immediately.
        if (
            self._awaiting_tasks
            and self._prompt_task is not None
            and not self._prompt_task.done()
        ):
            self._prompt_task.cancel()
        # Emit immediately — the result message resolves on its own but
        # the UI shouldn't wait on it. _run_prompt dedupes via the flag.
        self._emit_interrupted()

    def _report_model(self, model: Any) -> None:
        """Forward the model the CLI reports (init message) to the
        store's optional `set_effective_model` hook."""
        setter = getattr(self.store, "set_effective_model", None)
        if model and setter is not None:
            setter(self.sid, str(model))

    async def set_model(self, model: str | None) -> str:
        """Change the session's model. Claude fixes the model at
        connect, so the row's `model` is updated and the live client
        dropped — the next `send` reconnects with `resume=` and the
        conversation continues (nothing is re-sent). Refused while a
        turn is in flight. Returns ``"reconnect"``."""
        async with self._lock:
            if self.status == "running":
                raise RuntimeError("session is busy")
            setter = getattr(self.store, "set_model", None)
            if setter is not None:
                setter(self.sid, model)
            else:
                row = self.store.get_session(self.sid)
                if row is not None:
                    row["model"] = model
            client, self._client = self._client, None
            if client is not None:
                with contextlib.suppress(Exception):
                    await client.disconnect()
        return "reconnect"

    async def close(self) -> None:
        # Detach only: the Claude session stays in ~/.claude/projects and
        # can be re-attached later via resume=.
        self._deny_all_pending()
        if self._prompt_task and not self._prompt_task.done():
            self._prompt_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._prompt_task
        client, self._client = self._client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.disconnect()
        self._set_status("idle")

    # -- transcript fork -----------------------------------------------------------
    def _transcript_dir(self, session: dict) -> str | None:
        """Project directory `fork_session`/`get_session_messages`
        scope the transcript lookup to — the session's own cwd."""
        return session.get("cwd") or self.config.default_cwd or None

    async def list_steps(self) -> list[dict]:
        """Transcript messages the session can be forked at — the
        claude counterpart of devin-acp's `list_steps`. Each step's
        `fork_target_node_id` carries the message UUID
        `fork_from_step` expects (the SDK's `up_to_message_id` — a
        fork slices the transcript up to that message, inclusive).
        Empty when nothing has been persisted yet."""
        session = self.store.get_session(self.sid) or {}
        cli_sid = session.get("cli_session_id") or self._cli_sid
        if not cli_sid:
            return []
        messages = await asyncio.to_thread(
            get_session_messages, cli_sid, self._transcript_dir(session)
        )
        return [
            _step_from_message(m, i) for i, m in enumerate(messages)
        ]

    async def fork_from_step(self, target: Any) -> str:
        """Fork the session's transcript — `claude_agent_sdk.
        fork_session`. `target` is a message UUID, a `list_steps`
        step dict, or None (full transcript). Returns the forked
        session's id; this session is unchanged — the fork attaches
        separately via `ClaudeAgentOptions(resume=...)` on first send.

        Disk-only: the CLI flushes transcript entries as they land, so
        an idle-but-connected session forks cleanly — a running turn
        is refused (the tail would be a partial write). Forked
        sessions start without undo/file-history snapshots — the fork
        rewinds the conversation, not the checkout."""
        up_to = _fork_message_id(target)
        if self.status == "running":
            raise RuntimeError("session is busy")
        session = self.store.get_session(self.sid) or {}
        cli_sid = session.get("cli_session_id") or self._cli_sid
        if not cli_sid:
            raise FileNotFoundError(
                "claude session has no transcript to fork — "
                "send a message first"
            )
        result = await asyncio.to_thread(
            fork_session, cli_sid, self._transcript_dir(session), up_to
        )
        return result.session_id

    # -- interactive permissions -----------------------------------------------------
    async def _can_use_tool(self, tool_name: str, tool_input: dict, context: Any):
        """SDK can_use_tool callback — bridge to the normalized
        permission_request/permission_resolved events."""
        rid = f"perm-{next(self._perm_counter)}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        suggestions = [
            s.to_dict() for s in (getattr(context, "suggestions", None) or [])
        ]
        self._pending[rid] = {
            "future": fut,
            "options": _PERMISSION_OPTIONS,
            "tool_name": tool_name,
            "input": tool_input or {},
        }
        data = {
            "request_id": rid,
            "tool_name": tool_name,
            "input": tool_input or {},
            "description": getattr(context, "title", None)
            or getattr(context, "description", None),
            "options": _PERMISSION_OPTIONS,
        }
        if suggestions:
            data["permission_suggestions"] = suggestions
        for key in ("decision_reason", "tool_use_id", "blocked_path"):
            value = getattr(context, key, None)
            if value:
                data[key] = value
        self._emit("permission_request", data)
        self._pending_timers[rid] = asyncio.create_task(
            self._permission_timeout(rid)
        )
        try:
            outcome = await fut
        finally:
            timer = self._pending_timers.pop(rid, None)
            if timer:
                timer.cancel()
        decision = outcome.get("decision")
        if decision in ("allow", "always"):
            updated = None
            if decision == "always":
                # Forward the CLI's own suggestions when present (same
                # shape LiveSession sends as updatedPermissions); fall
                # back to a whole-tool rule.
                updated = [
                    PermissionUpdate.from_dict(s)
                    for s in suggestions
                    if s.get("type") == "addRules"
                ] or [
                    PermissionUpdate(
                        type="addRules",
                        rules=[PermissionRuleValue(tool_name=tool_name)],
                        behavior="allow",
                        destination="session",
                    )
                ]
            return PermissionResultAllow(updated_permissions=updated)
        return PermissionResultDeny(
            message=outcome.get("message") or "Permission denied or timed out"
        )

    async def _permission_timeout(self, rid: str) -> None:
        await asyncio.sleep(self.config.permission_timeout)
        entry = self._pending.get(rid)
        if entry is None:
            return
        self._resolve_permission(rid, "deny", None, None)
        if not entry["future"].done():
            entry["future"].set_result({"decision": "deny"})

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
            fut.set_result(
                {
                    "decision": bucket,
                    "message": message,
                }
            )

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
                entry["future"].set_result({"decision": "deny"})
