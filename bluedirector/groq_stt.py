"""Groq cloud STT — the DIRECTOR's cloud engine for uploaded takes.

Only the director's take path routes here (``TakeIntake`` in
``bluedirector.take_intake``): the shared STT service is the primary
engine, ``stt.fallback: groq`` (the default) moves a take to Groq
when the service is unconfigured or unreachable — the stack keeps
transcribing on hosts without local whisper horsepower — and
``stt.model: groq`` is cloud-only. The voice satellite never uses
this module (its mic path is service-only) and the STT service
itself stays pure whisper. Streaming has no cloud fallback — Groq
exposes no streaming API.

Needs ``GROQ_API_KEY`` in the environment (the director lifespan
exports it from PortKeeper).
"""

import logging
import tempfile
import time
from pathlib import Path
from typing import Optional

from .voice.decode import blob_extension

logger = logging.getLogger(__name__)

GROQ_MODEL = "whisper-large-v3-turbo"

#: Same shape as ``voice.stt.Transcriber``'s result. The Groq call
#: never passes the VAD gate — the report slot is always None.
Result = tuple[str, Optional[str], Optional[dict]]


class GroqStt:
    """Groq ``whisper-large-v3-turbo`` transcriptions client."""

    def __init__(self, cfg: dict) -> None:
        self.language = cfg.get("language") or None

    def transcribe_blob(
        self,
        data: bytes,
        content_type: Optional[str] = None,
        language: Optional[str] = None,
        prompt: Optional[str] = None,
        trace: Optional[dict] = None,
    ) -> "Optional[Result]":
        """Transcribe an upload blob: the container goes to Groq as a
        file — the extension (from the content type / magic) tells it
        the format; no local decode."""
        with tempfile.NamedTemporaryFile(
            suffix=blob_extension(content_type, data), delete=False
        ) as tmp:
            tmp.write(data)
            tmp_path = Path(tmp.name)
        try:
            return self.transcribe_file(
                tmp_path, language=language, prompt=prompt, trace=trace
            )
        finally:
            tmp_path.unlink(missing_ok=True)

    def transcribe_file(
        self,
        path: Path,
        language: Optional[str] = None,
        prompt: Optional[str] = None,
        trace: Optional[dict] = None,
    ) -> "Optional[Result]":
        """One Groq ``audio.transcriptions`` call. Returns the same
        ``(text, language, report)`` triple the STT service path
        yields — report None (Groq never gates)."""
        kwargs = {}
        lang = language or self.language
        if lang:
            kwargs["language"] = lang
        if prompt:
            kwargs["prompt"] = prompt
        if trace is not None:
            trace.update(
                engine="groq",
                model=GROQ_MODEL,
                prompt=prompt or None,
                language_hint=lang or None,
                params=dict(kwargs),
                vad={"ran": False},
            )
        t0 = time.perf_counter()
        try:
            from groq import Groq

            with open(path, "rb") as f:
                resp = Groq().audio.transcriptions.create(
                    file=(path.name, f), model=GROQ_MODEL, **kwargs
                )
            if trace is not None:
                trace["timing_ms"] = {
                    "groq": round((time.perf_counter() - t0) * 1000)
                }
            return (
                resp.text.strip(),
                getattr(resp, "language", None),
                None,
            )
        except Exception as e:
            logger.exception("groq STT failed")
            if trace is not None:
                trace["error"] = repr(e)
            return None


def cloud_engine(cfg: dict) -> "tuple[Optional[GroqStt], bool]":
    """Map ``stt.model``/``stt.fallback`` to the director's cloud
    routing: ``(client, is_primary)``.

    - ``model: groq`` → cloud-only takes (no local whisper needed).
    - ``fallback: groq`` (the default) → cloud on service failure or
      unconfigured ``service_url``.
    - anything else → ``(None, False)`` — service only.
    """
    if cfg.get("model") == "groq":
        return GroqStt(cfg), True
    if cfg.get("fallback", "groq") == "groq":
        return GroqStt(cfg), False
    return None, False
