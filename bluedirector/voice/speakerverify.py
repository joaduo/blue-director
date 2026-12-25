"""SpeakerVerifier: binary "me vs. other" speaker annotation inside
the shared STT service.

When ``stt.speaker_ref`` points at a reference recording of the
user's voice the service embeds it once — an ECAPA-TDNN speaker
encoder via speechbrain, lazy-loaded like the whisper model and
dropped by the same idle-unload clock — and scores every ``/stream``
utterance's embedding against it: cosine similarity >=
``stt.speaker_threshold`` (default 0.7) is ``"me"``, below is
``"other"``. Unset/missing ref, a backend that can't load, or an
inference failure degrade to ``speaker: null`` annotations — the
stream never stalls or dies on speaker work. Full diarization is out
of scope: every non-user voice collapses into ``"other"``.
"""

import logging
import math
import threading
from typing import Optional

import numpy as np

from . import config

logger = logging.getLogger(__name__)

#: HF repo of the pretrained ECAPA-TDNN (VoxCeleb) encoder — ~28 MB,
#: downloaded once into the shared HF cache, CPU real-time.
MODEL_SOURCE = "speechbrain/spkrec-ecapa-voxceleb"
DEFAULT_THRESHOLD = 0.7
#: How long ``classify`` may hold the model lock before giving up —
#: model acquisition (import + weights + reference embedding) happens
#: under the same lock, so a cold load racing a live stream must not
#: stall that stream's segment events.
LOCK_WAIT_S = 5.0


