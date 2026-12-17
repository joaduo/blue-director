"""Unit tests for the shared STT service (WhisperEngine + HTTP app)
and the Transcriber's service_url remote path.

Run: uv run python -m unittest discover -s tests -v
"""

import importlib.util
import io
import os
import shutil
import time
import unittest
from unittest import mock

import numpy as np

from bluedirector.voice import config, stt_app
from bluedirector.voice.whisper_engine import WhisperEngine, decode_params
from bluedirector.voice.stt import Transcriber


def _forbid_real_whisper(test: unittest.TestCase) -> None:
    """Class-level patch that fails the test if any unmocked
    ``_engine_transcribe`` call runs — the unit suite is hermetic:
    no Hugging Face repo resolution, no model download, no mlx
    import. Engines under test install an instance-level mock that
    shadows this patch."""
    p = mock.patch.object(
        WhisperEngine, "_engine_transcribe",
        side_effect=AssertionError(
            "real transcription reached — mock the engine's "
            "_engine_transcribe (the STT unit suite is hermetic)"
        ),
    )
    p.start()
    test.addCleanup(p.stop)


def _wav_blob(seconds: float = 0.25, amp: float = 0.1) -> "tuple[bytes, np.ndarray]":
    """A real WAV container + the decoded 16 kHz mono f32 it's
    expected to produce."""
    import soundfile as sf

    audio = np.full(
        int(config.SAMPLE_RATE * seconds), amp, dtype=np.float32
    )
    buf = io.BytesIO()
    sf.write(
        buf, audio, config.SAMPLE_RATE,
        format="WAV", subtype="PCM_16",
    )
    return buf.getvalue(), audio


