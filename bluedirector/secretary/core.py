"""Secretary core: ConvContext, conversation lifecycle, turn/streaming, emit/finalize.

Shared module-level constants, errors and helpers live here; sibling
mixin modules import them from ``.core``. The public ``Secretary``
class is assembled in ``__init__.py``.
"""

import logging
import os
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import (
    date,
    timedelta,
)
from pathlib import Path
from typing import (
    Callable,
    Optional,
)
from .. import (
    directives,
    keeper,
)
from .. import mentions as mentions_mod
from ..agent_chat import (
    AgentChat,
    AgentTurn,
    chat_agent_model,
    chat_blue_id,
)
from ..claims import CheckoutClaims
from ..conversation import Conversation, slugify
from ..dispatcher import (
    BlueRunner,
    PurgeUnavailableError,
    in_container,
    secagent_container_url,
)
from ..events import (
    EventBus,
    now_ms,
)
from ..plan_queue import PlanQueue
from ..sessions import (
    Session,
    SessionStore,
    _as_list,
)
from ..sidecar_client import (
    BlueApiError,
    BlueClient,
)
from ..voice.lang_detect import LanguageDetector


logger = logging.getLogger(__name__)

#: Secretary backends. ``blue-agent`` — the only one — runs the
#: conversation through the agent sidecar's journal pipeline; the
#: ``echo`` ACP agent provides the deterministic test replies the
#: old built-in backends used to.
BACKENDS = ("blue-agent",)

#: Agents a secretary conversation may run on (mirrors the sidecar's
#: ``blue_agent.journal.AGENTS``).
SECRETARY_AGENTS = ("devin", "claude", "echo", "opencode")

# Backend name -> store era stamp. Old records-era stores (echo/e2e
# backends) still conflict with the journal backend.
MODE_BY_BACKEND = {
    "blue-agent": "journal",
}

# Sidecar error `code` -> tool-result `error` name. Only codes whose
# tool contract predates the generic passthrough need an alias; new
# codes pass through as-is (e.g. lifecycle_failed, internal).
_ERROR_CODE_ALIASES = {"dirty_checkout": "project_dirty"}



class ModeConflictError(RuntimeError):
    """The store's era stamp disagrees with the configured backend
    family — the store is left untouched for the user to fix."""

    def __init__(self, conflict: dict) -> None:
        self.conflict = conflict
        msg = (
            f"conversation store at {conflict['store_dir']} belongs "
            f"to the {conflict['stored']!r} era but the configured "
            f"backend family is {conflict['configured']!r} — "
        )
        if (conflict["stored"], conflict["configured"]) == (
            "records",
            "journal",
        ):
            # Pre-agent installs: their store was written by the
            # (removed) Gemini backend. No auto-migration.
            msg += (
                "the Gemini backend was removed and its conversations "
                "can't be served by the agent backend; move the "
                f"directory aside (e.g. mv {conflict['store_dir']} "
                f"{conflict['store_dir']}.gemini) and restart to "
                "start a fresh store"
            )
        else:
            msg += "move the directory aside or switch the backend back"
        super().__init__(msg)


class ConversationChoiceError(ValueError):
    """A conversation's requested agent/model is not available —
    ``detail`` is the structured payload (``code``, ``agent``,
    ``model``, ``valid`` for ``invalid_model``)."""

    def __init__(self, detail: dict) -> None:
        self.detail = detail
        super().__init__(detail.get("message") or str(detail))


class ActiveConversationError(RuntimeError):
    """Refusing to delete the conversation the secretary is bound to,
    or one with a turn running / prompts queued — its JSONL is still
    being appended."""


# The echo ACP test agent honours a leading ``!sleep N`` (capped)
# before replying — e2e specs use it to hold a turn open.

#: Interrupt flags kept per turn_id for the server's turn_end.
_INTERRUPTED_MAX = 256

# Fixed plans dir where pending drafts land when their conversation
# is deleted — shown as a named group in list_plan_groups/drawer.
_ARCHIVE_DIR_NAME = "archive-general"
_ARCHIVE_DIR_LABEL = "Archive General"

#: Age past which a stored ``merge_offer`` reads ``expired`` — the
#: offer event's id encodes its UTC-ms timestamp, so age is a pure
#: comparison, never stored.
MERGE_OFFER_TTL_MS = 7 * 24 * 3600 * 1000


class ConvContext:
    """One open conversation: its session file, in-memory records, the
    backend chat bound to it and its turn bookkeeping.

    The *current* conversation is one of these; others stay open in
    the background while a turn runs in them or prompts wait in their
    queue, then are released. A turn closes over its own ``ConvContext`` —
    never the current one — so switching mid-turn is safe: the turn
    keeps writing to the conversation that started it."""

    def __init__(self, session: Session, conversation: Conversation):
        self.session = session
        self.conversation = conversation
        self.agent_chat: Optional[AgentChat] = None  # blue-agent backend
        # Serializes turns of this conversation. A plain Lock: the
        # streaming path may release it on another thread (SSE).
        self.turn_lock = threading.Lock()
        self.in_turn = False
        self.turn_meta: Optional[dict] = None
        # Turns started and not yet finalized (incl. waiting on the
        # turn lock and a queued item being handed to the runner).
        self.active = 0
        # Prompts waiting for this conversation to free up, in order.
        self.queue: "list[dict]" = []
        self.draining = False

    @property
    def ref(self) -> str:
        return self.session.ref

    @property
    def busy(self) -> bool:
        return self.active > 0 or bool(self.queue)

    @property
    def idle(self) -> bool:
        return self.active == 0 and not self.queue and not self.draining


def _slugify(title: str) -> str:
    """Plan-dir slug for a title — the shared ``slugify`` core plus
    the ``"plan"`` fallback."""
    return slugify(title) or "plan"


def _parse_day(s: str) -> str:
    s = s.strip().lower()
    if s == "today":
        return date.today().isoformat()
    if s == "yesterday":
        return (date.today() - timedelta(days=1)).isoformat()
    return s  # assume ISO YYYY-MM-DD


def _sentence_deltas(text: str):
    """Split a complete reply into sentence-ish stream deltas.

    Each chunk keeps the whitespace/newline that ended it so that
    ``"".join(deltas)`` reconstructs the original text — downstream
    consumers (SSE reply, conversation record, SentenceChunker)
    concatenate deltas verbatim.
    """
    parts = re.split(r"((?<=[.!?…])\s+|\n+)", text)
    for i in range(0, len(parts), 2):
        chunk = parts[i].strip()
        if not chunk:
            continue
        sep = parts[i + 1] if i + 1 < len(parts) else ""
        yield chunk + sep


