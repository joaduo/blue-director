"""Segment ``annotations`` for ``/stream`` events.

The segmenter freezes the inputs known at segmentation time (the
``*_ms`` clock fields, pause bookkeeping, per-window VAD
probabilities) into each job's ``meta``; after whisper answers this
module completes the block — word-time conversion (clip-relative
seconds -> stream-relative ms), ``vad_conf``, pauses, ``rms``,
``wps``, language/question and the optional speaker fields, which run
on the transcription worker, never on the VAD path.
"""

import logging
import time
from typing import Optional

import numpy as np

from ..config import SAMPLE_RATE

logger = logging.getLogger(__name__)


def boundary(v, fallback: int) -> int:
    """A VAD-reported sample index — the fake backends used
    in tests return 0/None, so fall back to the cut point."""
    return int(v) if isinstance(v, (int, float)) else fallback


class SegmentAnnotator:
    """Builds a segment's full ``annotations`` dict once whisper has
    answered.

    ``speaker`` is the service's optional ``SpeakerVerifier`` — when
    wired, each transcribed segment also gets ``speaker``
    (``"me"``/``"other"``/null), ``speaker_score`` (cosine similarity
    to the reference voice) and ``speaker_threshold`` (the cutoff
    used); ``speaker_ms`` is the embedding cost (null without a
    verifier).
    """

    def __init__(
        self,
        speaker=None,
        sample_rate: int = SAMPLE_RATE,
    ) -> None:
        self._speaker = speaker
        self._sr = sample_rate

    def annotate(
        self,
        meta: dict,
        audio: "np.ndarray",
        result: dict,
        text: str,
        queue_ms: int,
    ) -> dict:
        """Full annotations for a transcribed segment: the frozen
        segmentation meta plus whisper's word timings (clip-relative
        seconds -> stream-relative ms via buf_start) and the cheap
        arithmetic on the audio window."""
        words = []
        for seg in result.get("segments") or []:
            for w in seg.get("words") or []:
                word = (w.get("word") or "").strip()
                if not word:
                    continue
                words.append({
                    "w": word,
                    "start_ms": meta["buf_start_ms"]
                                + round(float(w.get("start") or 0)
                                        * 1000),
                    "end_ms": meta["buf_start_ms"]
                              + round(float(w.get("end") or 0)
                                      * 1000),
                })
        dur_s = (meta["end_ms"] - meta["start_ms"]) / 1000
        probs = [p for p in meta["vad_probs"] if p is not None]
        flat = np.asarray(audio).reshape(-1)
        rms = (
            float(np.sqrt(np.mean(flat ** 2)))
            if flat.size else 0.0
        )
        ann = {
            "start_ms": meta["start_ms"],
            "end_ms": meta["end_ms"],
            "pause_before_ms": meta["pause_before_ms"],
            "pause_after_ms": meta["pause_after_ms"],
            "vad_conf": (
                round(sum(probs) / len(probs), 3)
                if probs else None
            ),
            "rms": round(rms, 4),
            "wps": (
                round(len(words) / dur_s, 2)
                if dur_s > 0 else None
            ),
            "lang": result.get("language"),
            "has_question_mark": "?" in text or "¿" in text,
            "words": words,
        }
        speaker_ms = None
        try:
            if self._speaker is not None:
                # Embed the VAD speech bounds, not the padded
                # buffer — the leading pad and the closing silence
                # tail only dilute the speaker signal.
                lo = max(
                    0, meta["start_ms"] - meta["buf_start_ms"]
                )
                hi = meta["end_ms"] - meta["buf_start_ms"]
                cut = audio[
                    lo * self._sr // 1000
                    : max(hi, lo + 1) * self._sr // 1000
                ]
                t_spk = time.perf_counter()
                spk = self._speaker.classify(
                    cut if cut.size else audio
                )
                speaker_ms = round(
                    (time.perf_counter() - t_spk) * 1000
                )
            else:
                spk = {}
        except Exception:
            logger.exception("stream: speaker classify failed")
            spk = {}
        ann["speaker"] = spk.get("speaker")
        ann["speaker_score"] = spk.get("speaker_score")
        ann["speaker_threshold"] = spk.get("speaker_threshold")
        # Per-stage timing next to the event's whisper_ms/lag_ms:
        # time the job waited in work_q behind other passes, and
        # the speaker-embedding cost (null: no verifier wired).
        ann["queue_ms"] = queue_ms
        ann["speaker_ms"] = speaker_ms
        return ann
