"""Batch intake endpoints for the shared STT service.

``POST /transcribe`` and ``POST /detect-speech``: upload intake
(compressed container decode or raw f32le), the silero-VAD gate,
whisper invocation, and the ``trace`` reproduction record riding
every response. Extracted from ``stt_server.py``; app construction
lives in ``stt_app.py``.
"""

import logging
import time
from typing import Optional

import numpy as np
from fastapi import (
    APIRouter,
    Body,
    Header,
    HTTPException,
    Request,
)

from . import config
from .decode import decode_f32, needs_decode

logger = logging.getLogger(__name__)

router = APIRouter()


def _intake_audio(
    data: bytes, content_type: Optional[str]
) -> "tuple[np.ndarray, Optional[int]]":
    """An upload body → 16 kHz mono float32 + the decode cost in ms.

    The service owns ALL decode: a declared media content type or a
    container magic on an undeclared body means compressed audio —
    ffmpeg decodes it (``decode.py``); anything else is the raw f32le
    contract every internal caller already posts."""
    if not data:
        raise HTTPException(422, "empty audio")
    if needs_decode(content_type, data):
        t0 = time.perf_counter()
        audio = decode_f32(data)
        decode_ms = round((time.perf_counter() - t0) * 1000)
        if audio is None:
            raise HTTPException(
                422,
                f"could not decode uploaded audio ({len(data)} bytes)",
            )
        return audio, decode_ms
    try:
        audio = np.frombuffer(data, dtype=np.float32)
    except ValueError:
        raise HTTPException(
            422,
            "audio is neither a known container nor f32le "
            f"({len(data)} bytes)",
        )
    if not audio.size:
        raise HTTPException(422, "empty audio")
    return audio, None


@router.post("/transcribe")
def transcribe(
    request: Request,
    data: bytes = Body(default=b""),
    language: Optional[str] = None,
    prompt: Optional[str] = None,
    content_type: Optional[str] = Header(default=None),
):
    """Transcribe an audio take. Body is either the client's original
    compressed blob (any ffmpeg-readable container — webm/ogg/mp4/
    wav…, decoded service-side) or raw f32le 16 kHz mono (the format
    every voice server produces internally). ``?language=`` is an
    optional ISO hint; ``?prompt=`` is the caller-composed whisper
    prompt.

    The silero-VAD gate runs first: its report — ``speech_detected``,
    ``speech_ms``, ``total_ms``, ``segments`` — rides the response,
    and a take with no detected speech short-circuits before Whisper
    with ``text: ""``. When the gate is off or its backend can't run,
    no report keys are returned and the audio passes through.

    ``trace`` carries the reproduction record — engine, model id,
    the exact prompt + language hint, the gate's parameters and
    per-stage timing (``timing_ms.decode`` when a container was
    decoded, ``timing_ms.vad``/``timing_ms.whisper``); ``trace.intake``
    records whether the body was decoded or raw f32le."""
    state = request.app.state
    audio, decode_ms = _intake_audio(data, content_type)
    engine = state.engine
    vad_filter = state.vad_filter
    t0 = time.perf_counter()
    speech_audio, report = vad_filter.filter(audio)
    vad_ms = round((time.perf_counter() - t0) * 1000)
    engine.touch()
    trace = _trace(engine, vad_filter, language, prompt, audio, report)
    trace["intake"] = "f32le" if decode_ms is None else "decoded"
    trace["timing_ms"] = {
        **({"decode": decode_ms} if decode_ms is not None else {}),
        "vad": vad_ms,
        "whisper": None,
    }
    if report is not None and not report["speech_detected"]:
        return {"text": "", "language": None, **report, "trace": trace}
    t1 = time.perf_counter()
    try:
        text, lang = engine.transcribe(
            speech_audio, language=language, prompt=prompt
        )
    except Exception:
        logger.exception("stt service transcription failed")
        raise HTTPException(500, "transcription failed")
    trace["timing_ms"]["whisper"] = round(
        (time.perf_counter() - t1) * 1000
    )
    trace["whisper_audio_ms"] = round(
        speech_audio.size * 1000 / config.SAMPLE_RATE
    )
    return {
        "text": text, "language": lang, **(report or {}), "trace": trace,
    }


@router.post("/detect-speech")
def detect_speech(
    request: Request,
    data: bytes = Body(default=b""),
    content_type: Optional[str] = Header(default=None),
):
    """Detection-only preflight: the same silero-VAD gate
    ``/transcribe`` runs, without Whisper — a caller (the director's
    forwarded-take path) can reject silence-only takes cheaply before
    committing a turn.

    Body is the same intake as ``/transcribe``: the original
    compressed upload blob (decoded service-side) or raw f32le
    16 kHz mono. The answer is the gate's
    report — ``speech_detected``, ``speech_ms``, ``total_ms``,
    ``segments`` — plus the ``trace`` reproduction record. When the
    gate is off or its backend can't run, no report keys are returned
    (``trace.vad.ran`` is false): the take is inconclusive and the
    caller decides — the full ``/transcribe`` gate stays
    authoritative either way."""
    state = request.app.state
    audio, decode_ms = _intake_audio(data, content_type)
    engine = state.engine
    vad_filter = state.vad_filter
    t0 = time.perf_counter()
    _trimmed, report = vad_filter.filter(audio)
    vad_ms = round((time.perf_counter() - t0) * 1000)
    engine.touch()  # the shared idle clock counts gate use too
    trace = _trace(engine, vad_filter, None, None, audio, report)
    trace["intake"] = "f32le" if decode_ms is None else "decoded"
    trace["timing_ms"] = {
        **({"decode": decode_ms} if decode_ms is not None else {}),
        "vad": vad_ms,
    }
    return {**(report or {}), "trace": trace}


def _scalar(obj, name: str):
    """JSON-safe attribute read — None unless a plain scalar."""
    v = getattr(obj, name, None)
    return v if isinstance(v, (bool, int, float, str)) else None


def _trace(engine, vad_filter, language, prompt, audio, report) -> dict:
    """Everything needed to reproduce a transcription: engine + model
    id, the exact whisper prompt and language hint, the VAD gate's
    parameters and whether it ran. Rides the ``/transcribe`` response
    under ``trace`` — the voice server merges it into a saved take's
    sidecar."""
    return {
        "engine": "stt-service",
        "model": engine.model,
        "prompt": prompt or None,
        "language_hint": language or None,
        "params": {
            "language": language or None,
            "initial_prompt": prompt or None,
            **getattr(engine, "decode_params", {}),
        },
        "vad": {
            "enabled": _scalar(vad_filter, "enabled"),
            "ran": report is not None,
            **{
                k: _scalar(vad_filter, k)
                for k in (
                    "threshold", "min_speech_ms", "min_silence_ms",
                    "pad_ms", "join_fade_ms",
                )
            },
        },
        "audio_ms": round(audio.size * 1000 / config.SAMPLE_RATE),
    }