def _parse_int(value, default: Optional[int] = None) -> Optional[int]:
    """Tool args arrive as strings — parse ints leniently."""
    if value is None:
        return default
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _truthy(value) -> bool:
    """Tool args arrive as strings — "true"/"1"/"yes" -> True."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _sidecar_error(e: BlueApiError) -> dict:
    """BlueApiError -> tool-result dict — structured sidecar errors
    pass through under their own `code` (the secretary relays
    `message`/`step`/tails)."""
    if isinstance(e.detail, dict):
        code = e.detail.get("code") or "sidecar_error"
        return {
            "error": _ERROR_CODE_ALIASES.get(code, code),
            "status": e.status_code,
            **e.detail,
        }
    return {"error": str(e)}


def _event_snippet(kind: str, data: dict) -> str:
    """One-line digest of a journal event for agent_events."""
    if kind in ("message", "thought", "user_message"):
        return (data.get("text") or "")[:160]
    if kind == "tool_call":
        return str(data.get("name") or data.get("title") or "tool")
    if kind == "tool_result":
        return str(data.get("status") or "done")
    if kind == "turn_result":
        return "turn finished"
    if kind in ("error", "interrupted"):
        return str(data.get("message") or data.get("reason") or kind)
    if kind == "permission_request":
        return f"permission: {data.get('tool_name') or '?'}"
    return ""


def config_backend(cfg: dict) -> str:
    """Secretary backend selected by config alone
    (``agent.secretary.backend``; ``auto``/unset → ``blue-agent``)."""
    sec_cfg = ((cfg.get("agent") or {}).get("secretary")) or {}
    backend = (sec_cfg.get("backend") or "auto").lower()
    return "blue-agent" if backend == "auto" else backend



class CoreMixin:
    """Conversation plumbing, lifecycle, queueing and the turn/streaming pipeline — ``Secretary``'s ``__init__`` lives here."""

    def __init__(
        self,
        cfg: dict,
        bus: EventBus,
        conversation: Conversation,
        runner: BlueRunner,
        base_dir: Path,
        store: SessionStore,
        backend: Optional[str] = None,
    ) -> None:
        agent_cfg = cfg.get("agent") or {}
        sessions_cfg = agent_cfg.get("sessions") or {}
        self.bus = bus
        bus.sink = self._store_event
        # The first conversation opened reuses this object; later ones
        # recycle the released one or get their own.
        self._conv_seed: Optional[Conversation] = conversation
        # Memoized on-call decision prompt (None = not loaded yet;
        # module constant ``ONCALL_PROMPT`` is the fallback).
        self._oncall_prompt_text: Optional[str] = None
        self.runner = runner
        self.base_dir = base_dir.resolve()
        self.store = store
        self.claims = CheckoutClaims(store=store, bus=bus)
        self.plans_dir = (
            base_dir / agent_cfg.get("plans_dir", "docs/plans")
        ).resolve()
        self.plan_queue = PlanQueue(
            runner,
            store=store,
            bus=bus,
            claims=self.claims,
            publisher=self._queue_commit_publish,
            plans_dir=self.plans_dir,
        )
        # The runner fires it at session create (and for adopted live
        # sessions at boot) — the moment a checkout changes hands.
        self.runner.on_start = self.notify_started
        # A follow-up message woke a terminal session — an entry the
        # interrupt failed goes back to dispatched.
        self.runner.on_resume = self.notify_resumed
        # A purged session takes its plan draft with it — the
        # agent→plan cascade lives in PlansMixin.
        self.runner.on_purge = self._on_agent_purged
        # Guards the context map and the current pointer — never held
        # for a whole turn (turns hold their ConvContext.turn_lock).
        self._lock = threading.RLock()
        self._agent_proto: Optional[AgentChat] = None
        # Template for new conversations' agent chats: the latest
        # current one (same sidecar client/settings).
        self._agent_base: Optional[AgentChat] = None
        self._agent_client = None
        # Current conversation + every open one by canonical ref.
        self._ctx: Optional[ConvContext] = None
        self._contexts: "dict[str, ConvContext]" = {}
        # The conversation a turn/tool on this thread acts on.
        self._tls = threading.local()
        self._last_turn_interrupted = False
        self._interrupted: "dict[str, bool]" = {}
        # Bumps on every successful new/resume — clients order
        # snapshots by it and detect missed switches (event-bus.md).
        self._conversation_version = 0
        # Set by the server: run an automated turn ``(text, source)``
        # through its speaker selection (dispatch notes).
        self.on_automated_turn: Optional[Callable[[str, str], None]] = None
        # Set by the server: publish messages the agent wrote between
        # turns ``(texts, ref)`` as an automated turn of source "agent"
        # (already written, so no secretary call).
        self.on_spontaneous: Optional[Callable[..., None]] = None
        # Set by the server: run a dequeued prompt
        # ``(text, source, turn_id, source_kind, ref, extra)`` through
        # its speaker selection. None -> plain ``respond``.
        self.on_queued_turn: Optional[Callable[..., None]] = None
        # Set by the server: the current conversation changed to
        # ``ref`` (open automated turns are re-targeted to a client
        # focused on their conversation).
        self.on_switch: Optional[Callable[[str], None]] = None
        # Set by the server: a stamped client key -> its pinned focus
        # ref, or None (coupled / unknown). The new/resume_conversation
        # tools read it to keep a decoupled requester's switch off the
        # global conversation (docs/reference/event-bus.md §11).
        self.client_focus: Optional[Callable[[str], Optional[str]]] = None
        # ``__WAIT_ON__`` wake conditions by conversation ref — in
        # memory only: they survive until fired or a restart.
        self._waits: "dict[str, list[dict]]" = {}
        self._waits_lock = threading.Lock()
        self._resume_latest = bool(sessions_cfg.get("resume_latest", True))
        self.store.on_title_changed = self._on_title_changed
        self.store.on_archived_changed = self._on_archived_changed
        self.store.on_organize_changed = self._on_organize_changed
        # Reply language detection (``tts.language_detection``) — the
        # ``lang`` stamped on reply bus events; hot-reloadable.
        self._lang_detect = LanguageDetector(
            (cfg.get("tts") or {}).get("language_detection")
        )

        sec_cfg = agent_cfg.get("secretary") or {}
        backend = (backend or config_backend(cfg)).lower()
        if backend not in BACKENDS:
            raise ValueError(
                f"unknown secretary backend {backend!r} (expected one "
                f"of {', '.join(BACKENDS)})"
            )
        self._backend = backend
        # Defaults for conversations that didn't pick their own agent/
        # model (agent.secretary.agent/model, hot-reloadable). None on
        # the testing backends.
        self._agent_kind: Optional[str] = None
        self._agent_model: Optional[str] = None
        self._mode_conflict = self.store.check_mode(
            MODE_BY_BACKEND[backend]
        )
        if self._mode_conflict is not None:
            logger.error(
                "store mode conflict: %s",
                ModeConflictError(self._mode_conflict),
            )

        sec_url = (
            os.environ.get("BLUEBUTTON_SECAGENT_URL")
            or sec_cfg.get("url")
            or (
                secagent_container_url()
                if in_container()
                else "http://127.0.0.1:8771"
            )
        )
        env_name = os.environ.get("BLUEDIRECTOR_ENV", "dev")
        self._agent_client = BlueClient(
            sec_url,
            token=keeper.peer_token(env_name, "blue-agent-secretary"),
        )
        self._agent_kind = sec_cfg.get("agent") or "devin"
        self._agent_model = sec_cfg.get("model") or None
        permission = sec_cfg.get("permission") or {"mode": "bypass"}
        self._agent_proto = AgentChat(
            self._agent_client,
            self.base_dir,
            agent=self._agent_kind,
            model=self._agent_model,
            permission=permission,
            name=sec_cfg.get("name", "secretary"),
            poll_s=float(sec_cfg.get("poll_s", 0.5)),
            timeout_s=float(sec_cfg.get("timeout_s", 600)),
        )
        logger.info(
            "secretary backend: blue-agent (%s, default agent=%s, model=%s)",
            sec_url,
            self._agent_kind,
            self._agent_model or "default",
        )
        self._open_session()

    # -- context plumbing ----------------------------------------------

    def _cur(self) -> Optional[ConvContext]:
        """The conversation this thread acts on: the one a running
        turn/tool bound (thread-local), else the current one."""
        return getattr(self._tls, "ctx", None) or self._ctx

    @contextmanager
    def _using(self, ctx: Optional[ConvContext]):
        """Bind ``ctx`` as this thread's acting conversation — tools,
        memory and plan dirs resolve against it. Only around code that
        does not yield (a suspended generator must not leak it)."""
        prev = getattr(self._tls, "ctx", None)
        self._tls.ctx = ctx
        try:
            yield ctx
        finally:
            self._tls.ctx = prev

    @property
    def conversation(self) -> Conversation:
        """Records of the acting conversation (see ``_cur``)."""
        ctx = self._cur()
        if ctx is not None:
            return ctx.conversation
        if self._conv_seed is None:
            self._conv_seed = Conversation()
        return self._conv_seed

    @property
    def _session(self) -> Optional[Session]:
        ctx = self._cur()
        return ctx.session if ctx is not None else None

    @property
    def _agent_chat(self) -> Optional[AgentChat]:
        ctx = self._cur()
        if ctx is not None:
            return ctx.agent_chat
        return self._agent_proto

    @property
    def _in_turn(self) -> bool:
        ctx = self._cur()
        return bool(ctx and ctx.in_turn)

    @_in_turn.setter
    def _in_turn(self, value: bool) -> None:
        ctx = self._cur()
        if ctx is not None:
            ctx.in_turn = value

    def _open_ctx(
        self,
        session: Session,
        records: "list[dict]",
        conversation: Optional[Conversation] = None,
    ) -> ConvContext:
        """Wrap an opened session: load records, build its agent chat
        (on the conversation's stored agent/model, else the config
        defaults) and register it. Under ``self._lock``."""
        conv = conversation or Conversation()
        conv.reset()
        conv.load(records)
        conv.bind(session)
        ctx = ConvContext(session, conv)
        if self._agent_proto is not None:
            choice = chat_agent_model(records) or {
                "agent": self._agent_kind,
                "model": self._agent_model,
            }
            proto = self._agent_proto
            if (
                self._conversation_version == 0
                and not self._contexts
                and (choice["agent"], choice["model"])
                == (proto.agent, proto.model)
            ):
                agent_chat = proto  # the first conversation
            else:
                agent_chat = (self._agent_base or proto).clone(
                    agent=choice["agent"], model=choice["model"]
                )
            agent_chat.on_frame = (
                lambda frame, c=ctx: self._journal_frame(frame, c)
            )
            agent_chat.conversation = ctx.ref
            agent_chat.bind(chat_blue_id(records))
            ctx.agent_chat = agent_chat
        # Ids must keep growing past what this conversation stored.
        self.bus.ids.seed(
            max(
                (
                    int(r.get("id") or 0)
                    for r in records
                    if r.get("kind") == "event"
                ),
                default=0,
            )
        )
        self._contexts[session.ref] = ctx
        return ctx

    def _ctx_for(self, ref: str) -> ConvContext:
        """The open context of ``ref``, opening it in the background if
        needed. KeyError on an unknown ref. Under ``self._lock``."""
        canonical = self.store.resolve(ref)
        if canonical is None:
            raise KeyError(f"unknown conversation {ref!r}")
        ctx = self._contexts.get(canonical)
        if ctx is None:
            session, records = self.store.open(canonical)
            ctx = self._open_ctx(session, records)
        return ctx

    def _release(self, ctx: Optional[ConvContext]) -> bool:
        """Close a background conversation nothing needs any more (not
        current, no turn, empty queue). Returns whether it closed."""
        with self._lock:
            if (
                ctx is None
                or ctx is self._ctx
                or not ctx.idle
                or self._contexts.get(ctx.ref) is not ctx
            ):
                return False
            del self._contexts[ctx.ref]
            try:
                ctx.session.close()
            except Exception:
                logger.exception("session close failed: %s", ctx.ref)
            return True

    def _switch_to(
        self,
        ctx: ConvContext,
        old: Optional[ConvContext],
        origin: Optional[str] = None,
    ) -> None:
        """Make ``ctx`` current and tell everyone. ``old`` stays open
        while a turn or queued prompts still need it. ``origin`` (the
        conversation a tool call asking for the switch ran in) rides
        ``conversation_changed`` as ``from_ref``."""
        self._ctx = ctx
        if ctx.agent_chat is not None:
            self._agent_base = ctx.agent_chat
        if old is not None and old is not ctx:
            self._release(old)
        self._conversation_version += 1
        self._announce_conversation(origin)
        cb = self.on_switch
        if cb is not None:
            try:
                cb(ctx.ref)
            except Exception:
                logger.exception("on_switch callback failed")

    def _recycle(self, old: Optional[ConvContext]) -> Optional[Conversation]:
        """Release an idle current conversation before a switch and
        hand back its Conversation object for the next one (keeps
        ``conversation`` identity stable when nothing runs). The very
        first switch uses the constructor's object."""
        if old is None:
            if not self._contexts and self._conv_seed is not None:
                return self._conv_seed
            return None
        if not old.idle:
            return None
        self._ctx = None
        if self._release(old):
            old.conversation.reset()
            return old.conversation
        self._ctx = old
        return None

    def _turn_ctx(self, conversation: Optional[str]) -> ConvContext:
        """Pin the context a turn runs in: the named conversation
        (opened in the background when needed) or the current one."""
        self._require_store()
        with self._lock:
            if conversation in (None, "", "current"):
                ctx = self._ctx
            else:
                ctx = self._ctx_for(conversation)
            if ctx is None:
                raise RuntimeError("no conversation bound")
            ctx.active += 1
            return ctx

    def _unpin(self, ctx: ConvContext) -> None:
        with self._lock:
            ctx.active -= 1
        self._release(ctx)

    def _emit(self, ctx: Optional[ConvContext], type: str, **payload):
        """Bus emit stamped with ``ctx``'s ref — never the bus's
        current one: a background turn's events belong to its own
        conversation."""
        if ctx is not None:
            payload.setdefault("ref", ctx.ref)
        return self.bus.emit(type, **payload)

    def reply_lang(self, text: str) -> dict:
        """``{"lang": <iso-639-1>}`` for a reply event's payload —
        empty while ``tts.language_detection`` is off."""
        lang = self._lang_detect.detect(text)
        return {"lang": lang} if lang else {}

    # -- public API ---------------------------------------------------

    def apply_config(self, cfg: dict) -> dict:
        """Hot-apply merged config — ``agent.secretary.agent``/``model``,
        the defaults conversations opened from now on get (bound ones
        keep the agent/model they were created with). Boot-only keys
        (backend choice, url, sessions, plans_dir) are ignored here."""
        changed = []
        if self._agent_proto is None:
            return {"changed": changed}
        sec_cfg = ((cfg.get("agent") or {}).get("secretary")) or {}
        with self._lock:
            agent = sec_cfg.get("agent") or "devin"
            if agent != self._agent_kind:
                self._agent_kind = agent
                changed.append("agent.secretary.agent")
            model = sec_cfg.get("model") or None
            if model != self._agent_model:
                self._agent_model = model
                changed.append("agent.secretary.model")
        self._lang_detect.configure(
            (cfg.get("tts") or {}).get("language_detection")
        )
        if changed:
            logger.info("config applied: %s", ", ".join(changed))
        return {"changed": changed}

    def _open_turn(
        self,
        ctx: ConvContext,
        text: str,
        source: str,
        turn_id: Optional[str],
        source_kind: str,
        mentions: Optional[list] = None,
    ) -> None:
        """Record and announce what started the turn: a user's
        ``user_message``, or an automated turn's trigger as an
        ``event_message`` (kept as a system record in the history).
        ``mentions`` are the prompt's structured file references —
        echoed on the event so clients can render the chips."""
        automated = source_kind == "automation"
        ctx.conversation.add("system" if automated else "user", source, text)
        mentions = mentions_mod.normalize_mentions(mentions)
        self._emit(
            ctx,
            "event_message" if automated else "user_message",
            source=source,
            source_kind=source_kind,
            text=text,
            **({"turn_id": turn_id} if turn_id else {}),
            **({"mentions": mentions} if mentions else {}),
        )

    def respond(
        self,
        text: str,
        source: str = "cli",
        turn_id: Optional[str] = None,
        source_kind: str = "user",
        conversation: Optional[str] = None,
        mentions: Optional[list] = None,
    ) -> str:
        """Handle one turn; returns the secretary's reply.

        ``conversation`` binds the turn to that ref (default: the
        current one) without switching to it. Turns of one
        conversation run one at a time."""
        ctx = self._turn_ctx(conversation)
        try:
            with ctx.turn_lock:
                self._open_turn(
                    ctx, text, source, turn_id, source_kind, mentions
                )
                prompt = self._turn_prompt(
                    ctx, text, source_kind, mentions
                )
                ctx.turn_meta = {
                    "source": source,
                    "source_kind": source_kind,
                    **({"turn_id": turn_id} if turn_id else {}),
                    **(
                        {"mentions": mentions_mod.normalize_mentions(mentions)}
                        if mentions
                        else {}
                    ),
                }
                try:
                    turn = self._turn(ctx, prompt)
                finally:
                    ctx.turn_meta = None
                texts, quiet = [], []
                silenced = False
                for part in turn.parts:
                    classified = self._directive(ctx, part)
                    if classified is None:
                        silenced = True
                        continue
                    texts.append(classified[0])
                    quiet.append(classified[1])
                if not texts and not silenced:
                    texts = [
                        "(interrupted)" if turn.interrupted else "(no reply)"
                    ]
                    quiet = [False]
                self._finalize(
                    texts,
                    turn_id=turn_id,
                    ctx=ctx,
                    source_kind=source_kind,
                    source=source,
                    interrupted=turn.interrupted,
                    quiet=quiet,
                )
                # Quiet messages are not the spoken reply: an all-quiet
                # turn returns "".
                return "\n\n".join(
                    t for t, q in zip(texts, quiet) if not q
                )
        finally:
            self._unpin(ctx)

    def respond_stream(
        self,
        text: str,
        source: str = "cli",
        turn_id: Optional[str] = None,
        source_kind: str = "user",
        conversation: Optional[str] = None,
        mentions: Optional[list] = None,
    ):
        """Handle one user turn; yields reply text deltas as they arrive.

        Yields ``str`` deltas; a ``{"message_end": True}`` dict marks
        the boundary between consecutive agent messages (blue-agent
        backend turns may produce several). Each message is written
        to the conversation at turn end; ``agent_message`` bus events
        fire per message as it lands (the last one, which may carry
        ``interrupted``, is emitted by ``_finalize``).

        ``conversation`` binds the turn like in ``respond``; every
        event it emits carries that conversation's ref.
        """
        ctx = self._turn_ctx(conversation)
        try:
            with ctx.turn_lock:
                yield from self._turn_stream(
                    ctx, text, source, turn_id, source_kind, mentions
                )
        finally:
            self._unpin(ctx)

    def _open_streamed_turn(
        self,
        ctx: ConvContext,
        text: str,
        source: str,
        turn_id: Optional[str],
        source_kind: str,
        mentions: Optional[list] = None,
    ) -> "tuple[str, dict]":
        """Turn bookkeeping for a streamed turn — open + prompt +
        ``ctx.turn_meta``; returns ``(prompt, extra)`` where ``extra``
        is the shared event stamp."""
        self._open_turn(ctx, text, source, turn_id, source_kind, mentions)
        prompt = self._turn_prompt(ctx, text, source_kind, mentions)
        ctx.turn_meta = {
            "source": source,
            "source_kind": source_kind,
            **({"turn_id": turn_id} if turn_id else {}),
            **(
                {"mentions": mentions_mod.normalize_mentions(mentions)}
                if mentions
                else {}
            ),
        }
        # ``extra`` stamps every turn event — the mentions live on
        # turn_meta for the user_message journal frame only.
        extra = dict(ctx.turn_meta)
        extra.pop("mentions", None)
        return prompt, extra

    def _emit_pending_message(
        self,
        ctx: ConvContext,
        pending: str,
        pending_quiet: bool,
        pending_n: int,
        extra: dict,
    ) -> None:
        """Echo the *previous* message once a new one proves it wasn't
        the turn's last — the last one's echo stays with ``_finalize``
        so it can carry ``interrupted``."""
        self._emit(
            ctx,
            "agent_message",
            text=pending,
            interrupted=False,
            n=pending_n,
            **({"quiet": True} if pending_quiet else {}),
            **self.reply_lang(pending),
            **extra,
        )

    def _stream_message(
        self, ctx: ConvContext, message: str, open_msg: "list[str]", extra: dict
    ):
        """Sentence-chunk one classified message: an ``agent_chunk``
        per delta; ``open_msg`` accumulates the deltas (the caller's
        mid-drop tail)."""
        for delta in _sentence_deltas(message):
            open_msg.append(delta)
            self._emit(
                ctx,
                "agent_chunk",
                text=delta,
                **self.reply_lang("".join(open_msg)),
                **extra,
            )
            yield delta

    def _close_streamed_turn(
        self,
        ctx: ConvContext,
        open_msg: "list[str]",
        messages: "list[str]",
        quiet: "list[bool]",
        silenced: bool,
        interrupted: bool,
        turn_id: Optional[str],
        source: str,
        source_kind: str,
        emitted: int,
    ) -> None:
        """Streamed-turn teardown — persist even if the consumer drops
        mid-stream: the mid-delta tail joins ``messages`` already
        classified, blanks fall out, and ``_finalize`` stores +
        echoes what's left."""
        ctx.turn_meta = None
        tail = "".join(open_msg)
        if tail.strip():
            # A message cut off mid-delta: already classified.
            messages.append(tail)
            quiet.append(False)
        kept = [
            (m.strip(), q) for m, q in zip(messages, quiet) if m.strip()
        ]
        if not kept and not silenced:
            kept = [("(interrupted)" if interrupted else "(no reply)", False)]
        self._finalize(
            [m for m, _ in kept],
            turn_id=turn_id,
            ctx=ctx,
            source=source,
            source_kind=source_kind,
            interrupted=interrupted,
            emitted=emitted,
            quiet=[q for _, q in kept],
        )

    def _turn_stream(
        self,
        ctx: ConvContext,
        text: str,
        source: str,
        turn_id: Optional[str],
        source_kind: str,
        mentions: Optional[list] = None,
    ):
        prompt, extra = self._open_streamed_turn(
            ctx, text, source, turn_id, source_kind, mentions
        )
        open_msg: "list[str]" = []
        messages: "list[str]" = []
        # Parallel to ``messages``: True for a quiet message (directive
        # ``__QUIET__``/``__WAIT_ON__``) — stored + echoed, never spoken.
        quiet: "list[bool]" = []
        silenced = False  # a bare ``__QUIET__`` swallowed a message
        interrupted = False
        emitted = 0  # agent_message echoes already sent per message
        try:
            # Journal messages land mid-turn, each already
            # complete: deltas go out as they arrive and
            # `message_end` closes the bubble right away so
            # clients can speak it now — not one message late.
            # The `agent_message` echo still waits for the *next*
            # message to prove it wasn't the turn's last — the
            # last one's echo stays with _finalize so it can carry
            # `interrupted`. Quiet messages skip the live
            # chunks/`message_end`: their echo (``quiet: true``)
            # is all clients get.
            pending: Optional[str] = None
            pending_quiet = False
            pending_n = -1  # the pending message's echo ordinal
            n_messages = 0  # messages that will get an echo (non-blank)
            stream = self._agent_chat_stream(ctx, prompt)
            while True:
                try:
                    message = next(stream)
                except StopIteration as done:
                    turn = done.value
                    interrupted = turn.interrupted
                    break
                classified = self._directive(ctx, message)
                if classified is None:
                    silenced = True
                    continue
                message, is_quiet = classified
                if pending is not None and pending.strip():
                    self._emit_pending_message(
                        ctx, pending, pending_quiet, pending_n, extra
                    )
                    emitted += 1  # echoes count only non-blank texts, like _finalize's index
                pending = message
                pending_quiet = is_quiet
                if is_quiet:
                    messages.append(message)
                    quiet.append(True)
                    pending_n = n_messages
                    n_messages += 1
                    continue
                yield from self._stream_message(ctx, message, open_msg, extra)
                messages.append("".join(open_msg))
                quiet.append(False)
                open_msg.clear()
                if messages[-1].strip():
                    pending_n = n_messages
                    n_messages += 1
                else:
                    pending_n = -1
                # Live-only boundary: the stored `agent_message`
                # echo of this message (same `turn_id` + `n`) may
                # lag until the next message or the turn's end.
                self._emit(
                    ctx,
                    "message_end",
                    text=messages[-1],
                    n=pending_n,
                    **self.reply_lang(messages[-1]),
                    **extra,
                )
                yield {"message_end": True}
        finally:
            self._close_streamed_turn(
                ctx,
                open_msg,
                messages,
                quiet,
                silenced,
                interrupted,
                turn_id,
                source,
                source_kind,
                emitted,
            )

    def interrupt(self, conversation: Optional[str] = None) -> bool:
        """Interrupt the in-flight turn of the current conversation (or
        of ``conversation``).

        Must NOT take the turn lock — the running turn holds it and
        the sidecar call is independent. Returns False when no agent
        session is bound.
        """
        with self._lock:
            if conversation in (None, "", "current"):
                ctx = self._ctx
            else:
                canonical = self.store.resolve(conversation)
                ctx = self._contexts.get(canonical) if canonical else None
        if ctx is None or ctx.agent_chat is None:
            return False
        try:
            return ctx.agent_chat.interrupt()
        except Exception:
            logger.exception("secretary interrupt failed")
            return False

    @property
    def last_turn_interrupted(self) -> bool:
        """Whether the most recently finalized turn ended on a user
        interrupt. Turns may now run concurrently in different
        conversations — prefer ``turn_interrupted(turn_id)``."""
        return self._last_turn_interrupted

    def turn_interrupted(self, turn_id: Optional[str]) -> bool:
        """Whether turn ``turn_id`` ended on a user interrupt — the
        server reads it after ``respond_stream`` is exhausted (its
        ``finally`` finalizes first) to tag ``turn_end``/``done``."""
        if turn_id and turn_id in self._interrupted:
            return self._interrupted[turn_id]
        return self._last_turn_interrupted

    # -- message directives (__QUIET__ / __WAIT_ON__) -------------------

    def _directive(
        self, ctx: Optional[ConvContext], text: str
    ) -> "Optional[tuple[str, bool]]":
        """Classify one agent message (``directives.classify``):
        ``None`` for the bare ``__QUIET__`` sentinel (swallow it),
        else ``(text, quiet)``. A ``__WAIT_ON__`` registers its wake
        condition here — or, when malformed, queues a system note so
        the agent fixes it instead of waiting on nothing."""
        d = directives.classify(text)
        if d.kind == directives.DROP:
            return None
        if d.kind == directives.WAIT:
            ref = ctx.ref if ctx is not None else None
            error = d.error
            if error is None:
                error = self.register_wait(ref, d.wait)
            if error is not None:
                logger.info("__WAIT_ON__ refused (%s): %s", ref, error)
                self._inject_note(
                    ref,
                    "[System note: __WAIT_ON__ registration failed: "
                    f"{error}. Fix the directive and send it again, or "
                    "tell the user.]",
                )
        return d.text, d.quiet

    def _inject_note(self, ref: Optional[str], note: str) -> None:
        """Queue an automated ``[System note: …]`` turn in conversation
        ``ref`` — it runs after whatever turn is in flight there. A
        None ``ref`` binds the acting conversation (a scoped tool
        call's) before falling back to the current one."""
        if ref is None:
            cur = self._cur()
            ref = cur.ref if cur is not None else None
        try:
            self.submit(
                note, "task", source_kind="automation", conversation=ref
            )
        except Exception:
            logger.exception("system note injection failed (%s)", ref)

    # -- per-conversation prompt queue ---------------------------------

    def submit(
        self,
        text: str,
        source: str = "cli",
        turn_id: Optional[str] = None,
        source_kind: str = "user",
        conversation: Optional[str] = None,
        extra: Optional[dict] = None,
    ) -> dict:
        """Send a prompt to a conversation (default: the current one)
        without switching to it.

        Every conversation has its own FIFO: a free conversation runs
        the prompt right away; a busy one (turn running, or prompts
        already waiting) queues it — ``turn_queued`` goes out — and it
        runs when the conversation frees up. The whole waiting batch
        drains as one turn: the queued texts are joined in order into
        a single prompt (``_run_queued``). The queue is persisted in
        the store's index so it survives a restart.
        ``extra`` rides along to ``on_queued_turn`` (e.g. the
        submitter). KeyError on an unknown conversation."""
        self._require_store()
        turn_id = turn_id or uuid.uuid4().hex[:8]
        with self._lock:
            if conversation in (None, "", "current"):
                ctx = self._ctx
            else:
                ctx = self._ctx_for(conversation)
            if ctx is None:
                raise RuntimeError("no conversation bound")
            queued = ctx.busy
            item = {
                "turn_id": turn_id,
                "text": text,
                "source": source,
                "source_kind": source_kind,
                "queued_at": now_ms(),
                **({"extra": dict(extra)} if extra else {}),
            }
            ctx.queue.append(item)
            self._persist_queue(ctx)
            position = len(ctx.queue)
            if queued:
                queued_mentions = (extra or {}).get("mentions")
                self.bus.emit(
                    "turn_queued",
                    ref=ctx.ref,
                    turn_id=turn_id,
                    text=text,
                    source=source,
                    source_kind=source_kind,
                    position=position,
                    **(
                        {"mentions": queued_mentions}
                        if queued_mentions
                        else {}
                    ),
                )
            start = not ctx.draining
            if start:
                ctx.draining = True
        if start:
            threading.Thread(
                target=self._drain_queue, args=(ctx,), daemon=True
            ).start()
        return {
            "ref": ctx.ref,
            "turn_id": turn_id,
            "queued": queued,
            "position": position if queued else 0,
        }

    def drop_queued(
        self, turn_id: str, conversation: Optional[str] = None
    ) -> Optional[str]:
        """Take a waiting prompt out of a conversation's queue (default:
        the current one) — the user changed their mind. Persists the
        shorter queue and emits ``turn_unqueued``; returns the ref it
        left, or None when it is not waiting there.

        Races with ``_drain_queue`` resolve on ``self._lock``: a prompt
        already popped by the drainer has started (its
        ``speech_assign``/``user_message`` follow) and dropping it is a
        no-op returning None — interrupt the turn instead."""
        with self._lock:
            if conversation in (None, "", "current"):
                ctx = self._ctx
            else:
                canonical = self.store.resolve(conversation) if self.store else None
                # A conversation with prompts waiting is always open
                # (busy contexts are never released).
                ctx = self._contexts.get(canonical) if canonical else None
            if ctx is None:
                return None
            idx = next(
                (
                    i
                    for i, item in enumerate(ctx.queue)
                    if item.get("turn_id") == turn_id
                ),
                None,
            )
            if idx is None:
                return None
            item = ctx.queue.pop(idx)
            self._persist_queue(ctx)
            self.bus.emit(
                "turn_unqueued",
                ref=ctx.ref,
                turn_id=turn_id,
                source=item.get("source"),
                source_kind=item.get("source_kind"),
            )
            return ctx.ref

    def _persist_queue(self, ctx: ConvContext) -> None:
        try:
            self.store.save_queue(ctx.ref, ctx.queue)
        except Exception:
            logger.exception("queue persist failed: %s", ctx.ref)

    def _drain_queue(self, ctx: ConvContext) -> None:
        """Run a conversation's queued prompts — the whole waiting
        batch drains as one turn per iteration (each waits on the
        conversation's turn lock) — then release it."""
        while True:
            with self._lock:
                if not ctx.queue:
                    ctx.draining = False
                    break
                items = ctx.queue[:]
                ctx.queue.clear()
                self._persist_queue(ctx)
                # Busy while the runner announces the turn and before
                # respond_stream pins it — a prompt arriving now queues.
                ctx.active += 1
            try:
                self._run_queued(ctx, items)
            except Exception:
                logger.exception(
                    "queued turn %s failed", items[0].get("turn_id")
                )
            finally:
                for it in items:
                    try:
                        self._oncall_after_turn(ctx, it)
                    except Exception:
                        logger.exception(
                            "on-call verdict check failed: %s",
                            ctx.ref,
                        )
                with self._lock:
                    ctx.active -= 1
        self._release(ctx)

    def _run_queued(self, ctx: ConvContext, items: "list[dict]") -> None:
        item = items[0]
        text = item.get("text") or ""
        extra = dict(item.get("extra") or {})
        if len(items) > 1:
            # The batch drains as a single turn: the texts join in
            # FIFO order and the first prompt's identity carries the
            # turn. The folded turn_ids ride in ``extra`` so the
            # server can close them merged — they never get a turn of
            # their own; their ``stt`` fields ride too, so each folded
            # take's merged close still says which engine transcribed
            # it.
            text = "\n\n----------\n\n".join(
                i.get("text") or "" for i in items
            )
            extra["merged_turn_ids"] = [
                i.get("turn_id") for i in items[1:]
            ]
            merged_stt = {
                i["turn_id"]: i["extra"]["stt"]
                for i in items[1:]
                if i.get("turn_id") and (i.get("extra") or {}).get("stt")
            }
            if merged_stt:
                extra["merged_stt"] = merged_stt
            # File mentions ride ``extra`` too — the batch's union is
            # what the merged turn expands (first item's extra alone
            # would drop the folded prompts' references).
            merged_mentions = [
                m
                for i in items
                for m in ((i.get("extra") or {}).get("mentions") or [])
            ]
            if merged_mentions:
                extra["mentions"] = merged_mentions
        args = (
            text,
            item.get("source") or "cli",
            item.get("turn_id") or uuid.uuid4().hex[:8],
            item.get("source_kind") or "user",
        )
        runner = self.on_queued_turn
        if runner is not None:
            runner(*args, ctx.ref, extra)
        else:
            self.respond(
                args[0],
                args[1],
                turn_id=args[2],
                source_kind=args[3],
                conversation=ctx.ref,
                mentions=extra.get("mentions"),
            )

    def restore_queues(self) -> int:
        """Restart recovery: re-arm the prompt queues persisted by a
        previous run. Unknown conversations are dropped. Returns how
        many prompts were re-queued."""
        if self._mode_conflict is not None:
            return 0
        n = 0
        for ref, items in self.store.queued().items():
            with self._lock:
                try:
                    ctx = self._ctx_for(ref)
                except KeyError:
                    self.store.save_queue(ref, [])
                    continue
                known = {i.get("turn_id") for i in ctx.queue}
                fresh = [i for i in items if i.get("turn_id") not in known]
                ctx.queue.extend(fresh)
                n += len(fresh)
                start = bool(ctx.queue) and not ctx.draining
                if start:
                    ctx.draining = True
            if start:
                threading.Thread(
                    target=self._drain_queue, args=(ctx,), daemon=True
                ).start()
        if n:
            logger.info("restored %d queued prompts", n)
        return n

    def queued_snapshot(self) -> "dict[str, list[dict]]":
        """Prompts waiting per conversation ``{ref: [item, ...]}``
        (``turn_id``, ``text``, ``source``, ``source_kind``,
        ``queued_at``, ``mentions``) — the hello_ack/listing view of
        the queues; ``mentions`` is lifted out of ``extra`` so clients
        render the chips on the waiting rows."""
        def view(i: dict) -> dict:
            out = {k: v for k, v in i.items() if k != "extra"}
            mentions = (i.get("extra") or {}).get("mentions")
            if mentions:
                out["mentions"] = mentions
            return out

        with self._lock:
            return {
                ref: [view(i) for i in ctx.queue]
                for ref, ctx in self._contexts.items()
                if ctx.queue
            }

    def conversation_status(self) -> "dict[str, dict]":
        """``{ref: {"busy", "queued"}}`` for every open conversation
        with a turn running or prompts waiting."""
        with self._lock:
            return {
                ref: {"busy": ctx.active > 0, "queued": len(ctx.queue)}
                for ref, ctx in self._contexts.items()
                if ctx.busy
            }

    # -- conversations -------------------------------------------------

    def reset(self) -> None:
        """Finalize the current session and start a fresh one."""
        self.new_session()

    def new_session(
        self,
        title: Optional[str] = None,
        agent: Optional[str] = None,
        model: Optional[str] = None,
        activate: bool = True,
        origin: Optional[str] = None,
        projects: "list[str] | None" = None,
    ) -> dict:
        """Open a fresh conversation and make it current — at once,
        even mid-turn: a running turn (including the one whose tool
        asked for this) finishes in its own conversation.

        ``activate=False`` creates it without touching the current
        conversation: no switch, no ``conversation_changed`` — a
        decoupled client pins it locally (docs/reference/event-bus.md §11).
        Either way a non-stored ``conversation_created`` goes out.

        ``origin`` — the conversation a tool call asking for this ran
        in — goes out as ``from_ref`` on ``conversation_created`` and
        ``conversation_changed``, so a decoupled client pinned there
        follows the user to the new one. UI/REST paths leave it out.

        ``agent``/``model`` pick the conversation's agent session
        (blue-agent backend; default ``agent.secretary.agent``/
        ``model``). The choice is stored as a meta record right away
        and is fixed for the conversation's life — its sidecar session
        is created lazily on the first turn. ConversationChoiceError
        for an unknown agent, a model the agent doesn't offer, or a
        choice on a testing backend. ``projects`` files it under
        project names from record one — validated like dispatch
        ``project`` args (unknown names are rejected)."""
        self._require_store()
        choice = self._conversation_choice(agent, model)
        projects = _as_list(projects)
        self._check_project_names(projects)
        with self._lock:
            old = self._ctx
            session = self.store.create(title, projects=projects)
            records: "list[dict]" = []
            if choice is not None:
                rec = {"kind": "meta", **choice}
                session.append(rec)
                records.append(rec)
            if activate:
                ctx = self._open_ctx(session, records, self._recycle(old))
                self._switch_to(ctx, old, origin)
                self._ensure_plans_subdir()
            else:
                ctx = self._open_ctx(session, records)
                with self._using(ctx):
                    self._ensure_plans_subdir()
            logger.info(
                "session started: %s%s%s",
                session.ref,
                f" ({choice['agent']}, model={choice['model'] or 'default'})"
                if choice
                else "",
                "" if activate else " (not activated)",
            )
            out = {"ref": session.ref, "title": title}
            if choice is not None:
                out.update(choice)
            if projects:
                out["projects"] = projects
            chat = ctx.agent_chat
            extra = {"from_ref": origin} if origin else {}
            if projects:
                extra["projects"] = projects
            self.bus.emit(
                "conversation_created",
                ref=session.ref,
                title=session.title,
                agent=chat.agent if chat else None,
                model=chat.model if chat else None,
                activate=bool(activate),
                **extra,
            )
            if not activate:
                self._release(ctx)
            return out

    def _conversation_choice(
        self, agent: Optional[str], model: Optional[str]
    ) -> Optional[dict]:
        """Resolve and validate a new conversation's ``{agent, model}``
        — None on the testing backends (nothing to choose; asking for
        one is an error). A model is checked against the sidecar's
        ``GET /models`` list when it can be read; an unreadable list
        defers the check to session create (the sidecar validates
        again and its ``invalid_model`` error surfaces verbatim).
        Config defaults are not checked here."""
        agent = (agent or "").strip() or None
        model = (model or "").strip() or None
        if self._agent_proto is None:
            if agent or model:
                raise ConversationChoiceError(
                    {
                        "code": "unsupported_backend",
                        "message": "agent/model selection needs the "
                        f"blue-agent backend (running {self._backend})",
                    }
                )
            return None
        # Only what the caller asked for is validated: the config
        # defaults are the sidecar's to check at session create, and
        # boot (which opens a conversation) must not hinge on /models.
        asked_agent, asked_model = agent is not None, model is not None
        if agent is None:
            agent = self._agent_kind
            if model is None:
                model = self._agent_model
        elif agent == self._agent_kind and model is None:
            model = self._agent_model
        if asked_agent and agent not in SECRETARY_AGENTS:
            raise ConversationChoiceError(
                {
                    "code": "unknown_agent",
                    "agent": agent,
                    "valid": list(SECRETARY_AGENTS),
                    "message": f"unknown agent {agent!r} (expected one "
                    f"of {', '.join(SECRETARY_AGENTS)})",
                }
            )
        if asked_model:
            try:
                listing = self._agent_client.models(agent)
            except BlueApiError as e:
                detail = e.detail if isinstance(e.detail, dict) else {}
                raise ConversationChoiceError(
                    {
                        "code": detail.get("code") or "agent_unavailable",
                        "agent": agent,
                        "message": f"{agent} models unavailable on the "
                        f"secretary sidecar: {e.detail}",
                    }
                ) from e
            except Exception as e:
                logger.warning(
                    "secretary model list unreadable (%s) — %s/%s "
                    "checked at session create",
                    e,
                    agent,
                    model,
                )
            else:
                valid = [
                    str(m.get("value"))
                    for m in (listing or {}).get("models") or []
                    if isinstance(m, dict) and m.get("value")
                ]
                if valid and model not in valid:
                    raise ConversationChoiceError(
                        {
                            "code": "invalid_model",
                            "agent": agent,
                            "model": model,
                            "valid": valid,
                            "message": f"invalid model {model!r} for "
                            f"{agent} (expected one of {', '.join(valid)})",
                        }
                    )
        return {"agent": agent, "model": model}

    def set_conversation_choice(
        self,
        ref: Optional[str],
        agent: Optional[str] = None,
        model: Optional[str] = None,
    ) -> dict:
        """Re-pick the agent/model of a conversation whose agent
        session doesn't exist yet (``ref`` None/"current" = the current
        one) — the client's header picker on a fresh conversation.
        Once bound the choice is final: ConversationChoiceError
        (``code: session_bound``), also while a turn runs there.
        KeyError on an unknown ref."""
        self._require_store()
        choice = self._conversation_choice(agent, model)
        if choice is None:  # testing backend, nothing asked for
            raise ConversationChoiceError(
                {
                    "code": "unsupported_backend",
                    "message": "agent/model selection needs the "
                    f"blue-agent backend (running {self._backend})",
                }
            )
        with self._lock:
            if ref in (None, "", "current"):
                ctx = self._ctx
                if ctx is None:
                    raise KeyError("no conversation bound")
            else:
                ctx = self._ctx_for(ref)
            old = ctx.agent_chat
            if old.blue_id or ctx.active or ctx.in_turn:
                if ctx is not self._ctx:
                    self._release(ctx)
                raise ConversationChoiceError(
                    {
                        "code": "session_bound",
                        "agent": old.agent,
                        "model": old.model,
                        "message": f"{ctx.ref} already runs on "
                        f"{old.agent} — start a new conversation to "
                        "use another agent/model",
                    }
                )
            if (old.agent, old.model) != (choice["agent"], choice["model"]):
                chat = old.clone(agent=choice["agent"], model=choice["model"])
                chat.on_frame = old.on_frame
                chat.conversation = old.conversation
                ctx.agent_chat = chat
                if self._agent_base is old:
                    self._agent_base = chat
                ctx.session.append({"kind": "meta", **choice})
                logger.info(
                    "conversation %s now on %s (model=%s)",
                    ctx.ref,
                    choice["agent"],
                    choice["model"] or "default",
                )
                if ctx is self._ctx:
                    self._announce_conversation()
                self._announce_identity(ctx)
            out = {"ref": ctx.ref, **choice}
            if ctx is not self._ctx:
                self._release(ctx)
            return out

    def secretary_models(self, agent: Optional[str] = None) -> dict:
        """The models a secretary agent offers — the sidecar's
        ``GET /models`` (``{models: [{value, name}], default, ...}``)
        plus ``agent``, the choosable ``agents`` and the configured
        defaults, for the client's new-conversation picker. Blue-agent
        backend only (ConversationChoiceError otherwise); sidecar
        errors raise BlueApiError."""
        if self._agent_client is None:
            raise ConversationChoiceError(
                {
                    "code": "unsupported_backend",
                    "message": "secretary models need the blue-agent "
                    f"backend (running {self._backend})",
                }
            )
        agent = (agent or "").strip() or self._agent_kind
        if agent not in SECRETARY_AGENTS:
            raise ConversationChoiceError(
                {
                    "code": "unknown_agent",
                    "agent": agent,
                    "valid": list(SECRETARY_AGENTS),
                    "message": f"unknown agent {agent!r}",
                }
            )
        out = dict(self._agent_client.models(agent) or {})
        out.update(
            agent=agent,
            agents=list(SECRETARY_AGENTS),
            default_agent=self._agent_kind,
            default_model=self._agent_model,
        )
        return out

    def _check_project_names(self, names) -> None:
        """Reject project names the registry doesn't know —
        ConversationChoiceError ``unknown_project`` naming the bad
        ones plus the valid list. Every caller that files a
        conversation or a plan under a project goes through this, so
        ``projects`` can never name something ``list_projects``
        doesn't expose."""
        bad = [
            n
            for n in _as_list(names)
            if n not in (self.runner.projects.names() if self.runner else [])
        ]
        if bad:
            valid = sorted(
                self.runner.projects.names() if self.runner else []
            )
            raise ConversationChoiceError(
                {
                    "code": "unknown_project",
                    "projects": bad,
                    "valid": valid,
                    "message": (
                        f"unknown project {bad[0]!r} — valid names: "
                        + ", ".join(valid)
                    ),
                }
            )

    def organize_conversation(
        self,
        ref: str,
        projects: "list[str] | None" = None,
        tags: "list[str] | None" = None,
    ) -> dict:
        """File a conversation under project names and free-form
        tags — visual grouping in the conversations drawer, nothing
        more. Project names validate against the registry like a
        dispatch's ``project`` arg; tags pass through unchecked
        (no tag registry — nothing to validate against). Only the
        provided fields change; ``[]`` clears one."""
        self._require_store()
        self._check_project_names(projects)
        canonical = self.store.organize(ref, projects=projects, tags=tags)
        entry = self.store.entry(canonical) or {}
        return {
            "ref": canonical,
            "projects": list(entry.get("projects") or []),
            "tags": list(entry.get("tags") or []),
        }

    def resume(self, ref: str, origin: Optional[str] = None) -> dict:
        """Continue a stored conversation *in place* and make it
        current — at once, even mid-turn (see ``new_session``).
        ``origin`` → ``from_ref`` on ``conversation_changed`` (a
        tool-driven resume).

        The conversation rebinds its stored agent session (and agent/
        model); new messages keep appending to the original day file.
        A conversation already open in the background (a turn running
        there) is reused as is.
        """
        self._require_store()
        with self._lock:
            canonical = self.store.resolve(ref)
            if canonical is None:
                raise KeyError(f"unknown conversation {ref!r}")
            old = self._ctx
            ctx = self._contexts.get(canonical)
            if ctx is None:
                session, records = self.store.open(canonical)
                ctx = self._open_ctx(session, records, self._recycle(old))
            self._switch_to(ctx, old, origin)
            self._ensure_plans_subdir()
            logger.info("session resumed: %s", canonical)
            return {
                "ref": canonical,
                "title": ctx.session.title,
                "records": len(ctx.session.lines),
            }

    def delete_conversation(self, ref: str, *, confirm: bool = True) -> dict:
        """Delete a stored conversation — plans and agent sessions too.

        The conversation's plans dir (``<slug>-<meta_id>``) is
        classified first: drafts never dispatched move to
        ``archive-general/<slug>/`` (the conversation's slug, no id
        suffix), content preserved; *realized* plans
        (at least one linked agent session) are deleted and every
        linked session is PURGED on the sidecar — journal, index
        entry and CLI-side state, not just detached.

        Refused (ActiveConversationError) while the conversation
        itself has a turn running or prompts queued, or while any
        linked session is still working. Purges run before local
        state is touched: a session whose CLI-side state is
        unreachable (devin acp cannot be started, ``session/delete``
        failed) is skipped — its journal + index stay registered for
        a later ``agent_delete`` retry and it is reported in
        ``sessions_skipped`` — while a busy session still aborts the
        whole delete. ``confirm=False`` runs the same classification
        and returns the summary (``confirm_required`` + counts/names)
        without executing — the destructive tool's dry-run step.

        Deleting the CURRENT conversation switches away first: resume
        the next MRU conversation (skipping stale index entries), or
        open a fresh untitled one when none is left —
        ``conversation_changed`` goes out before the file is removed.
        The answer's ``current`` (``{ref, title}``) names the
        conversation bound afterwards."""
        self._require_store()
        canonical = self.store.resolve(ref)
        if canonical is None:
            raise KeyError(f"unknown conversation {ref!r}")
        entry = self.store.entry(canonical)
        self._require_idle(canonical)
        # Classify before mutating: pending -> archive, realized ->
        # delete after purging its sessions.
        plan_dir, plan_files, pending, realized, purge = (
            self._classify_conv_plans(canonical, entry)
        )
        if not confirm:
            return {
                "confirm_required": True,
                "ref": canonical,
                "title": (entry or {}).get("title"),
                "plans_archived": [p.name for p in pending],
                "plans_deleted": [p.name for p in realized],
                "sessions_purged": sorted(purge),
            }
        purged, skipped = self._purge_linked_sessions(purge, canonical)
        out = self._remove_stored_conversation(canonical)
        archived = self._archive_pending_plans(pending, plan_dir, entry)
        removed = 0
        for p in realized:
            try:
                p.unlink()
                removed += 1
            except FileNotFoundError:
                removed += 1  # the purge cascade removed it already
            except OSError:
                logger.exception("plan delete failed: %s", p)
        if plan_dir is not None:
            try:
                plan_dir.rmdir()  # only when fully emptied
            except OSError:
                pass
        dropped = self.plan_queue.drop_for_plans(
            {
                str(p)
                for p in (
                    pp.resolve() for pp in plan_files
                )
            }
        )
        out.update(
            {
                "plans_archived": archived,
                "plans_removed": removed,
                "sessions_purged": purged,
                "sessions_skipped": skipped,
                "queue_entries_dropped": dropped,
            }
        )
        logger.info(
            "conversation deleted: %s (archived %d, removed %d, "
            "purged %d session(s))",
            canonical,
            archived,
            removed,
            len(purged),
        )
        return out

    def _require_idle(self, canonical: str) -> None:
        """Refuse the delete while the conversation itself has a turn
        running or prompts queued."""
        with self._lock:
            ctx = self._contexts.get(canonical)
            if ctx is not None and not ctx.idle:
                raise ActiveConversationError(
                    f"{canonical} has a turn running or prompts queued "
                    "— wait for it to finish before deleting it"
                )

    def _classify_conv_plans(
        self, canonical: str, entry: Optional[dict]
    ) -> "tuple[Optional[Path], list[Path], list[Path], list[Path], dict]":
        """Sort the conversation's plan files into ``pending`` (never
        dispatched → archive) and ``realized`` (linked sessions →
        delete) plus the sessions to purge — and refuse while any
        linked session is still working."""
        plan_dir = self._conv_plans_dir(canonical, entry)
        plan_files = sorted(plan_dir.glob("*.md")) if plan_dir else []
        by_name = self._plan_sessions_index()
        pending: list[Path] = []
        realized: list[Path] = []
        purge: "dict[str, dict]" = {}
        for p in plan_files:
            linked = self._plan_sessions_for(p, by_name)
            if linked:
                realized.append(p)
                for s in linked:
                    if s.get("blue_id"):
                        purge[s["blue_id"]] = s
            else:
                pending.append(p)
        busy = sorted(
            bid
            for bid, s in purge.items()
            if s.get("live")
            or s.get("state") in ("running", "waiting_permission")
        )
        if busy:
            raise ActiveConversationError(
                f"{canonical} has agent sessions still working "
                f"({', '.join(busy)}) — interrupt them before "
                "deleting it"
            )
        return plan_dir, plan_files, pending, realized, purge

    def _purge_linked_sessions(
        self, purge: "dict[str, dict]", canonical: str
    ) -> "tuple[list[str], dict[str, str]]":
        """Purge each linked session on the sidecar BEFORE anything
        local is touched. A session whose CLI-side state is
        unreachable (devin acp cannot be started / session/delete
        failed) is SKIPPED: its journal + index stay registered so
        ``agent_delete`` can retry once the process is up, and the
        rest of the delete proceeds. Any other failure (a turn that
        started since the busy check, an unknown session) aborts
        with everything intact. Returns ``(purged, skipped)``."""
        purged: list[str] = []
        skipped: dict[str, str] = {}
        for blue_id in sorted(purge):
            try:
                self.runner.purge_session(blue_id)
                purged.append(blue_id)
            except PurgeUnavailableError as e:
                logger.warning(
                    "session purge skipped %s: %s", blue_id, e
                )
                skipped[blue_id] = str(e)
            except Exception as e:
                raise ActiveConversationError(
                    f"session purge failed for {blue_id}: {e} — "
                    f"{canonical} was not deleted "
                    f"({len(purged)} session(s) already purged)"
                ) from e
        return purged, skipped

    def _remove_stored_conversation(self, canonical: str) -> dict:
        """The delete's local commit — under the lock: re-check idle,
        switch away first when it's the current one, release the ctx,
        remove the store entry, emit ``conversation_deleted``."""
        with self._lock:
            ctx = self._contexts.get(canonical)
            if ctx is not None and not ctx.idle:
                raise ActiveConversationError(
                    f"{canonical} has a turn running or prompts queued "
                    "— wait for it to finish before deleting it"
                )
            cur = self._ctx
            if cur is not None and cur.ref == canonical:
                self._switch_away_from(canonical)
                ctx = self._contexts.get(canonical)
            if ctx is not None and not self._release(ctx):
                raise ActiveConversationError(
                    f"{canonical} has a turn running or prompts queued "
                    "— wait for it to finish before deleting it"
                )
            out = self.store.delete(canonical)
            now = self._ctx
            out["current"] = (
                {"ref": now.ref, "title": now.session.title}
                if now is not None
                else None
            )
            # Viewers pinned to it (decoupled clients) fall back; a
            # deleted CURRENT one already sent conversation_changed.
            self.bus.emit(
                "conversation_deleted",
                ref=canonical,
                current=now.ref if now is not None else None,
            )
            return out

    def _archive_pending_plans(
        self,
        pending: "list[Path]",
        plan_dir: Optional[Path],
        entry: Optional[dict],
    ) -> int:
        """Move the never-dispatched drafts into
        ``archive-general/<slug>/`` — collision-suffixed, OSError per
        file logged not raised. Returns the count moved."""
        archived = 0
        if not pending:
            return archived
        archive_dir = (
            self.plans_dir
            / _ARCHIVE_DIR_NAME
            / self._plans_dir_slug(
                plan_dir.name if plan_dir is not None else None,
                (entry or {}).get("title"),
            )
        )
        for p in pending:
            target = archive_dir / p.name
            n = 2
            while target.exists():
                target = archive_dir / f"{p.stem}-{n}{p.suffix}"
                n += 1
            try:
                archive_dir.mkdir(parents=True, exist_ok=True)
                p.rename(target)
                archived += 1
            except OSError:
                logger.exception("plan archive failed: %s", p)
        return archived

    def _switch_away_from(self, ref: str) -> None:
        """Make the next MRU conversation other than ``ref`` current —
        or a new untitled one when none is left. Under ``self._lock``."""
        for e in self.store.recent():
            other = e.get("ref")
            if not other or other == ref:
                continue
            try:
                self.resume(other)
                return
            except KeyError:  # stale index entry — try the next
                continue
        self.new_session(None)

    @property
    def mode_conflict(self) -> Optional[dict]:
        """Store-era conflict descriptor, or None when the store
        matches the configured backend family."""
        return self._mode_conflict

    @property
    def conversation_version(self) -> int:
        """Epoch of the current conversation — bumps on every
        successful new/resume so clients can order snapshots."""
        return self._conversation_version

    def session_info(self) -> dict:
        """Identity of the current session (``ref``/``title``/``day``),
        plus the backend and bound sidecar session so the web client
        picks the right rendering mode. ``agent``/``model`` are the
        conversation's own (``model`` None = the agent's default);
        ``default_agent``/``default_model`` are what a new one gets.
        ``mode_conflict`` rides along whenever the store belongs to
        another backend era."""
        ctx = self._ctx
        agent_chat = (
            ctx.agent_chat if ctx is not None else self._agent_proto
        )
        out = {
            "backend": self._backend,
            "blue_id": agent_chat.blue_id if agent_chat else None,
            "agent": agent_chat.agent if agent_chat else None,
            "model": agent_chat.model if agent_chat else None,
            "default_agent": self._agent_kind,
            "default_model": self._agent_model,
            "conversation_version": self._conversation_version,
        }
        if self._mode_conflict is not None:
            out["mode_conflict"] = self._mode_conflict
        if ctx is None:
            return out
        s = ctx.session
        day, _, _ = s.ref.partition("#")
        out.update(
            ref=s.ref,
            title=s.title,
            day=day,
            projects=list(s.projects),
            tags=list(s.tags),
            memory=ctx.conversation.memory(),
        )
        return out

    def conversation_identity(self, ref: str) -> dict:
        """Binding fields of ANY conversation — the ``session_info``
        shape (``ref``/``title``/``day``/``backend``/``blue_id``/
        ``agent``/``model``/defaults) plus ``active`` (is it the
        server-current one). Never switches and never opens a closed
        conversation: an open one answers from its live context, a
        closed one from its stored meta records. ``conversation_version``
        rides along for shape compatibility but stays the epoch of the
        SERVER-CURRENT conversation. KeyError on an unknown ref."""
        cur = self._ctx
        if ref in (None, "", "current"):
            if cur is None:
                raise KeyError("no conversation bound")
            ref = cur.ref
        canonical = (
            ref if ref in self._contexts else self.store.resolve(ref)
        )
        if canonical is None:
            raise KeyError(f"unknown conversation {ref!r}")
        ctx = self._contexts.get(canonical)
        if ctx is not None:
            chat = ctx.agent_chat
            title = ctx.session.title
            blue_id = chat.blue_id if chat else None
            agent = chat.agent if chat else None
            model = chat.model if chat else None
            projects = list(ctx.session.projects)
            tags = list(ctx.session.tags)
        else:
            entry = self.store.entry(canonical)
            if entry is None:
                raise KeyError(f"unknown conversation {ref!r}")
            title = entry.get("title")
            blue_id = entry.get("blue_id")
            agent = entry.get("agent")
            model = entry.get("model") or None
            projects = list(entry.get("projects") or [])
            tags = list(entry.get("tags") or [])
            if self._agent_proto is not None:
                if not agent:  # pre-per-conversation-agents: defaults
                    agent, model = self._agent_kind, self._agent_model
            else:
                blue_id = agent = model = None
        day, _, _ = canonical.partition("#")
        out = {
            "ref": canonical,
            "title": title,
            "day": day,
            "backend": self._backend,
            "blue_id": blue_id,
            "agent": agent,
            "model": model,
            "default_agent": self._agent_kind,
            "default_model": self._agent_model,
            "projects": projects,
            "tags": tags,
            "active": cur is not None and cur.ref == canonical,
            "conversation_version": self._conversation_version,
        }
        if self._mode_conflict is not None:
            out["mode_conflict"] = self._mode_conflict
        return out

    def _announce_identity(self, ctx: Optional[ConvContext]) -> None:
        """``conversation_identity`` — ``ctx``'s binding (agent/model/
        blue_id) changed; viewers focused on it refresh their view."""
        if ctx is None:
            return
        chat = ctx.agent_chat
        self.bus.emit(
            "conversation_identity",
            ref=ctx.ref,
            title=ctx.session.title,
            backend=self._backend,
            blue_id=chat.blue_id if chat else None,
            agent=chat.agent if chat else None,
            model=chat.model if chat else None,
        )

    def close(self) -> None:
        """Flush/close every open session and the store."""
        with self._lock:
            for ctx in list(self._contexts.values()):
                try:
                    ctx.session.close()
                except Exception:
                    logger.exception("session close failed")
            self._contexts.clear()
            self._ctx = None
            self.bus.ref = None
            self.store.close()
            if self._agent_client is not None:
                self._agent_client.close()

    # -- internals -----------------------------------------------------

    def _require_store(self) -> None:
        """Refuse store-touching calls while the store's era stamp
        disagrees with the configured backend family."""
        if self._mode_conflict is not None:
            raise ModeConflictError(self._mode_conflict)

    def _open_session(self) -> None:
        """Boot behavior: resume latest by MRU index, else start fresh.
        A store era conflict leaves the secretary unbound instead —
        ``session_info`` reports it and mutating calls refuse."""
        if self._mode_conflict is not None:
            return
        if self._resume_latest:
            recent = self.store.recent()
            if recent:
                try:
                    self.resume(recent[0]["ref"])
                    return
                except Exception:
                    logger.exception("resume latest failed; starting fresh")
        self.new_session()

    def _store_event(self, ev: dict) -> None:
        """Bus sink: a stored-kind event joins the conversation file
        it names (``kind: "event"`` records, read back by REST) — open
        or not, current or background."""
        ref = ev.get("ref")
        if not ref:
            return
        ctx = self._contexts.get(ref)
        if ctx is not None:
            ctx.session.append({"kind": "event", **ev})
            return
        try:
            self.store.append(ref, {"kind": "event", **ev})
        except KeyError:
            pass  # deleted meanwhile

    def events(
        self,
        ref: str,
        after: Optional[int] = None,
        before: Optional[int] = None,
        limit: int = 200,
        kinds: Optional["set[str]"] = None,
    ) -> dict:
        """Stored events of conversation ``ref`` in a range — the REST
        catch-up (docs/reference/event-bus.md). ``after`` → oldest first from
        there; ``before`` (or neither) → the newest ``limit`` below it.
        Always returned oldest first, with ``has_more`` in the asked
        direction."""
        cur = self._ctx
        if ref in ("current", "") and cur is not None:
            ref = cur.ref
        ctx = self._contexts.get(ref)
        if ctx is None:
            canonical = self.store.resolve(ref)
            if canonical is None:
                raise KeyError(ref)
            ref = canonical
            ctx = self._contexts.get(ref)
        if ctx is not None:
            records = list(ctx.session.lines)
        else:
            records = self.store.read(ref)
        events = [
            {k: v for k, v in r.items() if k != "kind"}
            for r in records
            if r.get("kind") == "event"
            and (kinds is None or r.get("type") in kinds)
        ]
        events.sort(key=lambda e: int(e.get("id") or 0))
        if after is not None:
            chosen = [e for e in events if int(e["id"]) > after]
            has_more = len(chosen) > limit
            chosen = chosen[:limit]
        else:
            if before is not None:
                events = [e for e in events if int(e["id"]) < before]
            has_more = len(events) > limit
            chosen = events[-limit:] if limit else []
        return {"ref": ref, "events": chosen, "has_more": has_more}

    def _journal_frame(self, frame: dict, ctx: Optional[ConvContext] = None) -> None:
        """A journal frame of the agent session (user message, thought,
        tool call/result, message, turn end) — stored for the detailed
        view, in the conversation the agent session belongs to.

        A ``user_message`` frame of a turn that carried file mentions
        gets them stamped into its data (the chips the bubble renders);
        the field is popped off ``turn_meta`` so it never rides the
        journal event's top level."""
        ctx = ctx or self._cur()
        turn = dict((ctx.turn_meta if ctx is not None else None) or {})
        mentions = turn.pop("mentions", None)
        if frame.get("kind") == "user_message" and mentions:
            frame = {
                **frame,
                "data": {**(frame.get("data") or {}), "mentions": mentions},
            }
        self._emit(ctx, "journal", frame=frame, **turn)

    def _announce_conversation(self, origin: Optional[str] = None) -> None:
        """Point the bus at the current conversation and tell clients.
        ``origin`` → ``from_ref`` (a tool-driven switch, see
        ``new_session``)."""
        ctx = self._ctx
        self.bus.ref = ctx.ref if ctx is not None else None
        info = self.session_info()
        info.pop("memory", None)
        if origin:
            info["from_ref"] = origin
        self.bus.emit("conversation_changed", **info)

    def _turn_prompt(
        self,
        ctx: Optional[ConvContext],
        text: str,
        source_kind: str,
        mentions: Optional[list] = None,
    ) -> str:
        """The prompt the backend actually sees for a turn: the turn's
        stored text plus append-only prompt add-ons — in an
        ``oncall``-tagged conversation, the on-call decision prompt
        (automated turns only; the stored note text stays clean); the
        file-mention expansion whenever the prompt carries structured
        ``mentions``."""
        prompt = text
        if source_kind == "automation" and self._is_oncall_ctx(ctx):
            prompt = f"{text}\n\n{self._oncall_prompt()}"
        block = mentions_mod.expand_mentions(self, mentions)
        if block:
            prompt = f"{prompt}\n\n{block}"
        return prompt

    def _finalize(
        self,
        replies,
        turn_id: Optional[str] = None,
        *,
        ctx: Optional[ConvContext] = None,
        source: Optional[str] = None,
        source_kind: Optional[str] = None,
        interrupted: bool = False,
        emitted: int = 0,
        quiet: Optional["list[bool]"] = None,
    ) -> str:
        """Store the turn's reply messages in ITS conversation (``ctx``,
        not whichever is current now) and echo them on the bus.
        ``quiet`` (parallel to the replies) flags directive messages:
        their echo carries ``quiet: true`` so no speaker voices it."""
        ctx = ctx or self._cur()
        texts = [replies] if isinstance(replies, str) else list(replies)
        extra = {
            **({"turn_id": turn_id} if turn_id else {}),
            **({"source": source} if source else {}),
            **({"source_kind": source_kind} if source_kind else {}),
        }
        self._last_turn_interrupted = interrupted
        if turn_id:
            self._interrupted[turn_id] = interrupted
            while len(self._interrupted) > _INTERRUPTED_MAX:
                self._interrupted.pop(next(iter(self._interrupted)))
        conv = ctx.conversation if ctx is not None else self.conversation
        for i, t in enumerate(texts):
            conv.add("agent", "agent", t)
            # `emitted` leading texts already echoed mid-turn
            # (respond_stream's live path) — skip their re-emit.
            # `interrupted` rides only on the last emit — earlier
            # messages completed; the last is the partial reply.
            if i < emitted:
                continue
            self._emit(
                ctx,
                "agent_message",
                text=t,
                interrupted=interrupted and i == len(texts) - 1,
                n=i,
                **({"quiet": True} if quiet and i < len(quiet) and quiet[i] else {}),
                **self.reply_lang(t),
                **extra,
            )
        return "\n\n".join(texts)

    def _turn(self, ctx: ConvContext, text: str) -> AgentTurn:
        """AgentTurn.parts — one entry per assistant message."""
        return self._agent_chat_turn(ctx, text)

    def _agent_chat_turn(self, ctx: ConvContext, text: str) -> AgentTurn:
        """Buffered drain of ``_agent_chat_stream`` for callers that
        only need the finished turn."""
        stream = self._agent_chat_stream(ctx, text)
        while True:
            try:
                next(stream)
            except StopIteration as done:
                return done.value

    def _agent_chat_stream(self, ctx: ConvContext, text: str):
        """One agent turn as a generator: yields each journal
        ``message`` as it lands; the :class:`AgentTurn` is the return
        value.

        The caller holds the conversation's turn lock — never
        ``self._lock``: the model's tool calls return over REST
        ``/tools/*`` on FastAPI threads, and session-switch tools take
        ``self._lock``."""
        agent_chat = ctx.agent_chat
        ctx.in_turn = True
        before = agent_chat.blue_id
        try:
            # Whatever the agent wrote since the last turn ended is
            # not this turn's reply: it goes out as its own turn.
            # Its journal frames are the agent's, not this turn's.
            turn_meta = ctx.turn_meta
            ctx.turn_meta = {
                "source": "agent",
                "source_kind": "automation",
            }
            try:
                spontaneous = agent_chat.pending_messages()
            finally:
                ctx.turn_meta = turn_meta
            if spontaneous:
                kept = []
                for t in spontaneous:
                    classified = self._directive(ctx, t)
                    if classified is None:  # bare __QUIET__
                        continue
                    ctx.conversation.add("agent", "agent", classified[0])
                    kept.append(classified)
                if kept and self.on_spontaneous is not None:
                    # Directive-classified ``(text, quiet)`` pairs —
                    # the server emits them without re-classifying.
                    self.on_spontaneous(kept, ctx.ref)
            if before is None:
                # A fresh agent session knows nothing about a
                # conversation that already has records — hand it
                # a condensed transcript once, inside its first
                # user message.
                text = self._agent_chat_primer(ctx) + text
            turn = yield from agent_chat.send_stream(text)
        finally:
            ctx.in_turn = False
        if agent_chat.blue_id != before:
            self._record_agent_blue_id(ctx)
        return turn

    def _agent_chat_primer(self, ctx: Optional[ConvContext] = None) -> str:
        """One-shot transcript prefix for a fresh agent session bound
        to a conversation that already has records (e.g. its bound
        session was purged)."""
        ctx = ctx or self._cur()
        conv = ctx.conversation if ctx is not None else self.conversation
        msgs = [
            m
            for m in conv.history()
            if m.get("kind") == "msg"
            and m.get("role") in ("user", "agent")
        ]
        if not msgs:
            return ""
        header = "this conversation continues an earlier session"
        fork = self._forked_from_meta(ctx)
        if fork is not None:
            # A forked/quoted seed — name the source (title, ref) and
            # its plans so the fresh session can look the rest up via
            # the conversation tools.
            header += (
                f" — forked from “{fork.get('title') or fork.get('ref')}”"
            )
            if fork.get("ref"):
                header += f" ({fork['ref']})"
            if fork.get("mode") == "quote":
                header += (
                    f" as an extract of {fork.get('messages') or 0} "
                    "message(s)"
                )
            plans = [str(p) for p in (fork.get("plans") or []) if p]
            if plans:
                header += f"; source plans: {', '.join(plans)}"
        tail = [
            f"{m['role']}: {str(m.get('text') or '')[:300]}"
            for m in msgs[-30:]
        ]
        lines = [
            f"[System note: {header}. Prior transcript:",
            *tail,
            "End of transcript. Reply only to what follows.]",
            "",
        ]
        return "\n".join(lines)

    def _record_agent_blue_id(self, ctx: Optional[ConvContext] = None) -> None:
        """Persist the conversation→agent-session mapping as a meta
        record so resume rebinds the same sidecar session."""
        ctx = ctx or self._cur()
        if ctx is None or ctx.agent_chat is None:
            return
        chat = ctx.agent_chat
        if not chat.blue_id:
            return
        ctx.session.append(
            {
                "kind": "meta",
                "blue_id": chat.blue_id,
                "agent": chat.agent,
                "model": chat.model,
            }
        )
        self._announce_identity(ctx)