class RemoteTranscriberTest(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop(config.STT_URL_ENV_VAR, None)
        self.addCleanup(self.env.stop)

    def test_service_url_from_config(self):
        t = Transcriber(
            {"enabled": True, "service_url": "http://127.0.0.1:8773/"}
        )
        self.assertEqual(t.service_url, "http://127.0.0.1:8773")

    def test_service_url_env_wins(self):
        with mock.patch.dict(
            os.environ,
            {config.STT_URL_ENV_VAR: "http://10.0.0.1:9000"},
        ):
            t = Transcriber(
                {"enabled": True, "service_url": "http://127.0.0.1:8773"}
            )
        self.assertEqual(t.service_url, "http://10.0.0.1:9000")

    def test_no_service_url_is_empty(self):
        t = Transcriber({"enabled": True})
        self.assertEqual(t.service_url, "")

    def test_remote_post_body_and_params(self):
        t = Transcriber(
            {
                "enabled": True,
                "service_url": "http://stt:8773",
                "language": "es",
            }
        )
        audio = np.zeros(config.SAMPLE_RATE, dtype=np.float32)
        resp = mock.Mock()
        resp.json.return_value = {"text": "hola", "language": "es"}
        with mock.patch(
            "bluedirector.voice.stt.httpx.post", return_value=resp
        ) as post:
            out = t._transcribe_remote(audio, prompt="ctx")
        self.assertEqual(out, ("hola", "es", None))
        _, kwargs = post.call_args
        self.assertEqual(kwargs["params"]["language"], "es")
        self.assertEqual(kwargs["params"]["prompt"], "ctx")
        self.assertEqual(len(kwargs["content"]), audio.nbytes)

    def test_remote_response_carries_vad_report(self):
        t = Transcriber(
            {"enabled": True, "service_url": "http://stt:8773"}
        )
        audio = np.zeros(config.SAMPLE_RATE, dtype=np.float32)
        report = {
            "speech_detected": True,
            "speech_ms": 500,
            "total_ms": 1000,
            "segments": [{"start_ms": 0, "end_ms": 500}],
        }
        resp = mock.Mock()
        resp.json.return_value = {
            "text": "hola", "language": "es", **report,
        }
        with mock.patch(
            "bluedirector.voice.stt.httpx.post", return_value=resp
        ):
            out = t._transcribe_remote(audio)
        self.assertEqual(out, ("hola", "es", report))

    def test_array_routes_to_remote(self):
        t = Transcriber(
            {"enabled": True, "service_url": "http://stt:8773"}
        )
        audio = np.zeros(config.SAMPLE_RATE, dtype=np.float32)
        t._transcribe_remote = mock.Mock(return_value=("ok", None, None))
        self.assertEqual(t.transcribe_array(audio), ("ok", None, None))
        t._transcribe_remote.assert_called_once()

    def test_no_service_url_fails(self):
        """service_url is required — there is no in-process whisper."""
        t = Transcriber({"enabled": True})
        audio = np.zeros(config.SAMPLE_RATE, dtype=np.float32)
        with self.assertRaises(RuntimeError):
            t._transcribe_remote(audio)
        self.assertIsNone(t.transcribe_array(audio))

    def test_remote_failure_returns_none_no_cloud(self):
        """A dead service means None — this client carries NO cloud
        fallback any more: the satellite is service-only and the
        local-vs-cloud routing for takes is the director's
        ``TakeIntake`` job."""
        for cfg in (
            {"enabled": True, "service_url": "http://stt:8773"},
            {
                "enabled": True,
                "service_url": "http://stt:8773",
                "fallback": "groq",  # takes-only routing key — ignored here
            },
        ):
            t = Transcriber(cfg)
            audio = np.zeros(config.SAMPLE_RATE, dtype=np.float32)
            t._transcribe_remote = mock.Mock(side_effect=OSError("down"))
            trace: dict = {}
            self.assertIsNone(t.transcribe_array(audio, trace=trace))
            self.assertIn("OSError", trace["error"])

    def test_detect_speech_posts_raw_audio(self):
        t = Transcriber(
            {"enabled": True, "service_url": "http://stt:8773"}
        )
        audio = np.zeros(config.SAMPLE_RATE, dtype=np.float32)
        report = {
            "speech_detected": True,
            "speech_ms": 500,
            "total_ms": 1000,
            "segments": [],
        }
        resp = mock.Mock()
        resp.status_code = 200
        resp.json.return_value = {**report, "trace": {"engine": "s"}}
        with mock.patch(
            "bluedirector.voice.stt.httpx.post", return_value=resp
        ) as post:
            out = t.detect_speech(audio)
        self.assertEqual(out, report)
        args, kwargs = post.call_args
        self.assertEqual(args[0], "http://stt:8773/detect-speech")
        self.assertEqual(len(kwargs["content"]), audio.nbytes)
        self.assertLessEqual(kwargs["timeout"], 60)

    def test_detect_speech_404_is_inconclusive(self):
        """An older service without the endpoint: no report, not an
        error — the caller decides what inconclusive means."""
        t = Transcriber(
            {"enabled": True, "service_url": "http://stt:8773"}
        )
        resp = mock.Mock()
        resp.status_code = 404
        with mock.patch(
            "bluedirector.voice.stt.httpx.post", return_value=resp
        ):
            self.assertIsNone(
                t.detect_speech(np.zeros(8, np.float32))
            )

    def test_detect_speech_no_url_raises(self):
        t = Transcriber({"enabled": True})
        with self.assertRaises(RuntimeError):
            t.detect_speech(np.zeros(8, np.float32))

    def test_detect_speech_posts_blob_verbatim(self):
        """A bytes body (a forwarded upload) is posted as-is — the
        service decodes containers; the caller's content type rides
        the request."""
        t = Transcriber(
            {"enabled": True, "service_url": "http://stt:8773"}
        )
        blob = b"OggSblob"
        report = {"speech_detected": True}
        resp = mock.Mock()
        resp.status_code = 200
        resp.json.return_value = {**report, "trace": {}}
        with mock.patch(
            "bluedirector.voice.stt.httpx.post", return_value=resp
        ) as post:
            out = t.detect_speech(blob, "audio/ogg;codecs=opus")
        self.assertEqual(out, report)
        _, kwargs = post.call_args
        self.assertIs(kwargs["content"], blob)
        self.assertEqual(
            kwargs["headers"]["Content-Type"], "audio/ogg;codecs=opus"
        )

    def test_detect_speech_no_report_is_inconclusive(self):
        """The gate didn't run service-side — no report keys means
        the take is inconclusive, not silent."""
        t = Transcriber(
            {"enabled": True, "service_url": "http://stt:8773"}
        )
        resp = mock.Mock()
        resp.status_code = 200
        resp.json.return_value = {"trace": {"vad": {"ran": False}}}
        with mock.patch(
            "bluedirector.voice.stt.httpx.post", return_value=resp
        ):
            self.assertIsNone(
                t.detect_speech(np.zeros(8, np.float32))
            )

    def test_array_prompt_override_replaces_base(self):
        """``prompt_override`` is sent verbatim — NOT composed on top
        of the configured ``base_prompt`` (the per-request override
        behind ``POST /transcribe?prompt=``)."""
        t = Transcriber(
            {"enabled": True, "service_url": "http://stt:8773"}
        )
        audio = np.zeros(config.SAMPLE_RATE, dtype=np.float32)
        t._transcribe_remote = mock.Mock(return_value=("ok", None, None))
        t.transcribe_array(audio, prompt_override="custom style")
        self.assertEqual(
            t._transcribe_remote.call_args.kwargs["prompt"],
            "custom style",
        )

    def test_array_no_override_composes_base(self):
        """Absent override keeps the existing semantics: caller
        ``prompt`` (VAD segment history) composes on top of the
        base; no caller prompt sends the base alone."""
        t = Transcriber(
            {"enabled": True, "service_url": "http://stt:8773"}
        )
        audio = np.zeros(config.SAMPLE_RATE, dtype=np.float32)
        t._transcribe_remote = mock.Mock(return_value=("ok", None, None))
        t.transcribe_array(audio)
        self.assertEqual(
            t._transcribe_remote.call_args.kwargs["prompt"],
            t.base_prompt,
        )
        t.transcribe_array(audio, prompt="prior text")
        self.assertEqual(
            t._transcribe_remote.call_args.kwargs["prompt"],
            f"{t.base_prompt} prior text",
        )

    def test_array_override_trace_records_effective_prompt(self):
        """The trace records the EFFECTIVE whisper prompt — the
        override, not the configured base."""
        t = Transcriber(
            {"enabled": True, "service_url": "http://stt:8773"}
        )
        audio = np.zeros(config.SAMPLE_RATE, dtype=np.float32)
        resp = mock.Mock()
        resp.json.return_value = {"text": "hola", "language": "es"}
        trace: dict = {}
        with mock.patch(
            "bluedirector.voice.stt.httpx.post", return_value=resp
        ) as post:
            t.transcribe_array(
                audio, prompt_override="custom style", trace=trace
            )
        self.assertEqual(
            post.call_args.kwargs["params"]["prompt"], "custom style"
        )
        self.assertEqual(trace["prompt"], "custom style")

    def test_vocabulary_unset_uses_defaults(self):
        t = Transcriber(
            {"enabled": True, "service_url": "http://stt:8773"}
        )
        self.assertEqual(
            t.base_prompt, "Devin, Claude, Blue Director"
        )

    def test_vocabulary_empty_replaces_defaults(self):
        """``vocabulary: []`` drops the built-in terms entirely —
        with ``initial_prompt`` the config controls the whole base
        prompt."""
        t = Transcriber(
            {
                "enabled": True,
                "service_url": "http://stt:8773",
                "initial_prompt": "speak slowly",
                "vocabulary": [],
            }
        )
        self.assertEqual(t.base_prompt, "speak slowly")

    def test_vocabulary_list_replaces_defaults(self):
        """A configured list IS the vocabulary — deduplicated, no
        built-ins merged in."""
        t = Transcriber(
            {
                "enabled": True,
                "service_url": "http://stt:8773",
                "vocabulary": ["Acme", "Acme", "Globex"],
            }
        )
        self.assertEqual(t.base_prompt, "Acme, Globex")

    def test_groq_model_key_does_not_reach_this_client(self):
        """``stt.model: groq`` (cloud-only takes) is a director
        routing decision — a Transcriber built from that config still
        posts to the service (the satellite is service-only)."""
        t = Transcriber(
            {
                "enabled": True,
                "model": "groq",
                "service_url": "http://stt:8773",
            }
        )
        audio = np.zeros(config.SAMPLE_RATE, dtype=np.float32)
        t._transcribe_remote = mock.Mock(
            return_value=("via service", "es", None)
        )
        self.assertEqual(
            t.transcribe_array(audio), ("via service", "es", None)
        )
        t._transcribe_remote.assert_called_once()


class DecodeParamsTest(unittest.TestCase):
    """``stt.whisper_*`` config parsing — the tuned defaults and the
    coercion rules behind ``WhisperEngine.decode_params``."""

    def test_defaults_are_the_tuned_values(self):
        self.assertEqual(
            decode_params({}),
            {
                "no_speech_threshold": 0.7,
                "logprob_threshold": -1.2,
                "compression_ratio_threshold": 2.0,
                "hallucination_silence_threshold": 1.5,
                "condition_on_previous_text": True,
            },
        )

    def test_null_falls_back_to_default(self):
        params = decode_params(
            {
                "whisper_no_speech_threshold": None,
                "whisper_temperature": None,
            }
        )
        self.assertEqual(params["no_speech_threshold"], 0.7)
        # null temperature stays OUT — mlx-whisper's own
        # failure-fallback tuple applies.
        self.assertNotIn("temperature", params)

    def test_overrides_coerce(self):
        params = decode_params(
            {
                "whisper_no_speech_threshold": 0.9,
                "whisper_logprob_threshold": -0.8,
                "whisper_compression_threshold": 3,
                "whisper_hallucination_silence_threshold": 2,
                "whisper_condition_on_previous_text": False,
            }
        )
        self.assertEqual(params["no_speech_threshold"], 0.9)
        self.assertEqual(params["logprob_threshold"], -0.8)
        self.assertEqual(params["compression_ratio_threshold"], 3.0)
        self.assertIsInstance(params["compression_ratio_threshold"], float)
        self.assertEqual(params["hallucination_silence_threshold"], 2.0)
        self.assertIs(params["condition_on_previous_text"], False)

    def test_temperature_scalar_and_list(self):
        self.assertEqual(
            decode_params({"whisper_temperature": 0.3})["temperature"],
            0.3,
        )
        self.assertEqual(
            decode_params({"whisper_temperature": [0, 0.5]})[
                "temperature"
            ],
            (0.0, 0.5),
        )


class WhisperEngineTest(unittest.TestCase):
    def _engine(self, idle=60.0, vad_filter=None):
        engine = WhisperEngine(
            model="m-test", idle_timeout_s=idle, vad_filter=vad_filter
        )
        engine._engine_transcribe = mock.Mock(
            return_value={"text": " hola ", "language": "es"}
        )
        return engine

    def _filter(self, loaded=False):
        f = mock.Mock()
        f.loaded = loaded
        return f

    def test_touch_stamps_idle_clock_without_loading(self):
        e = self._engine()
        e.touch()
        self.assertGreater(e._last_used, 0)
        self.assertFalse(e.loaded)

    def test_idle_timeout_drops_loaded_filter(self):
        """A filter take counts as activity; the shared idle clock
        releases the silero model even when whisper never loaded."""
        flt = self._filter(loaded=True)
        e = self._engine(idle=60.0, vad_filter=flt)
        e.touch()
        e._last_used = time.monotonic() - 61
        e._maybe_unload()
        flt.unload.assert_called_once()
        self.assertFalse(e.loaded)

    def test_nothing_loaded_no_unload(self):
        flt = self._filter(loaded=False)
        e = self._engine(idle=60.0, vad_filter=flt)
        e.touch()
        e._last_used = time.monotonic() - 61
        e._drop_model = mock.Mock()
        e._maybe_unload()
        e._drop_model.assert_not_called()
        flt.unload.assert_not_called()

    def test_drop_model_unloads_filter(self):
        flt = self._filter(loaded=True)
        e = self._engine(vad_filter=flt)
        e._loaded = True
        with e._lock:
            e._drop_model()
        flt.unload.assert_called_once()
        self.assertFalse(e.loaded)

    def test_transcribe_marks_loaded(self):
        e = self._engine()
        self.assertFalse(e.loaded)
        self.assertEqual(e.transcribe(np.zeros(8, np.float32)),
                         ("hola", "es"))
        self.assertTrue(e.loaded)
        self.assertGreater(e._last_used, 0)

    def test_batch_transcribe_arms_word_timestamps(self):
        """The batch path turns word_timestamps on whenever the
        hallucination-silence heuristic is armed (it is, by default) —
        the heuristic only runs under word timestamps."""
        e = self._engine()
        e.transcribe(np.zeros(8, np.float32))
        self.assertTrue(
            e._engine_transcribe.call_args.kwargs["word_timestamps"]
        )
        e._engine_transcribe.reset_mock()
        e.decode_params.pop("hallucination_silence_threshold")
        e.transcribe(np.zeros(8, np.float32))
        self.assertFalse(
            e._engine_transcribe.call_args.kwargs["word_timestamps"]
        )

    def test_stt_cfg_builds_decode_params(self):
        e = WhisperEngine(
            model="m-test",
            idle_timeout_s=0,
            stt_cfg={"whisper_logprob_threshold": -0.5},
        )
        self.assertEqual(e.decode_params["logprob_threshold"], -0.5)
        self.assertEqual(e.decode_params["no_speech_threshold"], 0.7)

    @unittest.skipUnless(
        importlib.util.find_spec("mlx_whisper"), "mlx_whisper required"
    )
    def test_engine_transcribe_passes_decode_params(self):
        """The tuned knobs land on the real mlx_whisper.transcribe
        call as kwargs — alongside the per-call language/prompt."""
        e = WhisperEngine(
            model="m-test",
            idle_timeout_s=0,
            stt_cfg={
                "whisper_logprob_threshold": -0.5,
                "whisper_temperature": 0.4,
            },
        )
        fake = mock.Mock(return_value={"text": "x", "language": "es"})
        with mock.patch("mlx_whisper.transcribe", fake):
            e._engine_transcribe(
                np.zeros(8, np.float32), language="es", prompt="p",
                word_timestamps=True,
            )
        kwargs = fake.call_args.kwargs
        self.assertEqual(kwargs["path_or_hf_repo"], "m-test")
        self.assertEqual(kwargs["language"], "es")
        self.assertEqual(kwargs["initial_prompt"], "p")
        self.assertTrue(kwargs["word_timestamps"])
        self.assertEqual(kwargs["logprob_threshold"], -0.5)
        self.assertEqual(kwargs["temperature"], 0.4)
        self.assertEqual(kwargs["no_speech_threshold"], 0.7)
        self.assertEqual(
            kwargs["condition_on_previous_text"], True
        )

    def test_maybe_unload_before_timeout_keeps_model(self):
        e = self._engine(idle=60.0)
        e.transcribe(np.zeros(8, np.float32))
        e._drop_model = mock.Mock()
        e._maybe_unload()
        e._drop_model.assert_not_called()
        self.assertTrue(e.loaded)

    def test_maybe_unload_after_timeout_drops_model(self):
        e = self._engine(idle=60.0)
        e.transcribe(np.zeros(8, np.float32))
        e._last_used = time.monotonic() - 61
        e._drop_model = mock.Mock()
        e._maybe_unload()
        e._drop_model.assert_called_once()

    def test_idle_zero_never_unloads(self):
        e = self._engine(idle=0)
        e.transcribe(np.zeros(8, np.float32))
        e._last_used = time.monotonic() - 9999
        e._drop_model = mock.Mock()
        e._maybe_unload()
        e._drop_model.assert_not_called()

    def test_reaper_thread_unloads(self):
        e = self._engine(idle=0.05)
        e.transcribe(np.zeros(8, np.float32))
        dropped = mock.Mock()
        e._drop_model = dropped
        e.start_reaper()
        self.addCleanup(e.shutdown)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not dropped.called:
            time.sleep(0.05)
        self.assertTrue(dropped.called)

    @unittest.skipUnless(
        importlib.util.find_spec("mlx_whisper"), "mlx_whisper required"
    )
    def test_drop_model_clears_holder(self):
        from mlx_whisper.transcribe import ModelHolder

        ModelHolder.model = object()
        ModelHolder.model_path = "x"
        e = self._engine()
        e._loaded = True
        e._drop_model()
        self.assertIsNone(ModelHolder.model)
        self.assertIsNone(ModelHolder.model_path)
        self.assertFalse(e.loaded)


class SttServiceHttpTest(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(
            os.environ,
            {
                stt_app.STT_MODEL_ENV_VAR: "m-test",
                stt_app.STT_IDLE_ENV_VAR: "0",
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        from fastapi.testclient import TestClient

        # Stub the gate + speaker verifier — tests shouldn't need the
        # real silero/speechbrain models.
        self.filter = mock.Mock()
        self.filter.loaded = False
        self.filter.filter.side_effect = lambda a: (a, None)
        self.verifier = mock.Mock()
        self.verifier.loaded = False
        with mock.patch.object(
            stt_app, "SpeechFilter", return_value=self.filter
        ), mock.patch.object(
            stt_app, "SpeakerVerifier", return_value=self.verifier
        ):
            self._client = TestClient(stt_app.api)
            self.client = self._client.__enter__()
        self.addCleanup(self._client.__exit__, None, None, None)
        _forbid_real_whisper(self)

    def test_health(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json(), {"ok": True, "model_loaded": False}
        )

    def test_status(self):
        r = self.client.get("/status")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["model"], "m-test")
        self.assertEqual(body["idle_timeout_s"], 0.0)
        self.assertFalse(body["model_loaded"])

    def test_transcribe_empty_audio_422(self):
        r = self.client.post("/transcribe", content=b"")
        self.assertEqual(r.status_code, 422)

    def test_transcribe_misaligned_raw_422(self):
        """An undeclared body that is neither a sniffed container nor
        4-byte-aligned f32le: 422, not a 500 — and whisper never runs."""
        engine = stt_app.api.state.engine
        engine._engine_transcribe = mock.Mock()
        r = self.client.post("/transcribe", content=b"\x00" * 6)
        self.assertEqual(r.status_code, 422)
        engine._engine_transcribe.assert_not_called()

    def test_transcribe_calls_engine(self):
        engine = stt_app.api.state.engine
        engine._engine_transcribe = mock.Mock(
            return_value={"text": "hola", "language": "es"}
        )
        audio = np.ones(64, dtype=np.float32)
        r = self.client.post(
            "/transcribe",
            content=audio.tobytes(),
            params={"language": "es", "prompt": "ctx"},
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        trace = body.pop("trace")
        self.assertEqual(body, {"text": "hola", "language": "es"})
        # The reproduction record: model, exact prompt, hint, timing.
        self.assertEqual(trace["engine"], "stt-service")
        self.assertEqual(trace["model"], "m-test")
        self.assertEqual(trace["prompt"], "ctx")
        self.assertEqual(trace["language_hint"], "es")
        self.assertEqual(
            trace["params"],
            {
                "language": "es",
                "initial_prompt": "ctx",
                **engine.decode_params,
            },
        )
        self.assertFalse(trace["vad"]["ran"])
        self.assertEqual(trace["audio_ms"], 4)
        self.assertIsInstance(trace["timing_ms"]["whisper"], int)
        args, kwargs = engine._engine_transcribe.call_args
        np.testing.assert_array_equal(args[0], audio)
        self.assertEqual(kwargs["language"], "es")
        self.assertEqual(kwargs["prompt"], "ctx")
        # The batch path arms word timestamps so the
        # hallucination-silence heuristic can run.
        self.assertTrue(kwargs["word_timestamps"])
        self.assertTrue(engine.loaded)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_transcribe_compressed_wav_blob(self):
        """A declared container (audio/wav): the service decodes
        service-side, the engine sees the decoded f32 take —
        ``trace.intake`` records the decoded path."""
        engine = stt_app.api.state.engine
        engine._engine_transcribe = mock.Mock(
            return_value={"text": "hola", "language": "es"}
        )
        blob, expected = _wav_blob(0.25, 0.1)
        r = self.client.post(
            "/transcribe",
            content=blob,
            headers={"Content-Type": "audio/wav"},
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        trace = body.pop("trace")
        self.assertEqual(body["text"], "hola")
        self.assertEqual(trace["intake"], "decoded")
        self.assertIsInstance(trace["timing_ms"]["decode"], int)
        args, _ = engine._engine_transcribe.call_args
        self.assertEqual(args[0].dtype, np.float32)
        np.testing.assert_allclose(
            args[0], expected, atol=1e-3
        )

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_transcribe_undeclared_container_magic_decodes(self):
        """No declared type (octet-stream): the RIFF magic still
        routes the blob through decode — browser uploads can omit
        the content type."""
        engine = stt_app.api.state.engine
        engine._engine_transcribe = mock.Mock(
            return_value={"text": "hola", "language": "es"}
        )
        blob, _expected = _wav_blob(0.25)
        r = self.client.post(
            "/transcribe",
            content=blob,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["trace"]["intake"], "decoded")

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_transcribe_undecodable_container_422(self):
        """A declared media type that ffmpeg can't read: 422, like
        the old director-side decode failure — not a 500."""
        engine = stt_app.api.state.engine
        engine._engine_transcribe = mock.Mock()
        r = self.client.post(
            "/transcribe",
            content=b"not an ogg stream at all",
            headers={"Content-Type": "audio/ogg"},
        )
        self.assertEqual(r.status_code, 422)
        engine._engine_transcribe.assert_not_called()

    def test_transcribe_raw_f32le_intake_unchanged(self):
        """Raw f32le (the internal contract) bypasses decode — the
        engine sees the exact posted samples."""
        engine = stt_app.api.state.engine
        engine._engine_transcribe = mock.Mock(
            return_value={"text": "hola", "language": "es"}
        )
        audio = np.linspace(-0.5, 0.5, 512, dtype=np.float32)
        r = self.client.post("/transcribe", content=audio.tobytes())
        self.assertEqual(r.status_code, 200)
        trace = r.json()["trace"]
        self.assertEqual(trace["intake"], "f32le")
        self.assertNotIn("decode", trace["timing_ms"])
        args, _ = engine._engine_transcribe.call_args
        np.testing.assert_array_equal(args[0], audio)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_detect_speech_compressed_intake(self):
        """/detect-speech shares the intake: a container blob decodes
        before the gate sees it."""
        blob, expected = _wav_blob(0.5, 0.3)
        seen = {}

        def filt(audio):
            seen["audio"] = audio
            return audio, {"speech_detected": True, "speech_ms": 10}

        self.filter.filter.side_effect = filt
        r = self.client.post(
            "/detect-speech",
            content=blob,
            headers={"Content-Type": "audio/wav"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["speech_detected"])
        self.assertEqual(r.json()["trace"]["intake"], "decoded")
        np.testing.assert_allclose(
            seen["audio"], expected, atol=1e-3
        )

    def test_vad_report_rides_response(self):
        engine = stt_app.api.state.engine
        engine._engine_transcribe = mock.Mock(
            return_value={"text": "hola", "language": "es"}
        )
        report = {
            "speech_detected": True,
            "speech_ms": 32,
            "total_ms": 64,
            "segments": [{"start_ms": 0, "end_ms": 32}],
        }
        trimmed = np.ones(32, dtype=np.float32)
        self.filter.filter.side_effect = lambda a: (trimmed, report)
        r = self.client.post(
            "/transcribe", content=np.ones(64, np.float32).tobytes()
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        trace = body.pop("trace")
        self.assertEqual(body, {"text": "hola", "language": "es", **report})
        self.assertTrue(trace["vad"]["ran"])
        self.assertEqual(trace["whisper_audio_ms"], 2)
        args, _ = engine._engine_transcribe.call_args
        np.testing.assert_array_equal(args[0], trimmed)

    def test_no_speech_short_circuits_whisper(self):
        engine = stt_app.api.state.engine
        engine._engine_transcribe = mock.Mock()
        report = {
            "speech_detected": False,
            "speech_ms": 0,
            "total_ms": 64,
            "segments": [],
        }
        self.filter.filter.side_effect = (
            lambda a: (a[:0], report)
        )
        r = self.client.post(
            "/transcribe", content=np.zeros(64, np.float32).tobytes()
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        trace = body.pop("trace")
        self.assertEqual(body, {"text": "", "language": None, **report})
        self.assertIsNone(trace["timing_ms"]["whisper"])
        engine._engine_transcribe.assert_not_called()

    def test_engine_error_is_500(self):
        engine = stt_app.api.state.engine
        engine._engine_transcribe = mock.Mock(
            side_effect=RuntimeError("boom")
        )
        r = self.client.post(
            "/transcribe", content=np.zeros(8, np.float32).tobytes()
        )
        self.assertEqual(r.status_code, 500)

    def test_detect_speech_returns_the_gate_report(self):
        report = {
            "speech_detected": True,
            "speech_ms": 32,
            "total_ms": 64,
            "segments": [{"start_ms": 0, "end_ms": 32}],
        }
        trimmed = np.ones(32, dtype=np.float32)
        self.filter.filter.side_effect = lambda a: (trimmed, report)
        engine = stt_app.api.state.engine
        engine._engine_transcribe = mock.Mock()
        r = self.client.post(
            "/detect-speech",
            content=np.ones(64, np.float32).tobytes(),
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        trace = body.pop("trace")
        self.assertEqual(body, report)
        self.assertTrue(trace["vad"]["ran"])
        # Detection only — Whisper never ran.
        engine._engine_transcribe.assert_not_called()
        self.assertIsInstance(trace["timing_ms"]["vad"], int)

    def test_detect_speech_gate_off_is_reportless(self):
        """Gate off (filter passthrough): the response carries only
        the trace — ``vad.ran`` is false."""
        engine = stt_app.api.state.engine
        engine._engine_transcribe = mock.Mock()
        r = self.client.post(
            "/detect-speech",
            content=np.ones(64, np.float32).tobytes(),
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertFalse(body["trace"]["vad"]["ran"])
        self.assertNotIn("speech_detected", body)
        engine._engine_transcribe.assert_not_called()

    def test_detect_speech_empty_audio_422(self):
        r = self.client.post("/detect-speech", content=b"")
        self.assertEqual(r.status_code, 422)

    def test_unload_endpoint(self):
        engine = stt_app.api.state.engine
        engine.unload = mock.Mock()
        r = self.client.post("/unload")
        self.assertEqual(r.status_code, 200)
        engine.unload.assert_called_once()


if __name__ == "__main__":
    unittest.main()
