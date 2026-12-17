"""``WhisperEngine`` — the shared STT service's whisper model holder.

Lazy holder for the cached mlx-whisper model plus the idle reaper
that drops it (and the silero gate / speaker verifier riding the
same idle clock) after ``idle_timeout_s`` without transcriptions.
Extracted from ``stt_server.py``; the service's FastAPI wiring lives
in ``stt_app.py``.
"""

import gc
import logging
import threading
import time
from typing import Optional

import numpy as np

from .speakerverify import SpeakerVerifier
from .speech_filter import SpeechFilter

logger = logging.getLogger(__name__)

#: The tunable decode knobs: ``stt.whisper_*`` config.yaml key ->
#: (``mlx_whisper.transcribe`` kwarg, tuned default). The defaults are
#: deliberately stricter than mlx-whisper's on the hallucination
#: failure modes we see (repeat loops, low-confidence fragments):
#: the silero gate already stripped real silence, so borderline
#: no-speech/low-logprob segments are more likely hallucinations.
DECODE_PARAM_FIELDS = {
    # Segment skipped as silent when no_speech_prob > this AND
    # avg_logprob < logprob_threshold (mlx-whisper 0.4.3: 0.6).
    "whisper_no_speech_threshold": ("no_speech_threshold", 0.7),
    # A segment stays only if avg_logprob > this — lowering makes the
    # no-speech skip easier to trigger (mlx-whisper: -1.0).
    "whisper_logprob_threshold": ("logprob_threshold", -1.2),
    # Repeat loops compress badly; a ratio over this fails the decode
    # and bumps the fallback temperature (mlx-whisper: 2.4).
    "whisper_compression_threshold": ("compression_ratio_threshold", 2.0),
    # OpenAI PR #1838 heuristic: seconds of silence after a probable
    # hallucination to skip; only runs under word_timestamps
    # (mlx-whisper: off).
    "whisper_hallucination_silence_threshold": (
        "hallucination_silence_threshold", 1.5,
    ),
    # Prior text feeds the next 30s decode window — keep on for
    # punctuation/context quality; exposed for A/B only.
    "whisper_condition_on_previous_text": (
        "condition_on_previous_text", True,
    ),
}


def decode_params(cfg: dict) -> dict:
    """The ``mlx_whisper.transcribe`` kwargs for a ``stt.*`` dict.

    ``whisper_temperature`` stays OUT of the dict when unset/null —
    mlx-whisper's own ``(0.0, …, 1.0)`` failure-fallback tuple applies;
    a number or list overrides the sampling schedule."""
    params = {}
    for key, (kwarg, default) in DECODE_PARAM_FIELDS.items():
        v = cfg.get(key)
        params[kwarg] = type(default)(default if v is None else v)
    temp = cfg.get("whisper_temperature")
    if temp is not None:
        params["temperature"] = (
            tuple(float(t) for t in temp)
            if isinstance(temp, (list, tuple))
            else float(temp)
        )
    return params


