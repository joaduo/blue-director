"""Bus socket + lightweight session routes — ``/events`` (WS),
``/session``, ``/conversation/*``."""

import asyncio
import logging
from typing import Optional

from fastapi import (
    APIRouter,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
)

from ..app_state import state
from ..bus_runtime import (
    _client_key,
    _emit_presence,
    _handle_client_msg,
    _reassign_after_disconnect,
    _snapshot,
)
from ..events import now_ms

logger = logging.getLogger(__name__)

router = APIRouter()


@router.websocket("/events")
async def events(ws: WebSocket):
    await ws.accept()
    # Live events only: subscribe, then the snapshot goes out first —
    # anything emitted meanwhile is queued behind it.
    q = state.bus.subscribe()
    hello_ack = {
        "id": state.bus.ids.next(),
        "type": "hello_ack",
        **_snapshot(),
    }
    meta: "dict[str, Optional[str]]" = {
        "client": None,
        "client_id": None,
    }

    async def pump_out() -> None:
        while True:
            ev = await asyncio.to_thread(q.get)
            if ev is None:
                return  # sentinel from unsubscribe
            await ws.send_json(ev.to_dict())

    async def pump_in() -> None:
        while True:
            msg = await ws.receive_json()
            try:
                _handle_client_msg(q, meta, msg)
            except Exception:
                logger.exception("bad bus message %r", msg)

    try:
        await ws.send_json(hello_ack)
    except (WebSocketDisconnect, RuntimeError):
        state.bus.unsubscribe(q)
        return
    out_task = asyncio.ensure_future(pump_out())
    in_task = asyncio.ensure_future(pump_in())
    try:
        # First pump to end (usually pump_in on disconnect) closes
        # the link — the sibling gets cancelled in the finally.
        await asyncio.wait(
            {out_task, in_task}, return_when=asyncio.FIRST_COMPLETED
        )
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        for t in (out_task, in_task):
            t.cancel()
        q.put_nowait(None)  # wake the blocked q.get() worker
        state.bus.unsubscribe(q)
        if meta.get("client"):
            logger.info("bus bye: %s", meta.get("client_id"))
            _emit_presence()
            _reassign_after_disconnect(
                _client_key(meta) or meta.get("client_id")
            )


@router.get("/session")
def session_state():
    """Lightweight identity revalidation — the session fields of
    ``hello_ack`` (``ref``, ``title``, ``day``, ``backend``, ``blue_id``,
    ``agent``, ``conversation_version``) plus ``server_time``. A client
    that suspects it missed a ``conversation_changed`` (a stored event
    for another ``ref``, a drop, an upload) revalidates here instead of
    waiting for the next socket (docs/reference/event-bus.md)."""
    info = state.secretary.session_info()
    info.pop("memory", None)
    return {**info, "server_time": now_ms()}


@router.get("/conversation/last")
def last_conversation_message(role: str = "agent"):
    """Last message of the current conversation (default: the agent's
    last reply — a restarted voice server fetches it for /speak/repeat)."""
    conv = getattr(state.secretary, "conversation", None)
    msg = (conv or state.conversation).last_message(role)
    if msg is None:
        raise HTTPException(404, f"no {role} message yet")
    return msg.to_dict()


@router.delete("/conversation")
def reset_conversation():
    state.secretary.reset()
    return {"reset": True}