class SpeakerVerifier:
    """Reference-voice classifier over f32 16 kHz utterance audio.

    ``classify(audio)`` -> ``{"speaker", "speaker_score",
    "speaker_threshold"}`` — the annotation fields directly, with
    nulls when verification is off or can't answer in time. All model
    access serializes on one re-entrant lock (the encoder is shared
    across streams); ``classify`` bounds its wait so a concurrent cold
    load degrades to nulls instead of stalling an emitting segment.
    """

    def __init__(self, cfg: dict, embed=None) -> None:
        self.threshold = float(
            cfg.get("speaker_threshold", DEFAULT_THRESHOLD)
        )
        #: The configured ``stt.speaker_ref`` spec as written (the
        #: settings API reports it; ``ref_path`` is the resolved file).
        self.ref_spec: str = str(cfg.get("speaker_ref") or "")
        #: ``stt.speaker_enabled`` — the user's switch; verification
        #: only runs when it is on AND the ref resolves (``enabled``).
        self.wanted = bool(cfg.get("speaker_enabled", True))
        self.ref_path = (
            config.resolve_audio(self.ref_spec) if self.ref_spec else None
        )
        if self.ref_spec and self.ref_path is None:
            logger.warning(
                "speaker: ref %r not found — speaker annotations off",
                self.ref_spec,
            )
        self.enabled = self.wanted and self.ref_path is not None
        # Test seam — audio f32 16 kHz -> embedding vector; bypasses
        # the speechbrain backend entirely.
        self._embed_fn = embed
        self._lock = threading.RLock()
        self._classifier = None
        self._ref_emb: "Optional[np.ndarray]" = None
        self._unavailable = False

    def configure(
        self,
        ref_spec: Optional[str],
        threshold: float,
        enabled: bool = True,
    ) -> None:
        """Live reconfiguration (a settings panel via
        ``PATCH /settings``) — effective on the next ``classify``,
        i.e. mid-stream. A new ref re-resolves, drops the cached
        reference embedding, clears a prior backend failure (a ref
        swap retries the backend) and re-warms; ``enabled=False`` or
        an empty/unresolving ref turns verification off (null
        annotations). Takes ``_lock``, so it waits out a cold load."""
        spec = str(ref_spec or "").strip()
        with self._lock:
            path = config.resolve_audio(spec) if spec else None
            if spec and path is None:
                logger.warning(
                    "speaker: ref %r not found — speaker annotations "
                    "off",
                    spec,
                )
            if path != self.ref_path:
                self._ref_emb = None
                self._unavailable = False
            self.ref_spec = spec
            self.ref_path = path
            self.threshold = float(threshold)
            self.wanted = bool(enabled)
            self.enabled = self.wanted and path is not None
        logger.info(
            "speaker: reconfigured — %s (threshold %s)",
            self.ref_path if self.enabled else "off",
            self.threshold,
        )
        if self.enabled and self._ref_emb is None:
            self.warmup()

    @property
    def loaded(self) -> bool:
        return self._classifier is not None or self._embed_fn is not None

    def unload(self) -> None:
        """Drop the cached model + reference embedding — the engine's
        idle reaper calls this together with the whisper/silero unload
        so every model releases on the same idle clock."""
        with self._lock:
            self._classifier = None
            self._ref_emb = None

    def warmup(self) -> None:
        """Load the backend and compute the reference embedding
        off-thread so the first segment doesn't pay model + ref cost."""
        if not self.enabled:
            return
        threading.Thread(
            target=self._warm, name="speaker-warmup", daemon=True
        ).start()

    def _warm(self) -> None:
        with self._lock:
            try:
                self._ref_embedding()
            except Exception:
                logger.exception("speaker: reference embedding failed")
            else:
                logger.info(
                    "speaker: reference ready — %s", self.ref_path
                )

    def _get_classifier(self):
        """Lazy load — speechbrain pulls torchaudio, heavy and
        macOS-only like the rest of the voice stack, so a failure just
        disables verification for the rest of the process."""
        if self._classifier is not None or self._unavailable:
            return self._classifier
        with self._lock:
            if self._classifier is None and not self._unavailable:
                try:
                    from speechbrain.inference.speaker import (
                        EncoderClassifier,
                    )

                    self._classifier = EncoderClassifier.from_hparams(
                        source=MODEL_SOURCE
                    )
                    logger.info(
                        "speaker: embedding model ready (%s)",
                        MODEL_SOURCE,
                    )
                except Exception:
                    logger.exception(
                        "speaker: backend unavailable — speaker "
                        "annotations off"
                    )
                    self._unavailable = True
        return self._classifier

    def classify(self, audio: "np.ndarray") -> dict:
        """``{"speaker", "speaker_score", "speaker_threshold"}`` for
        one utterance — the null triple when verification is off, the
        backend can't load, inference fails, or the model lock is held
        longer than ``LOCK_WAIT_S`` (a cold load in progress)."""
        out = {
            "speaker": None,
            "speaker_score": None,
            "speaker_threshold": None,
        }
        if not self.enabled:
            return out
        # One read — configure() may swap it mid-call.
        threshold = self.threshold
        out["speaker_threshold"] = threshold
        if not self._lock.acquire(timeout=LOCK_WAIT_S):
            logger.warning(
                "speaker: model busy — segment emitted unclassified"
            )
            return out
        try:
            ref = self._ref_embedding()
            utt = self._embedding(
                np.ascontiguousarray(
                    np.asarray(audio, dtype=np.float32).reshape(-1)
                )
            )
            score = float(np.dot(ref, utt))
        except Exception:
            logger.exception("speaker: embedding failed")
            return out
        finally:
            self._lock.release()
        return {
            "speaker": "me" if score >= threshold else "other",
            "speaker_score": round(score, 3),
            "speaker_threshold": threshold,
        }

    def _ref_embedding(self) -> "np.ndarray":
        """Caller holds ``_lock`` — computed once and cached."""
        if self._ref_emb is None:
            self._ref_emb = self._embedding(self._load_ref_audio())
        return self._ref_emb

    def _load_ref_audio(self) -> "np.ndarray":
        """Decode the reference file to f32 16 kHz mono (stereo folds
        to mono; anything not 16 kHz resamples polyphase)."""
        import soundfile as sf

        data, sr = sf.read(
            str(self.ref_path), dtype="float32", always_2d=True
        )
        mono = data.mean(axis=1)
        if sr != config.SAMPLE_RATE:
            # scipy is an optional dep — only the resample path needs it.
            from scipy.signal import resample_poly

            g = math.gcd(sr, config.SAMPLE_RATE)
            mono = resample_poly(
                mono, config.SAMPLE_RATE // g, sr // g
            )
        return mono.astype(np.float32)

    def _embedding(self, audio: "np.ndarray") -> "np.ndarray":
        """Caller holds ``_lock``. Unit-normalized embedding vector so
        the dot product in ``classify`` IS the cosine similarity."""
        if self._embed_fn is not None:
            vec = np.asarray(
                self._embed_fn(audio), dtype=np.float32
            ).reshape(-1)
        else:
            clf = self._get_classifier()
            if clf is None:
                raise RuntimeError("speaker backend unavailable")
            import torch

            with torch.no_grad():
                out = clf.encode_batch(
                    torch.from_numpy(audio).unsqueeze(0)
                )
            vec = np.asarray(
                out.reshape(-1).cpu().numpy(), dtype=np.float32
            )
        n = float(np.linalg.norm(vec))
        return vec / n if n else vec
