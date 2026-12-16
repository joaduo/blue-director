"""Unit tests for the intake split after the decode move:

- ``voice.decode.decode_f32`` — the ffmpeg container → f32le decode
  the STT service runs (local callers: corpus replay);
- ``Transcriber.transcribe_blob`` — posts the upload VERBATIM (the
  director never decodes);
- ``groq_stt.GroqStt`` — the director's cloud engine, shipping blobs
  as files (Groq reads containers natively).

Run: uv run python -m unittest discover -s tests -v
"""

import io
import shutil
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np
import soundfile as sf

from bluedirector import groq_stt
from bluedirector.voice import config, decode
from bluedirector.voice.stt import Transcriber


def wav_bytes(seconds: float = 1.0) -> bytes:
    buf = io.BytesIO()
    sf.write(
        buf,
        np.zeros(int(config.SAMPLE_RATE * seconds), dtype=np.float32),
        config.SAMPLE_RATE,
        format="WAV",
        subtype="PCM_16",
    )
    return buf.getvalue()


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
class DecodeBlobTest(unittest.TestCase):
    def test_decode_wav_returns_16k_mono_f32(self):
        audio = decode.decode_f32(wav_bytes(2.0))
        self.assertIsNotNone(audio)
        self.assertEqual(audio.dtype, np.float32)
        self.assertAlmostEqual(
            len(audio) / config.SAMPLE_RATE, 2.0, places=1
        )

    def test_decode_garbage_returns_none(self):
        self.assertIsNone(decode.decode_f32(b"not audio at all"))

    def test_decode_empty_returns_none(self):
        self.assertIsNone(decode.decode_f32(b""))


class TranscribeBlobTest(unittest.TestCase):
    def setUp(self):
        self.t = Transcriber(
            {"enabled": True, "service_url": "http://stt:1"}
        )

    def test_disabled_returns_none(self):
        t = Transcriber({"enabled": False})
        self.assertIsNone(t.transcribe_blob(wav_bytes()))

    def test_posts_blob_verbatim(self):
        """No decode on this host — the upload's exact bytes and its
        declared content type ride the service POST."""
        blob = wav_bytes()
        captured = {}

        def post(body, ctype, language=None, prompt=None, trace=None):
            captured.update(
                body=body, ctype=ctype, language=language, prompt=prompt
            )
            return ("ok", "es", None)

        self.t._post_transcribe = post
        out = self.t.transcribe_blob(
            blob, language="es", content_type="audio/wav",
            prompt_override="custom style",
        )
        self.assertEqual(out, ("ok", "es", None))
        self.assertIs(captured["body"], blob)
        self.assertEqual(captured["ctype"], "audio/wav")
        self.assertEqual(captured["language"], "es")
        # The per-request override is sent verbatim, like
        # transcribe_array's — never composed onto the base prompt.
        self.assertEqual(captured["prompt"], "custom style")

    def test_default_content_type_is_octet_stream(self):
        captured = {}
        self.t._post_transcribe = (
            lambda body, ctype, **kw: captured.update(ctype=ctype)
            or ("ok", None, None)
        )
        self.t.transcribe_blob(wav_bytes())
        self.assertEqual(captured["ctype"], "application/octet-stream")

    def test_service_failure_returns_none_with_error_trace(self):
        """No cloud here — the failure is logged + traced (``error``)
        for the director's routing to stamp ``primary_error``."""
        t = Transcriber(
            {"enabled": True, "service_url": "http://stt:1"}
        )
        t._post_transcribe = mock.Mock(side_effect=OSError("down"))
        trace: dict = {}
        self.assertIsNone(t.transcribe_blob(b"\x00" * 32, trace=trace))
        self.assertIn("OSError", trace["error"])


