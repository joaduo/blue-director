"""blue-agent-backed secretary chat.

The secretary agent itself is an agent CLI session (Devin or Claude)
hosted on a dedicated blue-agent sidecar (the ``secagent`` window —
a one-user ``agent_users`` block whose ``kind: secretary-home`` project
pins the session's cwd to the secretary home). Every secretary
conversation owns one ``AgentChat`` — its own agent + model, one
``send``/``send_stream`` per user turn — so conversations run in
parallel on different agents/models.

Turn model (blue-agent journal): a ``user_message`` event opens the
turn, assistant text arrives as ``message`` events, and
``turn_result``/``interrupted``/``error`` close it. ``send`` returns
an :class:`AgentTurn` — ``.parts`` holds every ``message`` text in
journal order (a turn may produce several separate utterances,
narration like "let me run…" included), ``.reply`` is the last one,
and ``.interrupted`` marks a user-stopped turn, which keeps the
partial reply instead of raising. ``send_stream`` yields each
``message`` text as the journal sees it — mid-turn, not buffered to
turn end; the sidecar's live SSE acts as a wake-up bell that cuts the
poll latency while the journal stays the only data source — and
returns the same :class:`AgentTurn`.

Resume: blue-agent ``send`` re-attaches journal sessions by
``blue_id``, so binding to a stored id continues the same agent
conversation across secretary restarts and conversation switches.
"""

import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .sidecar_client import BlueApiError, BlueClient

logger = logging.getLogger(__name__)

TERMINAL_KINDS = ("turn_result", "interrupted", "error")


class AgentChatError(Exception):
    """The sidecar turn failed or the sidecar is unreachable."""


@dataclass
class AgentTurn:
    """Outcome of one sidecar turn: the ``message`` texts collected
    while it ran and whether a user interrupt ended it."""

    parts: list[str] = field(default_factory=list)
    interrupted: bool = False

    @property
    def reply(self) -> str:
        """The turn's last message — intermediate ones are narration
        ("let me run…") that must not be spoken aloud."""
        return (self.parts[-1] if self.parts else "").strip()


