"""STT corpus harness (bluedirector.voice.corpus): text metrics,
corpus discovery, the replay plumbing against a stubbed in-process
STT service — and, when ``STT_CORPUS_DIR`` points at a real corpus,
the full replay against the real silero gate + whisper.

Run: .venv/bin/python -m unittest tests.test_stt_corpus -v
Real corpus: STT_CORPUS_DIR=~/src/stt-corpus \
    .venv/bin/python -m unittest tests.test_stt_corpus -v
"""

import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import soundfile as sf

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")

from bluedirector.voice import config, corpus, stt_app


class TextMetricsTest(unittest.TestCase):
    def test_tokenize_splits_punctuation(self):
        self.assertEqual(
            corpus.tokenize("Hola, ¿qué tal?"),
            ["hola", ",", "¿", "qué", "tal", "?"],
        )
        self.assertEqual(corpus.tokenize("don't"), ["don't"])

    def test_wer_ignores_case_and_punctuation(self):
        self.assertEqual(corpus.wer("Hola, mundo.", "hola mundo"), 0.0)
        self.assertAlmostEqual(
            corpus.wer("uno dos tres cuatro", "uno tres cuatro cinco"),
            0.5,
        )
        self.assertEqual(corpus.wer("", ""), 0.0)
        self.assertEqual(corpus.wer("", "hallucination"), 1.0)

    def test_punct_diff_substitution_missing_spurious(self):
        pd = corpus.punct_diff(
            "Hola, qué tal. Bien.", "Hola. qué, tal Bien."
        )
        self.assertEqual(pd.ref_marks, 3)
        self.assertEqual(
            pd.errors, ["hola [,→.]", "qué [+,]", "tal [-.]"]
        )

    def test_punct_diff_ignores_word_errors(self):
        pd = corpus.punct_diff("Uno, dos.", "Uno, tres.")
        self.assertEqual(pd.errors, [])

    def test_punct_diff_clean(self):
        pd = corpus.punct_diff("Vale.", "vale.")
        self.assertEqual((pd.ref_marks, pd.errors), (1, []))


def _wav(path: Path, seconds=0.5, value=0.0):
    sf.write(
        path,
        np.full(int(config.SAMPLE_RATE * seconds), value, np.float32),
        config.SAMPLE_RATE,
        subtype="PCM_16",
    )


class DiscoveryTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_sibling_and_shared_expected_and_sidecar(self):
        _wav(self.root / "a.wav")
        (self.root / "a.expected.json").write_text(
            json.dumps({"speech_detected": False, "reference_text": ""})
        )
        (self.root / "a.json").write_text(
            json.dumps({"stt": {"prompt": "live prompt"}})
        )
        (self.root / "a.upload.ogg").write_bytes(b"OggS")
        sub = self.root / "take-2"
        sub.mkdir()
        _wav(sub / "audio.wav")
        (sub / "expected.json").write_text(
            json.dumps({"speech_detected": True, "reference_text": "Hi."})
        )
        _wav(self.root / "b.wav")  # unannotated
        entries = {e.name: e for e in corpus.discover(self.root)}
        self.assertEqual(
            sorted(entries), ["a", "b", "take-2/audio"]
        )
        self.assertFalse(entries["a"].expected["speech_detected"])
        self.assertEqual(
            entries["a"].sidecar["stt"]["prompt"], "live prompt"
        )
        self.assertEqual(entries["a"].audio.name, "a.wav")
        self.assertTrue(entries["take-2/audio"].expected["speech_detected"])
        self.assertIsNone(entries["b"].expected)

    def test_raw_source_prefers_upload_blob(self):
        _wav(self.root / "a.wav")
        (self.root / "a.upload.webm").write_bytes(b"x")
        (e,) = corpus.discover(self.root, source="raw")
        self.assertEqual(e.audio.name, "a.upload.webm")

    def test_upload_only_take_discovers(self):
        """Store-as-is takes: the ``*.upload.*`` blob + sidecar, no
        wav sibling — decoded locally at replay."""
        (self.root / "t.upload.ogg").write_bytes(b"OggSfake")
        (self.root / "t.json").write_text(
            json.dumps({"kind": "upload"})
        )
        (self.root / "t.expected.json").write_text(
            json.dumps({"speech_detected": True})
        )
        (e,) = corpus.discover(self.root)
        self.assertEqual(e.name, "t")
        self.assertEqual(e.audio.name, "t.upload.ogg")
        self.assertTrue(e.expected["speech_detected"])
        self.assertEqual(e.sidecar["kind"], "upload")

    def test_shared_expected_needs_single_take(self):
        _wav(self.root / "x.wav")
        _wav(self.root / "y.wav")
        (self.root / "expected.json").write_text(
            json.dumps({"speech_detected": True})
        )
        self.assertTrue(
            all(e.expected is None for e in corpus.discover(self.root))
        )


