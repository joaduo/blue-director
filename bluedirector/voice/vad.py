"""VadSegmenter: energy-VAD over tapped recorder blocks.

Local-mic only (``local_mic_vad_*`` config keys): uploaded takes go
through the shared service's silero ``vad_filter_*`` gate instead —
see speech_filter.py."""

import logging
import queue
import threading
from collections import deque
from pathlib import Path
from typing import Optional

import numpy as np

from . import config

logger = logging.getLogger(__name__)


class VadSegmenter:
    """Energy-VAD: consumes tapped recorder blocks, closes speech
    segments on silence gaps, transcribes each as it finalizes.

    The queue carries int16 blocks while recording; a ``None`` sentinel
    (stream end) flushes the open segment and publishes the turn result.
    """

    PREROLL_BLOCKS = 8  # ~last blocks prepended when speech starts

    def __init__(
        self, cfg: dict, transcriber, on_turn_end
    ) -> None:
        self.gap_ms = cfg.get("local_mic_vad_silence_gap_ms", 500) or 0
        self.stop_ms = cfg.get("local_mic_vad_silence_stop_ms")
        self.threshold = float(cfg.get("local_mic_vad_rms_threshold", 500))
        self.min_speech_ms = int(cfg.get("local_mic_vad_min_speech_ms", 250))
        self.max_segment_s = float(cfg.get("local_mic_vad_max_segment_s", 30))
        self.transcriber = transcriber
        self.on_turn_end = on_turn_end
        self.enabled = bool(
            transcriber.enabled
            and cfg.get("local_mic_vad_enabled", True)
            and self.gap_ms > 0
        )
        self.tap: "queue.Queue" = queue.Queue()
        self._segments: "list[str]" = []
        self._lang: Optional[str] = None
        self._results: "queue.Queue" = queue.Queue()
        self._turn_end_requested = False
        self._worker: Optional[threading.Thread] = None

    def start_worker(self) -> None:
        if not self.enabled or self._worker is not None:
            return
        self._worker = threading.Thread(target=self._loop, daemon=True)
        self._worker.start()

    def status_snapshot(
        self,
    ) -> "tuple[int, Optional[str]]":
        """``(closed-segment count, joined partial transcript)`` for
        ``GET /recording/status`` — the transcript is None while the
        segmenter is disabled."""
        return (
            len(self._segments),
            (" ".join(self._segments) or None)
            if self.enabled
            else None,
        )

    def finish(
        self, wav_path: Path, timeout: float = 180
    ) -> "tuple[Optional[str], Optional[str]]":
        """Wait for the tail segment, return (transcript, language).

        Falls back to whole-file transcription when VAD caught nothing.
        Results arrive on a queue so each turn is paired with exactly
        one finish() call — no stale reads on fast start/stop cycles.
        """
        try:
            text, lang = self._results.get(timeout=timeout)
        except queue.Empty:
            logger.warning("vad: finish timed out; no segment results")
            text, lang = None, None
        if text is None:
            result = self.transcriber.transcribe(wav_path)
            return result[:2] if result else (None, None)
        return text, lang

    # -- consumer loop --------------------------------------------------

    def _loop(self) -> None:
        preroll: "deque[np.ndarray]" = deque(
            maxlen=self.PREROLL_BLOCKS
        )
        buf: "list[np.ndarray]" = []
        in_speech = False
        silence_ms = 0.0
        seg_speech_ms = 0.0
        seg_idx = 0
        while True:
            block = self.tap.get()
            if block is None:
                self._close_segment(
                    buf, seg_speech_ms, seg_idx, "stream end"
                )
                self._results.put(
                    (" ".join(self._segments) or None, self._lang)
                )
                buf = []
                in_speech = False
                silence_ms = seg_speech_ms = 0.0
                self._segments = []
                self._lang = None
                self._turn_end_requested = False
                continue
            flat = np.asarray(block).reshape(-1)
            block_ms = flat.size / config.SAMPLE_RATE * 1000.0
            rms = (
                float(np.sqrt(np.mean(flat.astype(np.float32) ** 2)))
                if flat.size
                else 0.0
            )
            if rms > self.threshold:
                if not in_speech:
                    logger.info("vad: speech start (rms=%.0f)", rms)
                    in_speech = True
                    buf = list(preroll)
                    seg_speech_ms = 0.0
                silence_ms = 0.0
            else:
                silence_ms += block_ms
            if in_speech:
                buf.append(block)
                if rms > self.threshold * 0.5:
                    seg_speech_ms += block_ms
            preroll.append(block)
            if (
                self.stop_ms
                and silence_ms >= self.stop_ms
                and not self._turn_end_requested
            ):
                self._turn_end_requested = True
                logger.info(
                    "vad: %.0fms silence -> turn end (auto-stop)",
                    silence_ms,
                )
                self.on_turn_end()
            elif in_speech and (
                silence_ms >= self.gap_ms
                or sum(b.size for b in buf) / config.SAMPLE_RATE
                >= self.max_segment_s
            ):
                self._close_segment(buf, seg_speech_ms, seg_idx, "gap")
                seg_idx += 1
                buf = []
                in_speech = False
                seg_speech_ms = 0.0

    def _close_segment(
        self,
        buf: "list[np.ndarray]",
        seg_speech_ms: float,
        seg_idx: int,
        reason: str,
    ) -> None:
        if not buf:
            return
        dur_s = sum(b.size for b in buf) / config.SAMPLE_RATE
        if seg_speech_ms < self.min_speech_ms:
            logger.info(
                "vad: dropping segment %d (%.0fms speech < min, %s)",
                seg_idx, seg_speech_ms, reason,
            )
            return
        audio = (
            np.concatenate([b.reshape(-1) for b in buf]).astype(np.float32)
            / 32768.0
        )
        logger.info(
            "stt: segment %d -> engine (%.1fs audio, %.0fms speech, %s)",
            seg_idx, dur_s, seg_speech_ms, reason,
        )
        # Chain prior segment text as the caller prompt (the
        # transcriber prepends its base: initial_prompt + vocabulary)
        # — restores some of the cross-utterance context VAD cuts away.
        prompt = " ".join(self._segments)[-800:] or None
        result = self.transcriber.transcribe_array(
            audio, language=self._lang, prompt=prompt
        )
        if result:
            text, lang, _report = result
            self._lang = self._lang or lang
            if text:
                self._segments.append(text)
                logger.info("stt: segment %d text: %r", seg_idx, text)
