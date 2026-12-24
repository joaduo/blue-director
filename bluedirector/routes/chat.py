"""Chat + take-intake routes — ``/chat*``, ``/transcribe``."""

import asyncio
import json
import logging
import threading
import uuid
from typing import Optional

from fastapi import (
    APIRouter,
    Body,
    HTTPException,
    Query,
    Request,
)
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from ..app_state import state
from ..bus_runtime import (
    USER,
    _announce_turn,
    _drain_turn,
    _end_turn,
    _turn_interrupted,
)
from ..take_intake import stt_client_fields

logger = logging.getLogger(__name__)

router = APIRouter()


def _canonical_conversation(ref: Optional[str]) -> Optional[str]:
    """Resolve a request's ``conversation`` to its canonical ref (404
    when unknown); None/"current" means the active one."""
    if not ref or ref == "current":
        return None
    canonical = state.sessions.resolve(ref)
    if canonical is None:
        raise HTTPException(404, f"unknown conversation {ref!r}")
    return canonical


class ChatRequest(BaseModel):
    text: str
    source: str = "cli"
    turn_id: Optional[str] = None
    forget: bool = False
    # Bind the turn to this conversation (default: the current one)
    # without switching to it.
    conversation: Optional[str] = None
    # Structured file references — the web composer's mention chips
    # ({kind, project, path, line_start?, line_end?}); the turn expands
    # them into a [System note: file mentions] prompt add-on.
    mentions: Optional[list] = None


@router.post("/chat")
async def chat(req: ChatRequest):
    if not req.text.strip():
        raise HTTPException(400, "empty text")
    secretary = state.secretary
    turn_id = req.turn_id or uuid.uuid4().hex[:8]
    conversation = _canonical_conversation(req.conversation)
    kwargs = {"conversation": conversation} if conversation else {}
    if req.forget:
        # Fire and forget: announce synchronously so the caller gets
        # the resolved target, then drain on a worker thread — the
        # reply streams over the bus for whoever's subscribed.
        target = _announce_turn(turn_id, req.source, None, ref=conversation)
        threading.Thread(
            target=_drain_turn,
            args=(req.text, req.source, turn_id, USER, conversation),
            kwargs={"mentions": req.mentions},
            daemon=True,
        ).start()
        return {"turn_id": turn_id, "speech_assign": target}
    _announce_turn(turn_id, req.source, None, ref=conversation)
    error = None
    try:
        reply = await asyncio.to_thread(
            secretary.respond,
            req.text,
            req.source,
            turn_id,
            mentions=req.mentions,
            **kwargs,
        )
    except Exception as e:
        error = str(e)
        raise
    finally:
        _end_turn(turn_id, _turn_interrupted(turn_id), error)
    return {"reply": reply, "turn_id": turn_id}


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.post("/chat/stream")
async def chat_stream(req: ChatRequest):
    """SSE stream of reply deltas; the terminal event has the full
    reply plus the per-message split (``messages``). The first frame
    carries the turn's speech assignment so the requester learns it
    in-band, race-free."""
    if not req.text.strip():
        raise HTTPException(400, "empty text")
    secretary = state.secretary
    turn_id = req.turn_id or uuid.uuid4().hex[:8]
    conversation = _canonical_conversation(req.conversation)
    kwargs = {"conversation": conversation} if conversation else {}
    target = _announce_turn(turn_id, req.source, None, ref=conversation)

    def gen():
        reply = []
        open_msg = []
        messages = []
        error = None
        yield _sse({"speech_assign": target, "turn_id": turn_id})
        try:
            for delta in secretary.respond_stream(
                req.text,
                req.source,
                turn_id=turn_id,
                mentions=req.mentions,
                **kwargs,
            ):
                if isinstance(delta, dict):
                    # Control event — e.g. the boundary between
                    # consecutive agent messages of one turn.
                    if delta.get("message_end"):
                        messages.append("".join(open_msg))
                        open_msg = []
                    yield _sse(delta)
                    continue
                reply.append(delta)
                open_msg.append(delta)
                yield _sse({"delta": delta})
        except Exception as e:
            logger.exception("chat stream failed")
            error = str(e)
            yield _sse({"error": str(e)})
        messages.append("".join(open_msg))
        done = {
            "done": True,
            "reply": "".join(reply),
            "messages": [m.strip() for m in messages if m.strip()],
            "interrupted": _turn_interrupted(turn_id),
            "turn_id": turn_id,
        }
        yield _sse(done)

    def gen_guarded():
        try:
            yield from gen()
        finally:
            # Closes the turn's assignment even when the client drops
            # mid-stream (GeneratorExit lands at a yield).
            _end_turn(turn_id, _turn_interrupted(turn_id), error=None)

    return StreamingResponse(gen_guarded(), media_type="text/event-stream")