class ReplayParamsTest(unittest.TestCase):
    def test_annotation_beats_sidecar_beats_base(self):
        e = corpus.Entry(
            name="t", audio=Path("t.wav"),
            expected={"speech_detected": True, "prompt": "", "language": "en"},
            sidecar={"stt": {"prompt": "live", "language_hint": "es"}},
        )
        self.assertEqual(
            corpus._replay_params(e, {}, "auto"), (None, "en")
        )
        e.expected = {"speech_detected": True}
        self.assertEqual(
            corpus._replay_params(e, {}, "auto"), ("live", "es")
        )
        prompt, _ = corpus._replay_params(e, {}, "base")
        self.assertIn("Blue Secretary", prompt)
        self.assertEqual(
            corpus._replay_params(e, {}, "none"), (None, "es")
        )


class StubbedReplayTest(unittest.TestCase):
    """Replay plumbing end to end over the real in-process app, with
    the gate and whisper stubbed: loud samples are 'speech'."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        _wav(self.root / "silence.wav", value=0.0)
        (self.root / "silence.expected.json").write_text(
            json.dumps({"speech_detected": False, "reference_text": ""})
        )
        _wav(self.root / "noise.wav", value=0.01)
        (self.root / "noise.expected.json").write_text(
            json.dumps({"speech_detected": False, "reference_text": ""})
        )
        _wav(self.root / "speech.wav", value=0.5)
        (self.root / "speech.expected.json").write_text(
            json.dumps(
                {
                    "speech_detected": True,
                    "reference_text": "Hola, qué tal.",
                }
            )
        )

    def _filter(self, audio):
        total = round(audio.size * 1000 / config.SAMPLE_RATE)
        # "Noise" passes the stub gate: the gate-miss case.
        speech = bool(np.abs(audio).max() > 0.005)
        return audio, {
            "speech_detected": speech,
            "speech_ms": total if speech else 0,
            "total_ms": total,
            "segments": [{"start_ms": 0, "end_ms": total}] if speech else [],
        }

    def test_scores_gate_and_punctuation(self):
        flt = mock.Mock()
        flt.loaded = False
        flt.filter.side_effect = self._filter

        def whisper(audio, **_kw):
            loud = np.abs(audio).max() > 0.1
            return {
                "text": "Hola qué tal." if loud else "Gracias.",
                "language": "es",
            }

        with mock.patch.dict(
            os.environ,
            {stt_app.STT_MODEL_ENV_VAR: "m-test",
             stt_app.STT_IDLE_ENV_VAR: "0"},
        ), mock.patch.object(
            stt_app, "SpeechFilter", return_value=flt
        ):
            with corpus.InProcessService({}) as svc:
                stt_app.api.state.engine._engine_transcribe = (
                    mock.Mock(side_effect=whisper)
                )
                results = corpus.replay(
                    corpus.discover(self.root), svc, {}
                )
        by = {r.name: r for r in results}
        self.assertEqual(by["silence"].verdict, "ok")
        self.assertTrue(by["silence"].silence_signal_ok)
        self.assertFalse(by["silence"].whisper_ran)
        # Noise slipped through the gate and whisper hallucinated.
        self.assertEqual(by["noise"].verdict, "GATE-MISS")
        self.assertEqual(by["noise"].transcript, "Gracias.")
        sp = by["speech"]
        self.assertEqual(sp.verdict, "ok")
        self.assertEqual(sp.wer, 0.0)
        self.assertEqual(sp.punct_errors, ["hola [-,]"])
        table = corpus.summary_table(results)
        self.assertIn("GATE-MISS", table)
        self.assertIn("punct: hola [-,]", table)
        self.assertIn("gate-miss 1", table)


def _real_corpus():
    root = corpus.corpus_dir()
    if root is None or not root.is_dir():
        return None
    if not (
        importlib.util.find_spec("mlx_whisper")
        and importlib.util.find_spec("silero_vad")
    ):
        return None
    return root


@unittest.skipUnless(
    _real_corpus(),
    f"set {corpus.CORPUS_ENV_VAR} to a corpus dir (needs mlx_whisper "
    "+ silero_vad)",
)
class CorpusReplayTest(unittest.TestCase):
    """Full replay against the real gate + whisper. Asserts per take:
    the gate verdict matches the annotation and carries the report;
    an expected-silence take comes back as a usable silence take; WER
    / punctuation only when the annotation (or STT_CORPUS_MAX_WER)
    sets a bar — otherwise they're reported in the table."""

    @classmethod
    def setUpClass(cls):
        root = _real_corpus()
        cfg = corpus.stt_config()
        with corpus.InProcessService(cfg) as svc:
            cls.results = corpus.replay(corpus.discover(root), svc, cfg)
        print("\n" + corpus.summary_table(cls.results))

    def test_take_intake(self):
        annotated = [r for r in self.results if r.annotated]
        self.assertTrue(annotated, "no annotated takes in the corpus")
        for r in annotated:
            with self.subTest(take=r.name):
                self.assertIsNone(r.error)
                self.assertTrue(r.report_ok, "gate report missing")
                self.assertEqual(
                    r.speech_detected, r.expected_speech,
                    f"gate verdict ({r.transcript!r})",
                )
                if r.expected_speech is False:
                    self.assertTrue(
                        r.silence_signal_ok,
                        "silence take not surfaced as silence",
                    )
                if r.max_wer is not None:
                    self.assertLessEqual(r.wer, r.max_wer)
                if r.strict_punctuation:
                    self.assertEqual(r.punct_errors, [])


if __name__ == "__main__":
    unittest.main()