class GroqSttTest(unittest.TestCase):
    """``groq_stt.GroqStt`` — the director's cloud engine: blobs go to
    Groq as files (no local decode), the trace mirrors the service
    path's fields."""

    def _fake_groq(self, text=" hola ", language="es"):
        fake = mock.MagicMock()
        fake.return_value.audio.transcriptions.create.return_value = (
            SimpleNamespace(text=text, language=language)
        )
        return mock.patch.dict(
            "sys.modules", {"groq": SimpleNamespace(Groq=fake)}
        ), fake

    def test_blob_ships_as_file_with_extension(self):
        """The container goes to Groq as-is — the file suffix (from
        the content type / magic) tells it the format."""
        cloud = groq_stt.GroqStt({"language": "es"})
        seen = {}

        def spy(path, language=None, prompt=None, trace=None):
            seen["suffix"] = path.suffix
            seen["content"] = path.read_bytes()
            return ("ok", "es", None)

        cloud.transcribe_file = spy
        blob = wav_bytes()
        out = cloud.transcribe_blob(blob, content_type="audio/wav")
        self.assertEqual(out, ("ok", "es", None))
        self.assertEqual(seen["suffix"], ".wav")
        self.assertEqual(seen["content"], blob)

    def test_groq_call_and_trace(self):
        cloud = groq_stt.GroqStt({"language": "es"})
        ctx, fake = self._fake_groq()
        trace: dict = {}
        with ctx:
            out = cloud.transcribe_blob(
                b"\x1aE\xdf\xa3bytes", content_type="audio/webm",
                prompt="custom style", trace=trace,
            )
        self.assertEqual(out, ("hola", "es", None))
        create = fake.return_value.audio.transcriptions.create
        _, kwargs = create.call_args
        self.assertEqual(kwargs["model"], groq_stt.GROQ_MODEL)
        self.assertEqual(kwargs["language"], "es")
        self.assertEqual(kwargs["prompt"], "custom style")
        self.assertTrue(kwargs["file"][0].endswith(".webm"))
        self.assertEqual(trace["engine"], "groq")
        self.assertEqual(trace["model"], groq_stt.GROQ_MODEL)
        self.assertFalse(trace["vad"]["ran"])
        self.assertIn("groq", trace["timing_ms"])

    def test_groq_failure_returns_none(self):
        fake = mock.MagicMock()
        fake.return_value.audio.transcriptions.create.side_effect = (
            OSError("api down")
        )
        cloud = groq_stt.GroqStt({})
        trace: dict = {}
        with mock.patch.dict(
            "sys.modules", {"groq": SimpleNamespace(Groq=fake)}
        ):
            self.assertIsNone(
                cloud.transcribe_blob(b"\x00" * 16, trace=trace)
            )
        self.assertIn("OSError", trace["error"])

    def test_cloud_engine_config(self):
        """stt.model/stt.fallback → (client, is_primary)."""
        client, primary = groq_stt.cloud_engine({"model": "groq"})
        self.assertIsNotNone(client)
        self.assertTrue(primary)
        client, primary = groq_stt.cloud_engine({})
        self.assertIsNotNone(client)
        self.assertFalse(primary)
        client, primary = groq_stt.cloud_engine({"fallback": "none"})
        self.assertIsNone(client)
        self.assertFalse(primary)


class NeedsDecodeTest(unittest.TestCase):
    """The service's intake sniff: declared type, then container
    magic, else the raw f32le contract."""

    def test_declared_type_decodes(self):
        self.assertTrue(decode.needs_decode("audio/ogg", b"\x00" * 8))
        self.assertTrue(decode.needs_decode("audio/webm", b"x"))
        self.assertFalse(
            decode.needs_decode("application/octet-stream", b"x")
        )
        self.assertFalse(decode.needs_decode(None, b"plain f32 bytes"))

    def test_magic_sniff_on_undeclared(self):
        self.assertTrue(decode.needs_decode(None, b"OggS\x00\x02"))
        self.assertTrue(decode.needs_decode(None, b"\x1aE\xdf\xa3xxx"))
        self.assertTrue(
            decode.needs_decode(None, b"RIFF\x00\x00\x00\x00WAVEfmt")
        )
        self.assertTrue(
            decode.needs_decode(None, b"\x00\x00\x00\x18ftypM4A ")
        )
        self.assertFalse(decode.needs_decode(None, b"\x00" * 64))


if __name__ == "__main__":
    unittest.main()
