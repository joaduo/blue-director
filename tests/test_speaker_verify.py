"""Unit tests for SpeakerVerifier — the binary me-vs-other speaker
annotation inside the shared STT service's /stream. The speechbrain
backend is stubbed via the ``embed`` ctor seam — the verifier's own
logic (ref resolution, the cosine decision, the degrade-to-null
rules) is pure numpy and must pass without torch installed.

Run: uv run python -m unittest tests.test_speaker_verify -v
"""

import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import soundfile as sf

from bluedirector.voice import config, speakerverify
from bluedirector.voice.speakerverify import SpeakerVerifier

try:
    import scipy  # noqa: F401

    _HAS_SCIPY = True
except ImportError:
    _HAS_SCIPY = False

SR = config.SAMPLE_RATE
HOME_ENV_VAR = "BLUEDIRECTOR_HOME"


def _ref_wav(tmpdir: Path, sr: int = SR, amp: float = 0.3) -> Path:
    """A constant-tone reference recording — the ``_edges`` fake embed
    turns it into the [1, 1] direction."""
    p = Path(tmpdir) / "me.wav"
    sf.write(str(p), np.full(sr // 2, amp, np.float32), sr)
    return p


def _edges(a) -> np.ndarray:
    """Fake embedding: [first, last] sample — a constant utterance
    lands on the ref's [1, 1] direction (score 1.0, "me"), a sign-flip
    on the last sample lands orthogonal (score 0, "other")."""
    return np.array([a[0], a[-1]], dtype=np.float32)


def _verifier(tmpdir: Path, cfg=None, embed=_edges) -> SpeakerVerifier:
    ref = _ref_wav(tmpdir)
    return SpeakerVerifier(
        {"speaker_ref": str(ref), **(cfg or {})}, embed=embed
    )


class SpeakerVerifierTest(unittest.TestCase):
    def test_disabled_without_ref(self):
        v = SpeakerVerifier({})
        self.assertFalse(v.enabled)
        out = v.classify(np.ones(SR, np.float32))
        self.assertEqual(
            out,
            {
                "speaker": None,
                "speaker_score": None,
                "speaker_threshold": None,
            },
        )

    def test_missing_ref_disables(self):
        v = SpeakerVerifier({"speaker_ref": "no/such/file.wav"})
        self.assertFalse(v.enabled)
        out = v.classify(np.ones(SR, np.float32))
        self.assertIsNone(out["speaker"])
        self.assertIsNone(out["speaker_score"])

    def test_relative_ref_resolves_under_home(self):
        with tempfile.TemporaryDirectory() as td:
            _ref_wav(Path(td))
            with mock.patch.dict(os.environ, {HOME_ENV_VAR: td}):
                v = SpeakerVerifier({"speaker_ref": "me.wav"})
            self.assertTrue(v.enabled)
            self.assertEqual(
                v.ref_path, (Path(td) / "me.wav").resolve()
            )

    def test_me_and_other(self):
        with tempfile.TemporaryDirectory() as td:
            v = _verifier(Path(td))
            me = v.classify(np.full(SR, 0.5, np.float32))
            other_audio = np.full(SR, 0.5, np.float32)
            other_audio[-1] = -0.5
            other = v.classify(other_audio)
        self.assertEqual(me["speaker"], "me")
        self.assertAlmostEqual(me["speaker_score"], 1.0, places=3)
        self.assertEqual(me["speaker_threshold"], 0.7)
        self.assertEqual(other["speaker"], "other")
        self.assertAlmostEqual(other["speaker_score"], 0.0, places=3)

    def test_threshold_configurable(self):
        with tempfile.TemporaryDirectory() as td:
            v = _verifier(Path(td), cfg={"speaker_threshold": 0.95})
            # cos ~0.707 vs the [1, 1] ref — under the 0.95 cutoff.
            borderline = np.full(SR, 0.5, np.float32)
            borderline[-1] = 0.0
            out = v.classify(borderline)
        self.assertEqual(out["speaker"], "other")
        self.assertEqual(out["speaker_threshold"], 0.95)

    def test_embed_failure_degrades_to_null(self):
        with tempfile.TemporaryDirectory() as td:
            v = _verifier(
                Path(td),
                embed=mock.Mock(side_effect=RuntimeError("boom")),
            )
            out = v.classify(np.ones(SR, np.float32))
        self.assertIsNone(out["speaker"])
        self.assertIsNone(out["speaker_score"])
        self.assertEqual(out["speaker_threshold"], 0.7)

    def test_busy_lock_degrades_to_null(self):
        """A cold load holding the model lock can't stall an emitting
        segment — classify gives up after LOCK_WAIT_S."""
        with tempfile.TemporaryDirectory() as td:
            v = _verifier(Path(td))
            held = threading.Event()
            release = threading.Event()

            def hog():
                v._lock.acquire()
                held.set()
                release.wait(5)
                v._lock.release()

            t = threading.Thread(target=hog, daemon=True)
            t.start()
            self.assertTrue(held.wait(2))
            try:
                with mock.patch.object(
                    speakerverify, "LOCK_WAIT_S", 0.05
                ):
                    out = v.classify(np.ones(SR, np.float32))
            finally:
                release.set()
                t.join(timeout=3)
        self.assertIsNone(out["speaker"])
        self.assertIsNone(out["speaker_score"])
        self.assertEqual(out["speaker_threshold"], 0.7)

    def test_backend_load_failure_marks_unavailable(self):
        with tempfile.TemporaryDirectory() as td:
            v = _verifier(Path(td), embed=None)
            # A speechbrain whose EncoderClassifier blows up on load —
            # _get_classifier swallows it, flags _unavailable.
            class _Boom:
                @staticmethod
                def from_hparams(**_kw):
                    raise RuntimeError("load failed")

            fake = types.ModuleType("speechbrain.inference.speaker")
            fake.EncoderClassifier = _Boom
            with mock.patch.dict(
                sys.modules,
                {"speechbrain.inference.speaker": fake},
            ):
                self.assertIsNone(v._get_classifier())
            self.assertTrue(v._unavailable)
            # classify degrades — the dead backend raises inside the lock.
            out = v.classify(np.ones(SR, np.float32))
        self.assertIsNone(out["speaker"])
        self.assertIsNone(out["speaker_score"])

    @unittest.skipUnless(_HAS_SCIPY, "resampling needs scipy")
    def test_ref_audio_resamples_to_16k(self):
        with tempfile.TemporaryDirectory() as td:
            ref = _ref_wav(Path(td), sr=8000)
            v = SpeakerVerifier({"speaker_ref": str(ref)}, embed=_edges)
            audio = v._load_ref_audio()
        self.assertEqual(audio.dtype, np.float32)
        self.assertAlmostEqual(audio.size, SR // 2, delta=8)
        # Interior only — the resample filter rings at the edges.
        np.testing.assert_allclose(audio[64:-64], 0.3, atol=0.02)

    def test_stereo_ref_folds_to_mono(self):
        with tempfile.TemporaryDirectory() as td:
            ref = Path(td) / "me.wav"
            stereo = np.stack(
                [np.full(SR // 2, 0.3), np.full(SR // 2, -0.1)],
                axis=1,
            ).astype(np.float32)
            sf.write(str(ref), stereo, SR)
            v = SpeakerVerifier({"speaker_ref": str(ref)}, embed=_edges)
            audio = v._load_ref_audio()
        self.assertEqual(audio.ndim, 1)
        np.testing.assert_allclose(audio, 0.1, atol=1e-4)

    def test_unload_drops_model_and_ref(self):
        with tempfile.TemporaryDirectory() as td:
            v = _verifier(Path(td), embed=None)
            v._classifier = object()
            v._ref_emb = np.ones(2, np.float32)
            self.assertTrue(v.loaded)
            v.unload()
            self.assertFalse(v.loaded)
            self.assertIsNone(v._ref_emb)

    def test_warmup_computes_reference(self):
        with tempfile.TemporaryDirectory() as td:
            v = _verifier(Path(td))
            v.warmup()
            deadline = time.monotonic() + 5
            while v._ref_emb is None and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertIsNotNone(v._ref_emb)
        np.testing.assert_allclose(
            v._ref_emb, [2**-0.5, 2**-0.5], atol=1e-5
        )

    def test_warmup_disabled_noop(self):
        v = SpeakerVerifier({})
        with mock.patch.object(threading, "Thread") as th:
            v.warmup()
        th.assert_not_called()


class SpeakerConfigureTest(unittest.TestCase):
    """configure() — the live settings path (PATCH /settings)."""

    def test_threshold_change_reflected_in_classify(self):
        with tempfile.TemporaryDirectory() as td:
            v = _verifier(Path(td))
            borderline = np.full(SR, 0.5, np.float32)
            borderline[-1] = 0.0  # cos ~0.707 vs the ref
            self.assertEqual(v.classify(borderline)["speaker"], "me")
            v.configure(v.ref_spec, 0.95)
            out = v.classify(borderline)
        self.assertEqual(out["speaker"], "other")
        self.assertEqual(out["speaker_threshold"], 0.95)

    def test_threshold_only_keeps_ref_embedding(self):
        with tempfile.TemporaryDirectory() as td:
            v = _verifier(Path(td))
            v.classify(np.full(SR, 0.5, np.float32))
            emb = v._ref_emb
            v.configure(v.ref_spec, 0.5)
            self.assertIs(v._ref_emb, emb)

    def test_ref_swap(self):
        with tempfile.TemporaryDirectory() as td:
            v = SpeakerVerifier({}, embed=_edges)
            self.assertFalse(v.enabled)
            ref = _ref_wav(Path(td))
            v._ref_emb = np.ones(2, np.float32)  # stale
            v._unavailable = True
            with mock.patch.object(v, "warmup") as warm:
                v.configure(str(ref), 0.7)
            self.assertTrue(v.enabled)
            self.assertEqual(v.ref_spec, str(ref))
            self.assertEqual(v.ref_path, ref)
            self.assertIsNone(v._ref_emb)
            self.assertFalse(v._unavailable)
            warm.assert_called_once()
            me = v.classify(np.full(SR, 0.5, np.float32))
        self.assertEqual(me["speaker"], "me")

    def test_empty_ref_disables(self):
        with tempfile.TemporaryDirectory() as td:
            v = _verifier(Path(td))
            v.configure("", 0.7)
        self.assertFalse(v.enabled)
        self.assertIsNone(v.ref_path)
        self.assertIsNone(
            v.classify(np.full(SR, 0.5, np.float32))["speaker"]
        )

    def test_unresolving_ref_disables(self):
        with tempfile.TemporaryDirectory() as td:
            v = _verifier(Path(td))
            v.configure("no/such/file.wav", 0.7)
        self.assertFalse(v.enabled)
        self.assertEqual(v.ref_spec, "no/such/file.wav")

    def test_enabled_false_keeps_ref(self):
        with tempfile.TemporaryDirectory() as td:
            v = _verifier(Path(td))
            spec = v.ref_spec
            v.configure(spec, 0.7, enabled=False)
            self.assertFalse(v.enabled)
            self.assertFalse(v.wanted)
            self.assertEqual(v.ref_spec, spec)
            self.assertIsNone(
                v.classify(np.full(SR, 0.5, np.float32))["speaker"]
            )
            v.configure(spec, 0.7, enabled=True)
            self.assertEqual(
                v.classify(np.full(SR, 0.5, np.float32))["speaker"],
                "me",
            )

    def test_speaker_enabled_config_key(self):
        with tempfile.TemporaryDirectory() as td:
            v = _verifier(Path(td), cfg={"speaker_enabled": False})
        self.assertFalse(v.enabled)
        self.assertIsNotNone(v.ref_path)


if __name__ == "__main__":
    unittest.main()
