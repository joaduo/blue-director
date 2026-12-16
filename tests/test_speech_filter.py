"""Unit tests for SpeechFilter — the silero-VAD silence gate inside
the shared STT service's /transcribe. The silero backend is stubbed:
the gate's own logic (passthrough rules, segment trim, report shape)
is pure numpy and must pass without torch installed.

Run: uv run python -m unittest discover -s tests -v
"""

import os
import unittest
from unittest import mock

import numpy as np

from bluedirector.voice import config
from bluedirector.voice.speech_filter import SpeechFilter

SR = config.SAMPLE_RATE


def _filter(cfg=None, segments=None):
    """A gate whose backend "loaded" — `_detect` is stubbed to return
    the given silero-style segments (or raise if a BaseException)."""
    f = SpeechFilter(cfg or {})
    f._model = object()
    if segments is not None:
        if isinstance(segments, BaseException):
            f._detect = mock.Mock(side_effect=segments)
        else:
            f._detect = mock.Mock(return_value=segments)
    return f


class SpeechFilterTest(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        os.environ.pop(config.VAD_FILTER_ENV_VAR, None)
        self.addCleanup(env.stop)

    def test_disabled_passthrough_no_report(self):
        f = _filter({"vad_filter": False})
        f._detect = mock.Mock(
            side_effect=AssertionError("detect ran while disabled")
        )
        audio = np.ones(SR, dtype=np.float32)
        out, report = f.filter(audio)
        self.assertIs(out, audio)
        self.assertIsNone(report)

    def test_env_var_disables(self):
        with mock.patch.dict(
            os.environ, {config.VAD_FILTER_ENV_VAR: "0"}
        ):
            f = SpeechFilter({"vad_filter": True})
        self.assertFalse(f.enabled)

    def test_env_var_enables(self):
        with mock.patch.dict(
            os.environ, {config.VAD_FILTER_ENV_VAR: "1"}
        ):
            f = SpeechFilter({"vad_filter": False})
        self.assertTrue(f.enabled)

    def test_segments_trim_and_report(self):
        audio = np.arange(SR * 3, dtype=np.float32)
        f = _filter(
            segments=[{"start": SR, "end": SR + SR // 2}]
        )
        out, report = f.filter(audio)
        np.testing.assert_array_equal(out, audio[SR : SR + SR // 2])
        self.assertEqual(
            report,
            {
                "speech_detected": True,
                "speech_ms": 500,
                "total_ms": 3000,
                "segments": [{"start_ms": 1000, "end_ms": 1500}],
            },
        )

    def test_multiple_segments_concat(self):
        audio = np.arange(SR * 3, dtype=np.float32)
        f = _filter(
            segments=[
                {"start": 0, "end": SR},
                {"start": 2 * SR, "end": 3 * SR},
            ]
        )
        out, report = f.filter(audio)
        fade = f.join_fade_ms * SR // 1000
        # The splice overlap-adds `fade` samples: the head and tail
        # survive verbatim, the join is the crossfade mix.
        self.assertEqual(out.size, 2 * SR - fade)
        np.testing.assert_array_equal(out[: SR - fade], audio[: SR - fade])
        np.testing.assert_array_equal(out[SR:], audio[2 * SR + fade :])
        t = np.linspace(0.0, np.pi / 2, fade, dtype=np.float32)
        np.testing.assert_allclose(
            out[SR - fade : SR],
            audio[SR - fade : SR] * np.cos(t) ** 2
            + audio[2 * SR : 2 * SR + fade] * np.sin(t) ** 2,
            rtol=1e-5,
        )
        self.assertEqual(report["speech_ms"], 2000)
        self.assertEqual(len(report["segments"]), 2)

    def test_silence_budget_derives_pad_and_fade(self):
        f = SpeechFilter({})
        self.assertEqual(f.min_silence_ms, 300)
        self.assertEqual(f.pad_ms, 150)        # budget ÷ 2
        self.assertEqual(f.join_fade_ms, 30)   # pad ÷ 5
        f = SpeechFilter({"vad_filter_min_silence_ms": 200})
        self.assertEqual(f.pad_ms, 100)
        self.assertEqual(f.join_fade_ms, 20)
        # Explicit values win; 0 is honored, not defaulted.
        f = SpeechFilter(
            {"vad_filter_pad_ms": 0, "vad_filter_join_fade_ms": 0}
        )
        self.assertEqual(f.pad_ms, 0)
        self.assertEqual(f.join_fade_ms, 0)

    def test_join_fade_disabled_concatenates(self):
        audio = np.arange(SR * 3, dtype=np.float32)
        f = _filter(
            {"vad_filter_join_fade_ms": 0},
            segments=[
                {"start": 0, "end": SR},
                {"start": 2 * SR, "end": 3 * SR},
            ],
        )
        out, _report = f.filter(audio)
        np.testing.assert_array_equal(
            out,
            np.concatenate([audio[:SR], audio[2 * SR :]]),
        )

    def test_no_speech_returns_empty_and_flag(self):
        f = _filter(segments=[])
        out, report = f.filter(np.ones(SR, dtype=np.float32))
        self.assertEqual(out.size, 0)
        self.assertEqual(
            report,
            {
                "speech_detected": False,
                "speech_ms": 0,
                "total_ms": 1000,
                "segments": [],
            },
        )

    def test_inverted_segment_is_skipped(self):
        audio = np.ones(SR, dtype=np.float32)
        f = _filter(
            segments=[{"start": SR, "end": SR}]  # zero-length
        )
        out, report = f.filter(audio)
        self.assertEqual(out.size, 0)
        self.assertFalse(report["speech_detected"])

    def test_detect_error_passthrough_no_report(self):
        f = _filter(segments=RuntimeError("boom"))
        audio = np.ones(SR, dtype=np.float32)
        out, report = f.filter(audio)
        self.assertIs(out, audio)
        self.assertIsNone(report)

    def test_backend_unavailable_passthrough(self):
        f = SpeechFilter({})
        f._unavailable = True
        audio = np.ones(SR, dtype=np.float32)
        out, report = f.filter(audio)
        self.assertIs(out, audio)
        self.assertIsNone(report)

    def test_model_load_failure_marks_unavailable(self):
        f = SpeechFilter({})
        with mock.patch.dict(
            "sys.modules", {"silero_vad": None}
        ):
            self.assertIsNone(f._get_model())
        self.assertTrue(f._unavailable)
        # Second call does not retry the import.
        self.assertIsNone(f._get_model())

    def test_unload_drops_model(self):
        f = _filter()
        self.assertTrue(f.loaded)
        f.unload()
        self.assertFalse(f.loaded)
        self.assertIsNone(f._model)


if __name__ == "__main__":
    unittest.main()