class WhisperEngine:
    """Lazy holder for the cached mlx-whisper model.

    ``transcribe`` delegates to ``mlx_whisper.transcribe`` (whose
    ModelHolder keeps the weights alive between calls) and stamps
    ``_last_used``; the reaper thread calls ``_maybe_unload`` until the
    model sits idle longer than ``idle_timeout_s``, then dereferences
    it and clears MLX's allocator so the RAM actually returns.
    ``idle_timeout_s <= 0`` disables unloading.

    ``vad_filter`` and ``speaker_verifier`` ride the same idle clock:
    when the whisper model is dropped their models are released too.

    ``decode_params`` holds the ``stt.whisper_*`` knobs merged onto
    every transcribe call — batch takes and ``/stream`` passes share
    the same dict; per-path divergence (``word_timestamps``) stays
    with the caller.
    """

    def __init__(
        self,
        model: str,
        idle_timeout_s: float,
        vad_filter: Optional[SpeechFilter] = None,
        speaker_verifier: Optional[SpeakerVerifier] = None,
        stt_cfg: Optional[dict] = None,
    ) -> None:
        self.model = model
        self.idle_timeout_s = float(idle_timeout_s)
        self.decode_params = decode_params(stt_cfg or {})
        self._vad_filter = vad_filter
        self._speaker_verifier = speaker_verifier
        self._lock = threading.Lock()
        self._loaded = False
        self._last_used = 0.0
        self._stop = threading.Event()
        self._reaper: Optional[threading.Thread] = None

    @property
    def loaded(self) -> bool:
        return self._loaded

    @property
    def idle_seconds(self) -> Optional[float]:
        if not self._loaded or not self._last_used:
            return None
        return time.monotonic() - self._last_used

    def start_reaper(self) -> None:
        if self.idle_timeout_s <= 0 or self._reaper is not None:
            return
        self._reaper = threading.Thread(
            target=self._reap_loop, name="stt-reaper", daemon=True
        )
        self._reaper.start()

    def shutdown(self) -> None:
        self._stop.set()
        if self._reaper is not None:
            self._reaper.join(timeout=2)
            self._reaper = None

    def transcribe(
        self,
        audio: "np.ndarray",
        language: Optional[str] = None,
        prompt: Optional[str] = None,
    ) -> "tuple[str, Optional[str]]":
        result = self.transcribe_result(
            audio,
            language=language,
            prompt=prompt,
            # The hallucination-silence heuristic only runs under
            # word_timestamps — takes aren't latency-critical, so the
            # batch path pays the DTW pass whenever it is armed.
            word_timestamps=(
                self.decode_params.get("hallucination_silence_threshold")
                is not None
            ),
        )
        return result["text"].strip(), result.get("language")

    def transcribe_result(
        self,
        audio: "np.ndarray",
        language: Optional[str] = None,
        prompt: Optional[str] = None,
        word_timestamps: bool = False,
    ) -> dict:
        """The raw mlx-whisper result dict — the stream endpoint needs
        ``segments[*].words`` (``word_timestamps=True``) on top of the
        ``text``/``language`` the batch path reads."""
        with self._lock:
            result = self._engine_transcribe(
                audio,
                language=language,
                prompt=prompt,
                word_timestamps=word_timestamps,
            )
            self._loaded = True
            self._last_used = time.monotonic()
        return result

    def _engine_transcribe(
        self,
        audio: "np.ndarray",
        language: Optional[str] = None,
        prompt: Optional[str] = None,
        word_timestamps: bool = False,
    ) -> dict:
        import mlx_whisper

        return mlx_whisper.transcribe(
            audio,
            path_or_hf_repo=self.model,
            language=language or None,
            initial_prompt=prompt or None,
            word_timestamps=word_timestamps,
            **self.decode_params,
        )

    def unload(self) -> None:
        with self._lock:
            self._drop_model()

    def touch(self) -> None:
        """Stamp the idle clock — any request that ran the VAD gate is
        activity even when it never reached whisper (no-speech take)."""
        with self._lock:
            self._last_used = time.monotonic()

    def _anything_loaded(self) -> bool:
        """Caller holds ``_lock``."""
        if self._loaded:
            return True
        for extra in (self._vad_filter, self._speaker_verifier):
            if extra is not None and extra.loaded:
                return True
        return False

    def _maybe_unload(self) -> None:
        with self._lock:
            if self.idle_timeout_s <= 0 or not self._last_used:
                return
            if time.monotonic() - self._last_used < self.idle_timeout_s:
                return
            if not self._anything_loaded():
                return
            self._drop_model()

    def _drop_model(self) -> None:
        """Caller holds ``_lock``. Dereference the cached models and
        release MLX's allocator so the RAM really returns."""
        self._loaded = False
        for extra in (self._vad_filter, self._speaker_verifier):
            if extra is not None:
                extra.unload()
        try:
            from mlx_whisper.transcribe import ModelHolder
        except ImportError:
            return
        ModelHolder.model = None
        ModelHolder.model_path = None
        gc.collect()
        try:
            import mlx.core as mx

            mx.clear_cache()
        except Exception:
            logger.exception("mlx cache clear failed")
        logger.info("stt: model unloaded (idle timeout %.0fs)",
                    self.idle_timeout_s)

    def _reap_loop(self) -> None:
        poll = min(max(self.idle_timeout_s / 4, 0.05), 30.0)
        while not self._stop.wait(poll):
            try:
                self._maybe_unload()
            except Exception:
                logger.exception("stt reaper tick failed")
