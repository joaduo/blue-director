"""BusClient — the voice server's link to the secretary event bus.

Outbound WebSocket (client → ``GET /events`` on the secretary): the
voice server is just another bus peer. It helloes as
``client:"voice"`` so it never counts as web presence, consumes
``client_presence`` + ``speech_assign`` to decide whether it should
render a turn locally (Chatterbox) or stay quiet, and publishes its
own control events (``voice.button_press``, ``voice.speak_stop``,
``voice.recording_state``) through ``{"type":"emit", ...}``.

The socket carries live events only (docs/reference/event-bus.md): no
``?since=``, nothing replayed. A control event lost while the link is
down is simply lost — they are only meaningful live anyway. Presence
and mute come from the ``hello_ack`` snapshot, then from live events.

All state here is plain dicts/ints guarded by the send lock — the
consuming threads are the FastAPI threadpool and the pipeline.

``websocket-client`` is the voice side's one third-party transport
dep — there is no stdlib WebSocket client; the rest of the voice
HTTP surface stays stdlib (``voice/agent.py``).
"""

import json
import logging
import threading
from typing import Optional

import websocket

logger = logging.getLogger(__name__)

RECONNECT_MAX_S = 10.0


class BusClient:
    """Persistent bidirectional WS to the secretary bus."""

    def __init__(self, url: str, token: "str | None" = None):
        # The secretary's access token, sent as a Bearer header on the
        # WebSocket handshake (the server's AuthGate checks it).
        self._headers = (
            {"Authorization": f"Bearer {token}"} if token else None
        )
        self.url = url  # ws://<agent>/events
        self.web_clients = 0
        self.muted = False
        #: Conversation the secretary is on (hello_ack /
        #: conversation_changed) — forwarded-take responses report it.
        self.ref: Optional[str] = None
        self.conversation_version: Optional[int] = None
        self.assignments: "dict[str, str]" = {}
        self._turn_handlers: "dict[str, callable]" = {}
        self.connected = False
        self._ws = None
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="bus-client", daemon=True
        )
        self._thread.start()

    def shutdown(self) -> None:
        self._stop.set()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    # ---------------------------------------------------------- rx
    def _run(self) -> None:
        backoff = 0.5
        while not self._stop.is_set():
            try:
                ws = websocket.create_connection(
                    self.url, timeout=15, header=self._headers
                )
            except Exception as e:
                if self.connected or backoff >= RECONNECT_MAX_S:
                    logger.warning("bus connect failed: %s", e)
                self.connected = False
                self._stop.wait(backoff)
                backoff = min(backoff * 2, RECONNECT_MAX_S)
                continue
            backoff = 0.5
            self._ws = ws
            self.connected = True
            logger.info("bus connected: %s", self.url)
            try:
                ws.send(
                    json.dumps(
                        {
                            "type": "hello",
                            "client": "voice",
                            "client_id": "voice-server",
                        }
                    )
                )
                while not self._stop.is_set():
                    self._handle(json.loads(ws.recv()))
            except Exception as e:
                if not self._stop.is_set():
                    logger.warning("bus link dropped: %s", e)
            finally:
                self.connected = False
                self._ws = None
                try:
                    ws.close()
                except Exception:
                    pass

    def _handle(self, ev: dict) -> None:
        t = ev.get("type")
        tid = str(ev.get("turn_id") or "")
        if t == "hello_ack":
            clients = ev.get("presence") or {}
            self.web_clients = int(clients.get("web") or 0)
            self.muted = bool(ev.get("muted"))
            self.ref = ev.get("ref") or None
            self.conversation_version = ev.get("conversation_version")
            # Turns already open when we (re)connected.
            self.assignments = {
                str(o["turn_id"]): str(o.get("target"))
                for o in ev.get("open_turns") or []
                if o.get("turn_id")
            }
        elif t == "conversation_changed":
            self.ref = ev.get("ref") or None
            self.conversation_version = ev.get("conversation_version")
        elif t == "client_presence":
            self.web_clients = int(ev.get("web") or 0)
        elif t == "speech_assign":
            self.assignments[tid] = str(ev.get("target"))
        elif t == "turn_end":
            self.assignments.pop(tid, None)
        elif t == "speak_mute":
            self.muted = bool(ev.get("muted"))
        # Turn events fan out to the registered handler — the
        # pipeline registers one per submitted prompt and renders
        # locally only while speaker_for() says "voice-server".
        h = self._turn_handlers.get(tid) if tid else None
        if h is not None:
            try:
                h(ev)
            except Exception:
                logger.exception("turn %s handler failed", tid)
        if t == "turn_end":
            self._turn_handlers.pop(tid, None)

    # ---------------------------------------------------------- tx
    def speaker_for(self, turn_id: str):
        """This turn's assigned renderer ('voice-server', a web
        client_id, 'none') — None until the speech_assign lands."""
        return self.assignments.get(turn_id)

    def on_turn(self, turn_id: str, handler):
        """Register a handler for one turn's bus events
        (agent_chunk / agent_message / turn_end / speech_assign).
        Auto-removed when turn_end lands; the returned callable
        unregisters early."""
        self._turn_handlers[turn_id] = handler

        def off() -> None:
            self._turn_handlers.pop(turn_id, None)

        return off

    def _send(self, msg: dict) -> bool:
        with self._send_lock:
            ws = self._ws
            if ws is None:
                return False
            try:
                ws.send(json.dumps(msg))
                return True
            except Exception:
                logger.warning("bus send failed: %s", msg.get("type"))
                return False

    def submit_prompt(
        self,
        text: str,
        turn_id: str,
        on_behalf_of: Optional[str] = None,
        conversation: Optional[str] = None,
    ) -> bool:
        """Fire-and-forget prompt — the reply comes back as bus
        events dispatched to the on_turn handler. False while the
        link is down. ``on_behalf_of`` names the bus client an HTTP
        requester is (a forwarded /transcribe upload): the turn is
        that client's — its source and its speaker. The secretary
        only honors it from voice peers. ``conversation`` pins the
        prompt to that conversation's queue (default: the current
        one)."""
        msg = {"type": "prompt", "text": text, "turn_id": turn_id}
        if on_behalf_of:
            msg["on_behalf_of"] = on_behalf_of
        if conversation:
            msg["conversation"] = conversation
        return self._send(msg)

    def emit(self, type: str, **payload) -> None:
        """Publish a voice.* event through the bus; dropped (logged)
        while the link is down — control events are ephemeral."""
        if not self._send(
            {"type": "emit", "event": {"type": type, **payload}}
        ):
            logger.info("bus down — dropped %s", type)


def ws_url(agent_url: str) -> str:
    """http(s)://host:port -> ws(s)://host:port/events"""
    base = agent_url.rstrip("/")
    base = base.replace("https://", "wss://").replace(
        "http://", "ws://"
    )
    return f"{base}/events"
