"""The ``WS /stream`` transport — socket-side plumbing.

Codec selection (``?codec=`` — pcm/f32le default, or one raw Opus
packet per message decoded service-side), binary frames -> the
bounded drop-oldest intake queue, ``ready``/``error``/close handling
and session-thread teardown. ``stt_app`` registers the endpoint
and delegates each accepted socket here.
"""

import asyncio
import copy
import logging
import threading
import time
from typing import Optional

import numpy as np
from fastapi import WebSocket, WebSocketDisconnect

from ..opus import OpusStreamDecoder
from ..rt_queue import DropOldestQueue
from .session import StreamSession

logger = logging.getLogger(__name__)

#: ``/stream`` intake: incoming audio is queued in fixed-size blocks
#: so the backlog bound is in audio time (2048 samples = 128 ms @
#: 16 kHz; 16 blocks ≈ 2 s), not message count.
STREAM_AUDIO_BLOCK = 2048
STREAM_AUDIO_Q_MAX_BLOCKS = 16


async def serve_stream(
    ws: WebSocket,
    state,
    language: Optional[str] = None,
    prompt: Optional[str] = None,
    codec: Optional[str] = None,
) -> None:
    """Run one ``/stream`` connection end to end. ``state`` is the
    app's ``api.state``: ``engine``, ``stream_cfg``,
    ``stream_vad_factory`` (test seam — a callable
    ``(StreamConfig) -> vad fn``; None = the real silero
    ``VADIterator``) and ``speaker_verifier``."""
    await ws.accept()
    codec = (codec or "").strip().lower()
    decoder: "Optional[OpusStreamDecoder]" = None
    if codec in ("", "pcm", "f32le"):
        pass
    elif codec == "opus":
        try:
            decoder = OpusStreamDecoder(STREAM_AUDIO_BLOCK * 4)
        except Exception as e:
            logger.warning("stream: opus codec unavailable: %s", e)
            await ws.send_json({"type": "error", "detail": str(e)})
            await ws.close(1011)
            return
    else:
        await ws.send_json(
            {"type": "error", "detail": f"unsupported codec {codec!r}"}
        )
        await ws.close(1003)
        return
    engine = state.engine
    # Snapshot: a live PATCH /settings must not change a running
    # session's cadence mid-utterance — it applies on reconnect.
    stream_cfg = copy.copy(state.stream_cfg)
    # stream_vad_factory only exists as a test seam (None in prod).
    vad_factory = state.stream_vad_factory
    session = StreamSession(
        engine,
        stream_cfg,
        language=language,
        prompt=prompt,
        vad=(
            vad_factory(stream_cfg)
            if vad_factory
            else StreamSession._DEFAULT
        ),
        speaker=state.speaker_verifier,
    )
    await ws.send_json({"type": "ready", "model": engine.model})
    loop = asyncio.get_running_loop()
    out_q: "asyncio.Queue" = asyncio.Queue()
    # Bounded + drop-oldest + fixed-size blocks: the queue's bound is
    # in audio time (16 × 128 ms ≈ 2 s), not message count. If the
    # consumer ever falls behind, the oldest audio goes — a glitch,
    # not a permanently growing lag.
    audio_q = DropOldestQueue(STREAM_AUDIO_Q_MAX_BLOCKS)
    worker = threading.Thread(
        target=session.run,
        args=(audio_q, lambda ev: loop.call_soon_threadsafe(
            out_q.put_nowait, ev
        )),
        name="stt-stream",
        daemon=True,
    )
    worker.start()

    async def pump():
        try:
            while (ev := await out_q.get()) is not None:
                await ws.send_json(ev)
        except Exception:
            pass

    dropped = 0

    def feed(data: bytes) -> None:
        nonlocal dropped
        ts = time.perf_counter()
        if decoder is not None:
            # One Opus packet per message; decode -> the same
            # STREAM_AUDIO_BLOCK pieces the raw path queues.
            for frame in decoder.feed(data):
                _feed_f32(frame, ts)
        else:
            _feed_f32(data, ts)
        if dropped >= STREAM_AUDIO_Q_MAX_BLOCKS:
            logger.warning(
                "stream: consumer behind — dropped %d audio blocks",
                dropped,
            )
            dropped = 0

    def _feed_f32(data: bytes, ts: float) -> None:
        nonlocal dropped
        block = np.frombuffer(data, dtype=np.float32)
        for off in range(0, block.size, STREAM_AUDIO_BLOCK):
            dropped += audio_q.put((ts, block[off : off + STREAM_AUDIO_BLOCK]))

    pump_task = asyncio.create_task(pump())
    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            data = msg.get("bytes")
            if data:
                feed(data)
    except WebSocketDisconnect:
        pass
    finally:
        audio_q.put((time.perf_counter(), None))
        await asyncio.to_thread(worker.join, 30)
        out_q.put_nowait(None)
        try:
            await asyncio.wait_for(pump_task, 10)
        except Exception:
            pump_task.cancel()
