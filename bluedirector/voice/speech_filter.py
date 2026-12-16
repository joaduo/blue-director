"""SpeechFilter: silero-VAD gate over take audio, inside the shared
STT service.

Runs on the service's /transcribe path: detection is synchronous and
cheap (a ~2 MB CPU model), its report rides the response
(``speech_detected`` / ``speech_ms`` / ``total_ms`` / ``segments``),
and the trimmed audio — silence removed, edges padded — is what
Whisper gets, so it stops hallucinating on quiet takes and no
compute goes to transcribing silence. Voice servers pass the report
fields through to their own upload responses.
"""

import logging
import os
import threading
from typing import Optional

import numpy as np

from . import config

logger = logging.getLogger(__name__)


def _env_flag(spec: str) -> bool:
    return spec.strip().lower() not in ("0", "false", "no", "off")


class SpeechFilter:
    """Silero-VAD gate over a decoded take (float32 16 kHz mono).

    ``filter()`` -> ``(audio_for_stt, report)``: the trimmed audio to
    hand to STT plus a per-take report for the upload response —
    ``{speech_detected, speech_ms, total_ms, segments: [{start_ms,
    end_ms}]}``. ``(audio, None)`` when the gate didn't run (disabled,
    or the backend failed to load or run): takes pass through
    unfiltered rather than fail. A take whose report has
    ``speech_detected`` false never reaches Whisper — there is
    nothing to transcribe.
    """

    def __init__(self, cfg: dict) -> None:
        env = os.environ.get(config.VAD_FILTER_ENV_VAR)
        self.enabled = (
            _env_flag(env)
            if env is not None
            else bool(cfg.get("vad_filter", True))
        )
        self.threshold = float(cfg.get("vad_filter_threshold", 0.5))
        self.min_speech_ms = int(cfg.get("vad_filter_min_speech_ms", 250))
        self.min_silence_ms = int(
            cfg.get("vad_filter_min_silence_ms", 300)
        )
        # Silence budget derives: the edge pad defaults to half the
        # pause budget (a dropped pause keeps ~min_silence of breath)
        # and the splice crossfade to a fifth of the pad.
        pad_ms = cfg.get("vad_filter_pad_ms")
        self.pad_ms = int(
            pad_ms if pad_ms is not None else self.min_silence_ms // 2
        )
        join_fade_ms = cfg.get("vad_filter_join_fade_ms")
        self.join_fade_ms = int(
            join_fade_ms
            if join_fade_ms is not None
            else self.pad_ms // 5
        )
        self._lock = threading.Lock()
        self._model = None
        self._unavailable = False  # backend can't run — passthrough

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def unload(self) -> None:
        """Drop the cached model — the STT service's idle reaper calls
        this together with the whisper unload so both RAM residents
        release on the same idle clock."""
        with self._lock:
            self._model = None

    def warmup(self) -> None:
        """Load torch + the model off-thread so the first take
        doesn't pay the import cost."""
        if self.enabled:
            threading.Thread(
                target=self._get_model, daemon=True
            ).start()

    def _get_model(self):
        """Lazy load — the silero backend needs torch, which is heavy
        to import and absent off-macOS, so a failure just disables
        the gate for the rest of the process."""
        if self._model is not None or self._unavailable:
            return self._model
        with self._lock:
            if self._model is None and not self._unavailable:
                try:
                    from silero_vad import load_silero_vad

                    self._model = load_silero_vad()
                    logger.info("vad filter: silero model ready")
                except Exception:
                    logger.exception(
                        "vad filter unavailable — uploads pass "
                        "through unfiltered"
                    )
                    self._unavailable = True
        return self._model

    def _detect(self, audio: "np.ndarray") -> "list[dict]":
        """Speech segments as ``{start, end}`` sample offsets —
        silero's get_speech_timestamps applies the pad/merge rules."""
        import torch
        from silero_vad import get_speech_timestamps

        # astype copies: the decoder's frombuffer array is read-only.
        tensor = torch.from_numpy(audio.astype(np.float32))
        with self._lock:  # the model resets state per call — serialize
            return get_speech_timestamps(
                tensor,
                self._model,
                sampling_rate=config.SAMPLE_RATE,
                threshold=self.threshold,
                min_speech_duration_ms=self.min_speech_ms,
                min_silence_duration_ms=self.min_silence_ms,
                speech_pad_ms=self.pad_ms,
            )

    def filter(
        self, audio: "np.ndarray"
    ) -> "tuple[np.ndarray, Optional[dict]]":
        if not self.enabled or audio.size == 0:
            return audio, None
        if self._get_model() is None:
            return audio, None
        try:
            segments = self._detect(audio)
        except Exception:
            logger.exception(
                "vad filter: detection failed — passthrough"
            )
            return audio, None
        parts, segs = [], []
        for s in segments:
            start, end = int(s["start"]), int(s["end"])
            if end <= start:
                continue
            parts.append(audio[start:end])
            segs.append(
                {
                    "start_ms": round(
                        start * 1000 / config.SAMPLE_RATE
                    ),
                    "end_ms": round(end * 1000 / config.SAMPLE_RATE),
                }
            )
        report = {
            "speech_detected": bool(segs),
            "speech_ms": sum(
                s["end_ms"] - s["start_ms"] for s in segs
            ),
            "total_ms": round(audio.size * 1000 / config.SAMPLE_RATE),
            "segments": segs,
        }
        if not segs:
            return audio[:0], report
        return self._join(parts), report

    def _join(self, parts: "list[np.ndarray]") -> np.ndarray:
        """Concatenate the kept segments, crossfading
        ``join_fade_ms`` at each splice so the dropped silence's
        edges blend into a short breath instead of a hard cut."""
        fade = int(self.join_fade_ms * config.SAMPLE_RATE / 1000)
        out = np.asarray(parts[0])
        for part in parts[1:]:
            n = min(fade, out.size, part.size)
            if n <= 0:
                out = np.concatenate([out, part])
                continue
            t = np.linspace(
                0.0, np.pi / 2, n, dtype=np.float32
            )
            mixed = (
                out[-n:] * np.cos(t) ** 2
                + part[:n] * np.sin(t) ** 2
            )
            out = np.concatenate([out[:-n], mixed, part[n:]])
        return out