@router.post("/chat/interrupt")
def chat_interrupt(conversation: Optional[str] = None):
    """Interrupt the in-flight secretary turn of the active
    conversation (or ``?conversation=<ref>``) — no-op (False) when no
    turn/session is bound or the backend isn't blue-agent."""
    if conversation:
        return {
            "interrupted": state.secretary.interrupt(
                conversation=conversation
            )
        }
    return {"interrupted": state.secretary.interrupt()}


@router.post("/transcribe")
async def transcribe(
    request: Request,
    data: bytes = Body(default=b""),
    forward: int = Query(default=0),
    client_id: Optional[str] = Query(default=None),
    language: Optional[str] = Query(default=None),
    conversation: Optional[str] = Query(default=None),
    origin: Optional[str] = Query(default=None),
    prompt: Optional[str] = Query(default=None),
):
    """Audio blob → transcript. The canonical remote-mic endpoint —
    the voice satellite only forwards local-mic duties anymore.

    The director is a pure broker: the blob goes to the STT service
    VERBATIM (every ffmpeg-readable container, or raw f32le 16 kHz
    mono) — all decode lives service-side, so this host needs no
    ffmpeg. It also owns the local-vs-cloud routing: ``stt.model:
    groq`` is cloud-only, ``stt.fallback: groq`` (default) retries a
    failed/unconfigured-service take on Groq — the stack transcribes
    with no local whisper horsepower.

    ``?forward=1`` → async turn: the request carries a ``client_id``
    (a connected bus client, e.g. a browser tab's ``webclient-<id>``);
    the take passes the STT service's silence preflight, then a
    background thread transcribes and submits the transcript as a
    conversation turn — the requester sees its turn events/notices on
    the event bus by ``turn_id``. ``?conversation=<ref>`` pins the
    transcript to that conversation's queue. ``?origin=<label>`` is
    provenance metadata, persisted on the take's sidecar.

    ``?prompt=<text>`` overrides the configured whisper base prompt
    (``stt.initial_prompt`` + ``stt.vocabulary``) for this request
    only — ephemeral, nothing persisted; absent/empty keeps the
    configured prompt.

    No forward → sync path: the response body is the transcript.
    """
    takes = state.takes
    if not takes.transcriber.service_url and takes.cloud is None:
        raise HTTPException(
            503,
            "no STT engine configured — set stt.service_url (shared "
            "service) or stt.model: groq / stt.fallback: groq (cloud)",
        )
    if forward and not client_id:
        raise HTTPException(422, "forward=1 requires client_id")
    if not data:
        raise HTTPException(422, "empty audio")
    prompt = (prompt or "").strip() or None
    content_type = request.headers.get("content-type")
    take = takes.save_upload(
        content_type, data,
        client_id=client_id, forward=bool(forward),
        language=language, conversation=conversation, origin=origin,
    )
    if forward:
        try:
            report = await asyncio.to_thread(
                takes.preflight, data, content_type
            )
        except Exception as e:
            raise HTTPException(503, f"STT speech preflight failed: {e}")
        if report is not None and not report["speech_detected"]:
            if take is not None:
                take.finish(
                    (None, None, report), {"engine": "stt-service"},
                    reason="no_speech",
                )
            raise HTTPException(
                422,
                {
                    "message": "no speech detected in the uploaded "
                    "take (silence-only audio would just drop — save "
                    "the STT call)",
                    # The preflight gate only runs service-side.
                    "engine": "stt-service",
                },
            )
        turn_id = uuid.uuid4().hex[:8]
        takes.forward_take(
            data, language, client_id, turn_id,
            conversation=conversation, take=take, prompt=prompt,
            content_type=content_type,
        )
        conv = _canonical_conversation(conversation)
        ack = {
            "forwarded": True,
            "turn_id": turn_id,
        }
        if conv:
            ack["ref"] = conv
        # The server-current epoch, same stamp `turn_meta` puts on
        # live control payloads — never a per-conversation version.
        secretary = state.secretary
        version = getattr(secretary, "conversation_version", None)
        if version is not None:
            ack["conversation_version"] = version
        return JSONResponse(ack, status_code=202)
    trace: dict = {}

    def _sync_transcribe():
        return takes.transcribe_take(
            data, language=language, content_type=content_type,
            prompt=prompt,
            trace=trace,
        )

    result = await asyncio.to_thread(_sync_transcribe)
    if take is not None:
        take.finish(result, trace)
    if not result:
        raise HTTPException(
            503,
            {
                "message": "transcription service unavailable",
                # Which engines tried — engine/fallback_from/
                # primary_error when the cloud fallback ran.
                **stt_client_fields(trace),
            },
        )
    transcript, lang, report = result
    return {
        "transcript": transcript,
        "language": lang,
        "forwarded": False,
        # Which engine produced the transcript — "stt-service" or
        # "groq", plus fallback_from/primary_error when the service
        # call failed and Groq served the take.
        **stt_client_fields(trace),
        **(report or {}),
    }
