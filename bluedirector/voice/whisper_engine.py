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
    """

    def __init__(
        self,
        model: str,
        idle_timeout_s: float,
        vad_filter: Optional[SpeechFilter] = None,
        speaker_verifier: Optional[SpeakerVerifier] = None,
    ) -> None:
        self.model = model
        self.idle_timeout_s = float(idle_timeout_s)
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
            audio, language=language, prompt=prompt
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
