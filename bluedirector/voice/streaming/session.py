"""``/stream`` session orchestration — one connection's pipeline,
run on a worker thread.

``StreamSession.run`` consumes ``(arrival_ts, f32le block | None)``
items from an audio queue — ``None`` ends the session — and ties the
collaborators together: ``Segmenter`` turns the blocks into
utterance actions, ``TranscriptionWorker`` runs the whisper passes,
``SegmentAnnotator`` completes each segment's ``annotations`` block.
"""

import logging
import queue
from typing import Optional

from .. import config
from .annotations import SegmentAnnotator
from .segmenter import Segmenter
from .vad_backend import silero_vad_backend
from .worker import TranscriptionWorker

logger = logging.getLogger(__name__)


class StreamSession:
    """One ``/stream`` connection's pipeline, run on a worker thread.

    Consumes ``(arrival_ts, f32le block | None)`` items from an audio
    queue — ``None`` ends the session. Silero VADIterator windows
    (512 samples @ 16 kHz) segment utterances; while an utterance is
    open the growing buffer is re-transcribed every
    ``partial_interval_s`` for rolling partials, and a final pass runs
    on VAD end-of-utterance, on the max-length cap, or on close.
    Whisper passes run on a dedicated transcription thread so a slow
    pass never delays VAD segmentation; partial jobs are latest-wins
    (a superseded or already-closed partial is dropped so finals
    don't queue behind stale audio). ``emit`` is invoked from the
    session's threads with JSON-able event dicts — callers must make
    it thread-safe; ``lag_ms`` on each event is the wall time since
    the triggering audio reached the service — how far behind live
    speech the transcript is.

    Every segment event carries ``annotations``: the Silero utterance
    boundaries (``start_ms``/``end_ms``, stream-relative), whisper
    ``words[]`` (``{w, start_ms, end_ms}``, same clock), ``vad_conf``
    (mean silero speech-probability over the segment's windows),
    ``pause_before_ms``/``pause_after_ms`` (silence around the VAD
    boundaries — before: gap since the previous utterance's end, or
    since stream start for the first; after: the silence tail that
    closed the utterance, 0 on a ``max``/``close`` cut, null on
    partials), ``rms`` (segment energy), ``wps`` (words per second),
    ``lang`` and ``has_question_mark``. With a ``speaker`` verifier
    configured (``stt.speaker_ref``) each transcribed segment also
    gets ``speaker`` (``"me"``/``"other"``/null), ``speaker_score``
    (cosine similarity to the reference voice) and
    ``speaker_threshold`` (the cutoff used) — computed in the
    transcription worker, never on the VAD path. Per-stage timing
    rides along: ``queue_ms`` (how long the job waited in the worker
    queue) and ``speaker_ms`` (speaker-embedding cost, null without a
    verifier) — with the event's ``whisper_ms``/``lag_ms`` they show
    where the lag goes. A ``start`` event
    only knows ``start_ms``/``pause_before_ms``; a partial's
    ``end_ms`` is the audio fed so far.
    """

    WINDOW = Segmenter.WINDOW

    #: ``vad`` ctor default — distinct from an injected ``None``
    #: (a factory may deliberately say "no backend").
    _DEFAULT = object()

    def __init__(
        self,
        engine,
        cfg,
        language: Optional[str] = None,
        prompt: Optional[str] = None,
        vad=_DEFAULT,
        speaker=None,
    ) -> None:
        self.engine = engine
        self.cfg = cfg
        self.language = language
        self.prompt = prompt
        self._speaker = speaker
        # Test seam — a callable win(f32-window) -> {start}|{end}|None
        # or the (event, prob) tuple the real backend returns.
        self._vad = vad

    def _new_vad(self):
        """The per-stream VAD callable — VADIterator keeps LSTM state,
        so each connection loads its own (~2 MB) silero model. None
        when the backend can't run.

        Returns ``win -> ({"start"|"end"} | None, speech_prob | None)``
        — VADIterator only surfaces the boundary dicts, so a probe on
        the model captures the per-window probability the
        ``vad_conf`` annotation averages.
        """
        if self._vad is not self._DEFAULT:
            return self._vad
        return silero_vad_backend(self.cfg)

    def run(self, audio_q: "queue.Queue", emit) -> None:
        vad = self._new_vad()
        if vad is None:
            emit({"type": "error", "detail": "silero vad unavailable"})
            return
        cfg = self.cfg
        sr = config.SAMPLE_RATE
        segmenter = Segmenter(cfg, sr)
        worker = TranscriptionWorker(
            self.engine,
            cfg,
            language=self.language,
            prompt=self.prompt,
            annotator=SegmentAnnotator(self._speaker, sr),
            emit=emit,
            sample_rate=sr,
        )

        def dispatch(actions: "list[dict]") -> None:
            """Segmenter actions -> socket events and worker jobs."""
            for act in actions:
                kind = act["type"]
                if kind == "start":
                    emit(act)
                elif kind == "partial":
                    worker.submit_partial(
                        act["utterance"], act["arrival"],
                        act["audio"], act["meta"],
                    )
                elif kind == "final":
                    worker.submit_final(
                        act["utterance"], act["arrival"],
                        act["reason"], act["audio"], act["meta"],
                    )

        while True:
            arrival, block = audio_q.get()
            if block is None:
                dispatch(segmenter.close_open(arrival))
                worker.stop()
                return
            try:
                actions = segmenter.feed_block(
                    block, arrival, vad, worker.partials_idle
                )
            except Exception:
                logger.exception("stream: vad inference failed")
                emit({"type": "error", "detail": "vad failed"})
                worker.stop()
                return
            dispatch(actions)
