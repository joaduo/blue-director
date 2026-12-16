"""Persist uploaded takes (``/transcribe`` intake) for the STT corpus.

Director-owned since the uploaded-audio intake moved into it; the voice
satellite's own mic takes use the same directory conventions.

With ``save_recordings`` on, every take a client uploads — blueclient's
browser mic and Blue Smart alike, sync or ``?forward=1`` — is kept in
``recordings_dir`` next to the satellite's own mic takes:

- ``<stamp>.upload.<ext>`` — the raw blob as the client sent it
  (``.ogg``/``.webm``/``.mp4``/``.wav``…). The director brokers takes
  verbatim and ALL decode lives in the STT service, so the blob is the
  only audio stored — the decoded 16 kHz take is regenerated at replay
  time (corpus ``load_audio``) instead of written here;
- ``<stamp>.json`` — the sidecar: intake metadata at upload time,
  extended with the STT outcome (gate report, transcript, drop
  reason) and the ``stt`` trace (engine, model, prompt, timing) once
  transcription finishes; ``duration_ms`` lands at that point too,
  from the gate report's ``total_ms``.

The stamp is the recorder's ``%Y%m%d-%H%M%S`` plus a short random
suffix — batched uploads land within the same second.
"""

import json
import logging
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from .voice.decode import blob_extension

logger = logging.getLogger(__name__)

__all__ = ["SavedTake", "blob_extension", "save_upload"]


class SavedTake:
    """One persisted upload. ``finish()`` merges the STT outcome into
    the sidecar; write failures are logged, never raised — saving a
    take must not break its transcription."""

    def __init__(self, raw: Path, sidecar: Path, meta: dict):
        self.raw = raw
        self.sidecar = sidecar
        self.meta = meta
        self._lock = threading.Lock()

    def _write(self) -> None:
        try:
            tmp = self.sidecar.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self.meta, indent=2, ensure_ascii=False)
                + "\n"
            )
            tmp.replace(self.sidecar)
        except OSError:
            logger.exception("take sidecar write failed: %s", self.sidecar)

    def update(self, **fields) -> None:
        with self._lock:
            self.meta.update(fields)
            self._write()

    def finish(
        self,
        result,
        trace: Optional[dict] = None,
        reason: Optional[str] = None,
        turn_id: Optional[str] = None,
    ) -> None:
        """Record the STT outcome. ``result`` is the Transcriber's
        ``(text, language, report)`` or None (STT failed). ``reason``
        is the drop reason when the take never reached the agent;
        derived from the result when omitted."""
        transcript, language, report = (
            result if result else (None, None, None)
        )
        if reason is None:
            if report is not None and not report.get("speech_detected"):
                reason = "no_speech"
            elif not transcript:
                reason = "no_transcript"
        outcome: dict = {
            "transcript": transcript,
            "language": language,
            "reason": reason,
            "finished_at": datetime.now().isoformat(timespec="seconds"),
        }
        for k in ("speech_detected", "speech_ms", "total_ms", "segments"):
            outcome[k] = (report or {}).get(k)
        fields: dict = {"outcome": outcome, "stt": trace or None}
        if turn_id:
            fields["turn_id"] = turn_id
        # The decode happens in the service, so the take's duration
        # only becomes known when its verdict comes back: the gate's
        # total_ms is the decoded length (trace.audio_ms covers the
        # gate-off path).
        if "duration_ms" not in self.meta:
            duration = (report or {}).get("total_ms") or (
                (trace or {}).get("audio_ms")
            )
            if duration is not None:
                fields["duration_ms"] = duration
        self.update(**fields)


def save_upload(
    out_dir: Path,
    data: bytes,
    content_type: Optional[str] = None,
    **meta,
) -> Optional[SavedTake]:
    """Write the raw blob and the intake sidecar. ``meta`` carries the
    intake fields (``client_id``, ``origin``, ``forwarded``,
    ``language`` hint…). Returns None on write failure (logged) — the
    take still transcribes."""
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        stem = f"{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        raw = out_dir / f"{stem}.upload{blob_extension(content_type, data)}"
        sidecar = out_dir / f"{stem}.json"
        raw.write_bytes(data)
    except Exception:
        logger.exception("saving uploaded take failed (%s)", out_dir)
        return None
    take = SavedTake(
        raw,
        sidecar,
        {
            "kind": "upload",
            "received_at": now.isoformat(timespec="seconds"),
            "upload": {
                "file": raw.name,
                "bytes": len(data),
                "content_type": content_type or None,
            },
            **meta,
        },
    )
    take.update()
    logger.info("uploaded take saved -> %s", raw)
    return take
