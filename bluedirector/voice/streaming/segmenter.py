"""VAD window segmentation for ``/stream``.

A pure state machine: ``feed_block`` consumes one queued f32le block,
runs the VAD over fixed-size windows and returns the actions the
session dispatches — ``start`` socket events and ``partial``/``final``
transcription jobs. It owns the preroll/pad bookkeeping, utterance
open/close, the max-length cap and the stream-relative sample clock
the annotations' ``start_ms``/``end_ms``/pauses ride on; it never
touches queues, threads or the socket.
"""

import time
from collections import deque
from typing import Optional

import numpy as np

from ..config import SAMPLE_RATE
from .annotations import boundary


class Segmenter:
    """Fixed-window VAD segmentation for one ``/stream`` connection.

    ``feed_block`` returns a list of action dicts:

    - ``{"type": "start", ...}`` — emit-ready socket event: an
      utterance opened (preroll already folded into its buffer);
    - ``{"type": "partial", ...}`` — re-transcribe the open utterance
      (cadence: ``partial_min_s``/``partial_interval_s``, and only when
      the injected ``can_partial()`` gate says the worker has no
      partial in flight);
    - ``{"type": "final", ...}`` — the utterance closed (``vad``,
      ``max`` or ``close`` reason) — transcribe the whole buffer.

    ``meta`` on a job is the segmentation-time snapshot the annotator
    completes after whisper answers.
    """

    WINDOW = 512  # silero's 16 kHz window (32 ms)

    def __init__(self, cfg, sample_rate: int = SAMPLE_RATE) -> None:
        self.cfg = cfg
        self.sr = sample_rate
        pad_windows = max(
            1, round(cfg.pad_ms * sample_rate / 1000 / self.WINDOW)
        )
        self._preroll: "deque[np.ndarray]" = deque(maxlen=pad_windows)
        self._preroll_probs: "deque[Optional[float]]" = deque(
            maxlen=pad_windows
        )
        self._pending = np.empty(0, np.float32)
        #: Windows of the open utterance; None between utterances.
        self.utt: "Optional[list[np.ndarray]" = None
        self.utterance = 0
        self.since_partial = 0.0
        # Annotation bookkeeping: stream_pos counts the samples the
        # VAD consumed (the clock start_ms/end_ms live on); the
        # segment meta below is frozen into each job so the
        # transcription worker can attach annotations after whisper
        # answers.
        self.stream_pos = 0
        self._prev_end_sample = 0
        self._utt_start_sample = 0
        self._buf_start_sample = 0
        self._utt_pause_before_ms = 0
        self._utt_probs: "list[float]" = []

    def to_ms(self, samples: float) -> int:
        return round(samples * 1000 / self.sr)

    def _seg_meta(self, end_sample: int, pause_after_ms) -> dict:
        """The annotation inputs known at segmentation time —
        words/lang/rms get filled in after transcription."""
        return {
            "start_ms": self.to_ms(self._utt_start_sample),
            "end_ms": self.to_ms(end_sample),
            "buf_start_ms": self.to_ms(self._buf_start_sample),
            "pause_before_ms": self._utt_pause_before_ms,
            "pause_after_ms": pause_after_ms,
            "vad_probs": list(self._utt_probs),
            "queued_at": time.perf_counter(),
        }

    def _close(self, reason: str, arrival: float,
               end_sample: int) -> dict:
        """Close the open utterance -> its ``final`` job action."""
        action = {
            "type": "final",
            "utterance": self.utterance,
            "arrival": arrival,
            "reason": reason,
            "audio": np.concatenate(self.utt),
            "meta": self._seg_meta(
                end_sample,
                max(0, self.to_ms(self.stream_pos - end_sample)),
            ),
        }
        self._prev_end_sample = end_sample
        self.utt = None
        self.since_partial = 0.0
        return action

    def close_open(self, arrival: float) -> "list[dict]":
        """Stream end — flush the open utterance (``close`` reason);
        empty when no utterance is open."""
        if self.utt is None:
            return []
        return [self._close("close", arrival, self.stream_pos)]

    def feed_block(
        self,
        block: "np.ndarray",
        arrival: float,
        vad,
        can_partial,
    ) -> "list[dict]":
        """Consume one ``(arrival, f32le block)`` intake item and
        return the actions it produced. Whatever ``vad`` raises
        propagates — the session turns it into an ``error`` event."""
        actions: "list[dict]" = []
        self._pending = np.concatenate([self._pending, block])
        while self._pending.size >= self.WINDOW:
            win = self._pending[: self.WINDOW]
            self._pending = self._pending[self.WINDOW :]
            res = vad(win)
            self.stream_pos += self.WINDOW
            if isinstance(res, tuple):
                out, prob = res
            else:  # injected test vads return bare dicts
                out, prob = res, None
            if self.utt is None:
                self._preroll.append(win)
                self._preroll_probs.append(prob)
                if isinstance(out, dict) and "start" in out:
                    self.utterance += 1
                    self.utt = list(self._preroll)
                    self._utt_probs = list(self._preroll_probs)
                    self._buf_start_sample = (
                        self.stream_pos - len(self.utt) * self.WINDOW
                    )
                    self._utt_start_sample = boundary(
                        out.get("start"), self._buf_start_sample
                    )
                    self._utt_pause_before_ms = max(
                        0,
                        self.to_ms(
                            self._utt_start_sample
                            - self._prev_end_sample
                        ),
                    )
                    actions.append({
                        "type": "start",
                        "utterance": self.utterance,
                        "annotations": {
                            "start_ms": self.to_ms(
                                self._utt_start_sample
                            ),
                            "pause_before_ms":
                                self._utt_pause_before_ms,
                        },
                    })
                continue
            self.utt.append(win)
            self._utt_probs.append(prob)
            dur_s = sum(w.size for w in self.utt) / self.sr
            if isinstance(out, dict) and "end" in out:
                actions.append(self._close(
                    "vad", arrival,
                    boundary(out.get("end"), self.stream_pos),
                ))
            elif dur_s >= self.cfg.max_utterance_s:
                actions.append(
                    self._close("max", arrival, self.stream_pos)
                )
            elif (
                dur_s >= self.cfg.partial_min_s
                and dur_s - self.since_partial
                >= self.cfg.partial_interval_s
                and can_partial()
            ):
                self.since_partial = dur_s
                actions.append({
                    "type": "partial",
                    "utterance": self.utterance,
                    "arrival": arrival,
                    "audio": np.concatenate(self.utt),
                    "meta": self._seg_meta(self.stream_pos, None),
                })
        return actions