class AgentChat:
    """One persistent blue-agent session behind a chat interface."""

    def __init__(
        self,
        client: BlueClient,
        home: Path,
        *,
        agent: str = "devin",
        model: Optional[str] = None,
        permission: Optional[dict] = None,
        name: str = "secretary",
        poll_s: float = 0.5,
        timeout_s: float = 600.0,
    ) -> None:
        self._client = client
        self._home = Path(home)
        self._agent = agent
        self._model = model or None
        self._permission = permission
        self._name = name
        self._poll_s = poll_s
        self._timeout_s = timeout_s
        self._blue_id: Optional[str] = None
        #: The secretary conversation ref this chat serves — set by the
        #: owner (`Secretary._open_ctx`) and forwarded at session
        #: create so the session's tool calls scope to it.
        self.conversation: Optional[str] = None
        # Journal cursor; None = unknown (the journal could not be read
        # at bind time) — never 0 for an existing session, or the next
        # turn would re-publish the whole journal as its reply.
        self._last_seq: Optional[int] = 0
        #: Called with every journal frame the chat consumes — a
        #: turn's frames (user message, thoughts, tools, ``message``s,
        #: the terminal frame) and those read between turns by
        #: ``pending_messages`` — for the live detail view.
        self.on_frame: Optional[Callable[[dict], None]] = None

    def clone(
        self, agent: Optional[str] = None, model: Optional[str] = None
    ) -> "AgentChat":
        """A fresh, unbound chat with the same sidecar settings — one
        per open conversation, so a turn running in the background
        keeps its own session while another conversation is current.
        ``agent`` overrides this chat's agent (and then the model:
        a model only means something for its agent); ``model``
        overrides the model."""
        if agent is not None and agent != self._agent:
            model_ = model
        else:
            model_ = model if model is not None else self._model
        return AgentChat(
            self._client,
            self._home,
            agent=agent or self._agent,
            model=model_,
            permission=self._permission,
            name=self._name,
            poll_s=self._poll_s,
            timeout_s=self._timeout_s,
        )

    def _emit_frame(self, ev: dict) -> None:
        if self.on_frame is None:
            return
        try:
            self.on_frame(ev)
        except Exception:
            logger.exception("journal frame callback failed")

    @property
    def blue_id(self) -> Optional[str]:
        return self._blue_id

    @property
    def agent(self) -> str:
        return self._agent

    @property
    def model(self) -> Optional[str]:
        """The model the session is created with; None = the agent's
        default."""
        return self._model

    def bind(self, blue_id: Optional[str]) -> None:
        """Point this chat at an existing session (resume) or at none
        (new conversation — a session is created lazily on send)."""
        self._blue_id = blue_id
        self._last_seq = 0
        if blue_id is None:
            return
        try:
            self._last_seq = self._journal_head(blue_id)
        except Exception as e:
            logger.warning(
                "agent session %s journal unreadable at bind (%s) — "
                "cursor unknown, re-read before the next turn",
                blue_id,
                e,
            )
            self._last_seq = None

    def _journal_head(self, blue_id: str) -> int:
        head = 0
        for ev in self._client.events(blue_id, since=0):
            head = max(head, ev.get("seq") or 0)
        return head

    def pending_messages(self) -> "list[str]":
        """Messages the agent wrote since the last turn ended (late
        replies, things it said on its own), advancing the cursor past
        them so the next turn starts clean. An unknown cursor is moved
        to the journal's end and nothing is returned: old messages are
        never re-published. Call with the turn lock held."""
        if not self._blue_id:
            return []
        if self._last_seq is None:
            try:
                self._last_seq = self._journal_head(self._blue_id)
            except Exception as e:
                raise AgentChatError(f"journal unreadable: {e}") from e
            return []
        try:
            events = self._client.events(self._blue_id, since=self._last_seq)
        except Exception as e:
            raise AgentChatError(f"events poll failed: {e}") from e
        out = []
        for ev in events:
            seq = ev.get("seq") or 0
            if seq > self._last_seq:
                self._last_seq = seq
            self._emit_frame(ev)
            data = ev.get("data") or {}
            if ev.get("kind") == "message" and str(data.get("text") or "").strip():
                out.append(str(data["text"]).strip())
        return out

    def interrupt(self) -> bool:
        """Ask the sidecar to stop the in-flight turn. Safe no-op
        (False) when no session is bound; the call itself is
        independent of the turn's journal poll."""
        if not self._blue_id:
            return False
        try:
            resp = self._client.interrupt(self._blue_id)
        except Exception as e:
            raise AgentChatError(f"interrupt failed: {e}") from e
        return bool(resp.get("interrupted", resp.get("ok", True)))

    def steps(self) -> "list[dict]":
        """History steps the bound agent session can be forked at —
        each step's ``fork_target_node_id`` feeds :meth:`fork` (a
        node id for devin, a message uuid for claude). Empty when no
        session is bound yet."""
        if not self._blue_id:
            return []
        try:
            return self._client.steps(self._blue_id)
        except Exception as e:
            raise AgentChatError(f"steps failed: {e}") from e

    def fork(self, target_node_id: "int | str | None") -> str:
        """Fork the bound agent session at a step and rebind this
        chat to the fork's sidecar session; returns the new
        ``blue_id``. Callers persist the new mapping the same way any
        ``blue_id`` binding is recorded (a ``meta`` record — see
        ``chat_blue_id``). The source session keeps its own
        ``blue_id`` untouched. None forks the full transcript
        (claude only)."""
        if not self._blue_id:
            raise AgentChatError("no agent session to fork")
        try:
            resp = self._client.fork(self._blue_id, target_node_id)
        except BlueApiError as e:
            raise AgentChatError(
                f"fork failed ({e.status_code}): {e.detail}"
            ) from e
        except Exception as e:
            raise AgentChatError(f"fork failed: {e}") from e
        new_id = resp.get("blue_id")
        if not new_id:
            raise AgentChatError(f"fork returned no blue_id: {resp}")
        logger.info(
            "agent session %s forked at node %s -> %s",
            self._blue_id,
            target_node_id,
            new_id,
        )
        self.bind(new_id)
        return new_id

    def send(self, text: str) -> AgentTurn:
        """Run one turn; returns the collected :class:`AgentTurn`
        (``.parts`` is every assistant message text in journal order,
        ``.reply`` the last, ``.interrupted`` flags a user-stopped
        turn). Buffered convenience wrapper — ``send_stream`` yields
        the same messages as they land."""
        stream = self.send_stream(text)
        while True:
            try:
                next(stream)
            except StopIteration as done:
                return done.value

    def send_stream(self, text: str):
        """Run one turn, yielding each complete assistant ``message``
        text (stripped) as the journal poll sees it; the
        :class:`AgentTurn` is the generator's return value.

        First call doubles as session creation — the sidecar requires
        a prompt at create time, so the first user text becomes it."""
        if not self._blue_id:
            try:
                resp = self._client.create_session(
                    cwd=str(self._home),
                    agent=self._agent,
                    model=self._model,
                    name=self._name,
                    permission=self._permission,
                    prompt=text,
                    conversation=self.conversation,
                )
            except BlueApiError as e:
                # Verbatim detail — e.g. invalid_model lists the
                # agent's valid values.
                raise AgentChatError(
                    f"secretary session refused ({e.status_code}): "
                    f"{e.detail}"
                ) from e
            except Exception as e:
                raise AgentChatError(
                    f"secretary sidecar unreachable or refused: {e}"
                ) from e
            self._blue_id = resp["blue_id"]
            self._last_seq = 0
            logger.info(
                "secretary %s session created: %s (model=%s)",
                self._agent,
                self._blue_id,
                self._model or "default",
            )
        else:
            if self._last_seq is None:  # unreadable at bind time
                try:
                    self._last_seq = self._journal_head(self._blue_id)
                except Exception as e:
                    raise AgentChatError(f"journal unreadable: {e}") from e
            try:
                self._client.send(self._blue_id, text)
            except BlueApiError as e:
                raise AgentChatError(
                    f"send failed ({e.status_code}): {e.detail}"
                ) from e
            except Exception as e:
                raise AgentChatError(f"send failed: {e}") from e
        return (yield from self._await_turn(self._blue_id))

    def _await_turn(self, blue_id: str) -> AgentTurn:
        parts: list[str] = []
        deadline = time.monotonic() + self._timeout_s
        # Passive wake: a daemon pump consumes the sidecar's live SSE
        # and nudges the loop into an immediate journal re-read on every
        # frame. The journal stays the only data source — the sidecar
        # persists a frame before queueing it to subscribers, so a wake
        # implies the events are already readable; a dead pump (older
        # sidecar without /stream, dropped connection) just degrades to
        # plain polling every ``poll_s``.
        wake = threading.Event()
        stop = threading.Event()
        pump = threading.Thread(
            target=self._pump_wakes,
            args=(blue_id, wake, stop),
            daemon=True,
            name=f"agentchat-wake-{blue_id}",
        )
        pump.start()
        try:
            while True:
                # Clear before the read: a frame landing mid-read sets
                # the event again and the wait below returns instantly,
                # so no wake is lost between the fetch and the sleep.
                wake.clear()
                terminal = None
                try:
                    events = self._client.events(
                        blue_id, since=self._last_seq
                    )
                except Exception as e:
                    raise AgentChatError(
                        f"events poll failed: {e}"
                    ) from e
                for ev in events:
                    seq = ev.get("seq") or 0
                    if seq > self._last_seq:
                        self._last_seq = seq
                    kind = ev.get("kind")
                    data = ev.get("data") or {}
                    # Every frame reaches the detail view — the
                    # agent's messages and the turn's end included.
                    self._emit_frame(ev)
                    if kind == "message" and data.get("text"):
                        text = str(data["text"])
                        parts.append(text)
                        stripped = text.strip()
                        if stripped:
                            yield stripped
                    elif kind in TERMINAL_KINDS:
                        terminal = (kind, data)
                if terminal is not None:
                    kind, data = terminal
                    # "interrupted" is a clean terminal — the partial
                    # reply collected so far stays the turn's result.
                    if kind == "error":
                        raise AgentChatError(
                            str(
                                data.get("message")
                                or data.get("reason")
                                or kind
                            )
                        )
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AgentChatError(
                        f"turn timed out after {self._timeout_s:g}s"
                    )
                wake.wait(timeout=min(self._poll_s, remaining))
        finally:
            stop.set()
            try:
                self._client.close_stream(blue_id)
            except Exception:
                pass
        messages = [p.strip() for p in parts if p.strip()]
        return AgentTurn(messages, interrupted=kind == "interrupted")

    def _pump_wakes(
        self, blue_id: str, wake: threading.Event, stop: threading.Event
    ) -> None:
        """Consume live SSE frames as a wake-up bell for
        ``_await_turn`` — frames are never parsed; each one just sets
        ``wake`` so the loop re-reads the journal right away."""
        try:
            for _frame in self._client.stream(blue_id):
                if stop.is_set():
                    return
                wake.set()
        except Exception:
            return


def chat_blue_id(records: list[dict]) -> Optional[str]:
    """Latest ``blue_id`` meta record in a conversation's records —
    the mapping between a secretary session and the sidecar session
    that served it (``devin_blue_id`` keys from before the rename are
    still honored)."""
    blue_id = None
    for r in records:
        if r.get("kind") != "meta":
            continue
        if r.get("blue_id") or r.get("devin_blue_id"):
            blue_id = r.get("blue_id") or r.get("devin_blue_id")
    return blue_id


def chat_agent_model(records: list[dict]) -> Optional[dict]:
    """Latest ``{agent, model}`` choice in a conversation's meta
    records (written at create and with the ``blue_id`` once the
    sidecar session exists), or None when it never chose one
    (conversations from before per-conversation agents)."""
    choice = None
    for r in records:
        if r.get("kind") == "meta" and r.get("agent"):
            choice = {"agent": r["agent"], "model": r.get("model") or None}
    return choice
