"""The ``/stream`` transcription worker — whisper scheduling.

Whisper runs on a dedicated thread: a transcription pass costs ~a
second on the model, so doing it inline would make VAD segmentation —
and ``lag_ms`` — fall behind live audio. Finals go through the FIFO in
order (they're the durable transcript); partials are latest-wins — a
superseded or already-closed partial is dropped instead of
transcribing stale audio, so finals never queue behind it. Each
final's text joins the base prompt as whisper's ``initial_prompt``
for the next pass (cross-utterance context).
"""

import logging
import queue
import threading
import time
from typing import Optional

from ..config import SAMPLE_RATE

logger = logging.getLogger(__name__)


def lag_ms(arrival: float) -> int:
    """Wall time since the triggering audio reached the service —
    how far behind live speech the transcript is."""
    return round((time.perf_counter() - arrival) * 1000)


class TranscriptionWorker:
    """Drains a session's transcription jobs on one thread.

    Job tuple: ``(kind, utt_no, gen, arrival, reason, audio, meta)``
    with ``kind`` in ``partial``/``final`` (``stop`` ends the loop);
    ``meta`` is the segmenter's frozen snapshot — it carries
    ``queued_at`` so the annotations' ``queue_ms`` measures how long
    the job waited behind other passes. ``emit`` is invoked with
    JSON-able event dicts — callers must make it thread-safe.
    """

    def __init__(
        self,
        engine,
        cfg,
        *,
        language: Optional[str],
        prompt: Optional[str],
        annotator,
        emit,
        sample_rate: int = SAMPLE_RATE,
    ) -> None:
        self._engine = engine
        self._cfg = cfg
        self._language = language
        self._prompt = prompt
        self._annotator = annotator
        self._emit = emit
        self._sr = sample_rate
        self._work_q: "queue.Queue" = queue.Queue()
        self._partial_gen = 0
        self._partial_pending = 0
        self._closed_utts: "set[int]" = set()
        self._finals_tail = ""
        self._last_partial = ""
        self._thread = threading.Thread(
            target=self._loop, name="stt-stream-xc", daemon=True
        )
        self._thread.start()

    def partials_idle(self) -> bool:
        """The segmenter's partial gate — no partial job in flight."""
        return self._partial_pending == 0

    def submit_partial(
        self,
        utt_no: int,
        arrival: float,
        audio,
        meta: dict,
    ) -> None:
        """Queue a rolling re-transcription — the gen bump makes any
        older queued partial stale."""
        self._partial_gen += 1
        self._partial_pending += 1
        self._work_q.put((
            "partial", utt_no, self._partial_gen, arrival, "",
            audio, meta,
        ))

    def submit_final(
        self,
        utt_no: int,
        arrival: float,
        reason: str,
        audio,
        meta: dict,
    ) -> None:
        """Close the utterance and queue its final pass — a queued
        partial for it loses (latest-wins on closed utterances)."""
        self._closed_utts.add(utt_no)
        self._last_partial = ""
        self._work_q.put((
            "final", utt_no, 0, arrival, reason, audio, meta,
        ))

    def stop(self) -> None:
        """Drain in order, then end the worker thread."""
        self._work_q.put(("stop",))
        self._thread.join(timeout=60)

    def _full_prompt(self) -> Optional[str]:
        return " ".join(
            p for p in (self._prompt, self._finals_tail) if p
        ) or None

    def _loop(self) -> None:
        while True:
            job = self._work_q.get()
            if job[0] == "stop":
                return
            kind, utt_no, gen, arrival, reason, audio, meta = job
            queue_ms = round(
                (time.perf_counter() - meta["queued_at"]) * 1000
            )
            if kind == "partial":
                self._partial_pending -= 1
                if (
                    gen != self._partial_gen
                    or utt_no in self._closed_utts
                ):
                    continue
            audio_ms = round(audio.size * 1000 / self._sr)
            if kind == "final":
                self._closed_utts.discard(utt_no)
                if audio_ms < self._cfg.min_speech_ms:
                    logger.info(
                        "stream: dropped utterance %d "
                        "(%dms < min, %s)",
                        utt_no, audio_ms, reason,
                    )
                    continue
            t0 = time.perf_counter()
            try:
                result = self._engine.transcribe_result(
                    audio,
                    language=self._language,
                    prompt=self._full_prompt(),
                    word_timestamps=self._cfg.word_timestamps,
                )
                text = result["text"].strip()
            except Exception:
                logger.exception(
                    "stream: %s transcribe failed", kind
                )
                if kind == "final":
                    self._emit({
                        "type": "error",
                        "detail": "transcription failed",
                    })
                continue
            whisper_ms = round((time.perf_counter() - t0) * 1000)
            if kind == "final":
                if not text:
                    continue
                self._finals_tail = (
                    self._finals_tail + " " + text
                )[-800:]
                self._emit({
                    "type": "final", "utterance": utt_no,
                    "text": text,
                    "language": result.get("language"),
                    "audio_ms": audio_ms,
                    "whisper_ms": whisper_ms,
                    "lag_ms": lag_ms(arrival),
                    "reason": reason,
                    "annotations": self._annotator.annotate(
                        meta, audio, result, text, queue_ms
                    ),
                })
            elif text and text != self._last_partial:
                self._last_partial = text
                self._emit({
                    "type": "partial", "utterance": utt_no,
                    "text": text, "audio_ms": audio_ms,
                    "whisper_ms": whisper_ms,
                    "lag_ms": lag_ms(arrival),
                    "annotations": self._annotator.annotate(
                        meta, audio, result, text, queue_ms
                    ),
                })
