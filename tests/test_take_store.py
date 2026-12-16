"""Uploaded-take persistence on the director's /transcribe intake
(``save_recordings``): the raw blob stored as-is + JSON sidecar
carrying intake metadata, the gate report and the STT trace — for
the sync and the ``forward=1`` paths.

Run: .venv/bin/python -m unittest tests.test_take_store -v
"""

import asyncio
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")

from bluedirector import server, take_store
from bluedirector.take_intake import TakeIntake

REPORT_SPEECH = {
    "speech_detected": True,
    "speech_ms": 500,
    "total_ms": 1000,
    "segments": [{"start_ms": 100, "end_ms": 600}],
}
REPORT_SILENCE = {
    "speech_detected": False,
    "speech_ms": 0,
    "total_ms": 1000,
    "segments": [],
}
TRACE = {
    "engine": "stt-service",
    "model": "mlx-community/whisper-large-v3-turbo",
    "prompt": "Devin, Claude, Blue Secretary",
    "language_hint": "es",
    "timing_ms": {"vad": 3, "whisper": 120, "roundtrip": 130},
}


class FakeTranscriber:
    enabled = True
    service_url = "http://stt:8773"
    base_prompt = ""

    def __init__(self, result, detect=None):
        self.result = result
        self.detect_result = detect
        self.calls = 0
        self.blobs = []
        self.content_types = []
        self.prompt_overrides = []

    def detect_speech(self, data, content_type=None):
        self.blobs.append(data)
        self.content_types.append(content_type)
        return self.detect_result

    def transcribe_blob(self, data, language=None, content_type=None,
                        prompt=None, trace=None, prompt_override=None):
        self.calls += 1
        self.blobs.append(data)
        self.content_types.append(content_type)
        self.prompt_overrides.append(prompt_override)
        if trace is not None:
            # Like the real client: trace on success, ``error`` on
            # failure (the routing stamps ``primary_error``).
            if self.result is None:
                trace["error"] = "service down"
            else:
                trace.update(json.loads(json.dumps(TRACE)))
        return self.result


class FakeCloud:
    """groq_stt.GroqStt stand-in — the director's cloud engine."""

    def __init__(self, result=("hola", "es", None)):
        self.result = result

    def transcribe_blob(self, data, content_type=None, language=None,
                        prompt=None, trace=None):
        if trace is not None:
            trace.update(engine="groq", model="whisper-large-v3-turbo")
        return self.result


class FakeBus:
    """The intake's two sinks: submit_prompt (the director's
    ``_submit_prompt``) and emit (EventBus.emit)."""

    def __init__(self):
        self.submitted = []
        self.emitted = []

    def submit_prompt(self, text, source, turn_id, submitter,
                      conversation=None, stt=None):
        self.submitted.append((text, source, turn_id, submitter,
                               conversation, stt))
        return {"turn_id": turn_id, "queued": False}

    def emit(self, type, **payload):
        self.emitted.append((type, payload))


def _request(content_type="audio/webm;codecs=opus"):
    return SimpleNamespace(headers={"content-type": content_type})


def _post(**kw):
    """Drive the director's async endpoint synchronously."""
    return asyncio.run(server.transcribe(**kw))


class BlobExtensionTest(unittest.TestCase):
    def test_content_type_wins(self):
        self.assertEqual(
            take_store.blob_extension("audio/ogg;codecs=opus", b""), ".ogg"
        )
        self.assertEqual(
            take_store.blob_extension("audio/webm;codecs=opus", b""),
            ".webm",
        )
        self.assertEqual(take_store.blob_extension("audio/mp4", b""), ".mp4")
        self.assertEqual(take_store.blob_extension("audio/wav", b""), ".wav")

    def test_magic_bytes_fallback(self):
        ext = take_store.blob_extension
        octet = "application/octet-stream"
        self.assertEqual(ext(octet, b"OggS\x00\x02"), ".ogg")
        self.assertEqual(ext(octet, b"\x1aE\xdf\xa3\x01"), ".webm")
        self.assertEqual(ext(None, b"RIFF\x00\x00\x00\x00WAVE"), ".wav")
        self.assertEqual(ext(None, b"\x00\x00\x00\x18ftypM4A "), ".mp4")
        self.assertEqual(ext(None, b"garbage"), ".bin")


class UploadPersistenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(
            lambda: shutil.rmtree(self.tmp, True)
        )
        self._saved_state = dict(server.api.state._state)
        self.addCleanup(self._restore_state)

    def _restore_state(self):
        server.api.state._state.clear()
        server.api.state._state.update(self._saved_state)

    def _wire(self, result, save=True, detect=None):
        tr = FakeTranscriber(result, detect=detect)
        bus = FakeBus()
        takes = TakeIntake(
            tr,
            submit_prompt=bus.submit_prompt,
            emit=bus.emit,
            recordings_dir=self.tmp,
        )
        takes.save_recordings = save
        st = server.api.state
        st.takes = takes
        st.sessions = SimpleNamespace(resolve=lambda ref: ref)
        st.secretary = SimpleNamespace(conversation_version=7)
        return tr, bus

    def _files(self):
        return sorted(p.name for p in self.tmp.iterdir())

    def _sidecar(self):
        (path,) = [
            p for p in self.tmp.iterdir()
            if p.suffix == ".json"
        ]
        return json.loads(path.read_text())

    def test_flag_off_writes_nothing(self):
        self._wire(("hola", "es", REPORT_SPEECH), save=False)
        out = _post(
            request=_request(), data=b"\x1aE\xdf\xa3blob",
            language="es", forward=0, client_id="web-1",
            origin=None, conversation=None, prompt=None,
        )
        self.assertEqual(out["transcript"], "hola")
        self.assertEqual(self._files(), [])

    def test_sync_take_saved_with_outcome_and_trace(self):
        tr, _bus = self._wire(("hola.", "es", REPORT_SPEECH))
        blob = b"\x1aE\xdf\xa3webm-bytes"
        out = _post(
            request=_request("audio/webm;codecs=opus"), data=blob,
            language="es", forward=0, client_id="web-1",
            origin="browser", conversation=None, prompt=None,
        )
        # The response stays the client contract — no trace leak,
        # just the engine identity slice.
        self.assertNotIn("trace", out)
        self.assertEqual(out["engine"], "stt-service")
        self.assertTrue(out["speech_detected"])
        # The director brokers: the EXACT upload bytes reached STT —
        # no decode on this host.
        self.assertIs(tr.blobs[0], blob)
        self.assertEqual(
            tr.content_types[0], "audio/webm;codecs=opus"
        )
        files = self._files()
        # Store-as-is: the raw blob + the sidecar, no decoded wav.
        self.assertEqual(len(files), 2, files)
        raw = next(f for f in files if ".upload." in f)
        self.assertTrue(raw.endswith(".upload.webm"))
        self.assertEqual((self.tmp / raw).read_bytes(), blob)

        meta = self._sidecar()
        self.assertEqual(meta["kind"], "upload")
        self.assertEqual(meta["client_id"], "web-1")
        self.assertEqual(meta["origin"], "browser")
        self.assertFalse(meta["forward"])
        self.assertEqual(meta["language"], "es")
        self.assertEqual(meta["upload"]["bytes"], len(blob))
        self.assertEqual(meta["upload"]["file"], raw)
        self.assertEqual(
            meta["upload"]["content_type"], "audio/webm;codecs=opus"
        )
        # Duration lands at finish() — the decoded length is only
        # known from the gate report once the verdict is back.
        self.assertEqual(meta["duration_ms"], 1000)
        oc = meta["outcome"]
        self.assertEqual(oc["transcript"], "hola.")
        self.assertEqual(oc["language"], "es")
        self.assertIsNone(oc["reason"])
        self.assertTrue(oc["speech_detected"])
        self.assertEqual(oc["speech_ms"], 500)
        self.assertEqual(oc["total_ms"], 1000)
        self.assertEqual(oc["segments"], REPORT_SPEECH["segments"])
        self.assertEqual(meta["stt"]["engine"], "stt-service")
        self.assertEqual(meta["stt"]["model"], TRACE["model"])
        self.assertEqual(meta["stt"]["prompt"], TRACE["prompt"])

    def test_sync_no_speech_take_records_reason(self):
        self._wire(("", None, REPORT_SILENCE))
        out = _post(
            request=_request("audio/ogg"), data=b"OggSxx",
            language=None, forward=0, client_id=None,
            origin=None, conversation=None, prompt=None,
        )
        self.assertFalse(out["speech_detected"])
        self.assertEqual(out["transcript"], "")
        meta = self._sidecar()
        self.assertEqual(meta["outcome"]["reason"], "no_speech")
        self.assertFalse(meta["outcome"]["speech_detected"])

    def test_forward_take_saved_and_finished_in_thread(self):
        tr, bus = self._wire(
            ("", None, REPORT_SILENCE), detect=REPORT_SPEECH
        )
        resp = _post(
            request=_request("audio/ogg;codecs=opus"), data=b"OggSphone",
            language="es", forward=1, client_id="android-1",
            origin="com.watch", conversation="2026-11-27#001",
            prompt=None,
        )
        self.assertEqual(resp.status_code, 202)
        ack = json.loads(resp.body)
        turn_id = ack["turn_id"]
        self.assertEqual(ack["ref"], "2026-11-27#001")
        self.assertEqual(ack["conversation_version"], 7)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            meta = self._sidecar()
            if "outcome" in meta:
                break
            time.sleep(0.01)
        self.assertTrue(meta["forward"])
        self.assertEqual(meta["client_id"], "android-1")
        self.assertEqual(meta["origin"], "com.watch")
        self.assertEqual(meta["conversation"], "2026-11-27#001")
        self.assertEqual(meta["turn_id"], turn_id)
        self.assertEqual(meta["outcome"]["reason"], "no_speech")
        self.assertEqual(meta["outcome"]["total_ms"], 1000)
        self.assertEqual(meta["stt"]["engine"], "stt-service")
        self.assertTrue(
            any(f.endswith(".upload.ogg") for f in self._files())
        )
        # The gate verdict still closes the take for the uploader —
        # and the notice says which engine judged it.
        self.assertEqual(bus.emitted[0][1]["reason"], "no_speech")
        self.assertEqual(
            bus.emitted[0][1]["stt"], {"engine": "stt-service"}
        )

    def test_forward_preflight_silence_rejects_synchronously(self):
        """The detect-speech preflight rejects a silence-only take
        before any turn exists — 422, no prompt, no notice, the
        sidecar records the no_speech verdict."""
        tr, bus = self._wire(
            ("hola", "es", REPORT_SPEECH), detect=REPORT_SILENCE
        )
        with self.assertRaises(server.HTTPException) as ctx:
            _post(
                request=_request(), data=b"OggSsilence",
                language=None, forward=1, client_id="android-1",
                origin=None, conversation=None, prompt=None,
            )
        self.assertEqual(ctx.exception.status_code, 422)
        # The gate ran service-side — the detail names the engine.
        self.assertEqual(ctx.exception.detail["engine"], "stt-service")
        self.assertIn("no speech", ctx.exception.detail["message"])
        self.assertEqual(tr.calls, 0)  # Whisper never ran
        self.assertEqual(bus.submitted, [])
        self.assertEqual(bus.emitted, [])
        meta = self._sidecar()
        self.assertTrue(meta["forward"])
        self.assertEqual(meta["outcome"]["reason"], "no_speech")
        self.assertEqual(meta["stt"]["engine"], "stt-service")

    def test_stt_failure_recorded(self):
        self._wire(None)
        with self.assertRaises(server.HTTPException) as ctx:
            _post(
                request=_request(), data=b"\x1aE\xdf\xa3x",
                language=None, forward=0, client_id=None,
                origin=None, conversation=None, prompt=None,
            )
        # No engine served the take — no engine field on the error.
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertNotIn("engine", ctx.exception.detail)
        meta = self._sidecar()
        self.assertEqual(meta["outcome"]["reason"], "no_transcript")
        self.assertIsNone(meta["outcome"]["transcript"])

    def test_sync_fallback_response_reports_groq(self):
        """Service call fails + ``stt.fallback: groq`` — the sync
        response says Groq served the take, with ``fallback_from``/
        ``primary_error`` explaining the cloud detour."""
        self._wire(None)
        server.api.state.takes.cloud = FakeCloud(
            ("groq text", "en", None)
        )
        out = _post(
            request=_request(), data=b"\x1aE\xdf\xa3x",
            language="es", forward=0, client_id=None,
            origin=None, conversation=None, prompt=None,
        )
        self.assertEqual(out["transcript"], "groq text")
        self.assertEqual(out["engine"], "groq")
        self.assertEqual(out["fallback_from"], "stt-service")
        self.assertIn("service down", out["primary_error"])

    def test_sync_prompt_override_reaches_stt(self):
        """``?prompt=`` rides the call as ``prompt_override`` — the
        transcriber replaces its base prompt verbatim for the call."""
        tr, _bus = self._wire(("hola", "es", REPORT_SPEECH))
        out = _post(
            request=_request(), data=b"\x1aE\xdf\xa3x",
            language="es", forward=0, client_id=None,
            origin=None, conversation=None,
            prompt="Punctuation: none.",
        )
        self.assertEqual(out["transcript"], "hola")
        self.assertEqual(tr.prompt_overrides, ["Punctuation: none."])

    def test_sync_no_prompt_sends_no_override(self):
        tr, _bus = self._wire(("hola", "es", REPORT_SPEECH))
        _post(
            request=_request(), data=b"\x1aE\xdf\xa3x",
            language=None, forward=0, client_id=None,
            origin=None, conversation=None, prompt=None,
        )
        self.assertEqual(tr.prompt_overrides, [None])

    def test_sync_blank_prompt_is_no_override(self):
        """Whitespace/empty ``?prompt=`` keeps the configured base
        prompt — same as absent."""
        tr, _bus = self._wire(("hola", "es", REPORT_SPEECH))
        _post(
            request=_request(), data=b"\x1aE\xdf\xa3x",
            language=None, forward=0, client_id=None,
            origin=None, conversation=None, prompt="   ",
        )
        self.assertEqual(tr.prompt_overrides, [None])

    def test_forward_prompt_override_reaches_stt(self):
        """The ``forward=1`` path passes ``?prompt=`` through to the
        background transcription too."""
        tr, _bus = self._wire(
            ("hola", "es", REPORT_SPEECH), detect=REPORT_SPEECH
        )
        resp = _post(
            request=_request(), data=b"OggSphone",
            language="es", forward=1, client_id="android-1",
            origin=None, conversation=None,
            prompt="Punctuation: none.",
        )
        self.assertEqual(resp.status_code, 202)
        deadline = time.monotonic() + 5
        while not tr.prompt_overrides and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(tr.prompt_overrides, ["Punctuation: none."])


class TranscriberTraceTest(unittest.TestCase):
    """The trace out-param: service trace merged + round trip; a
    cloud-fallback take (director routing) fills the same fields from
    its Groq call plus the fallback marks."""

    def test_remote_merges_service_trace(self):
        from bluedirector.voice.stt import Transcriber

        t = Transcriber({"service_url": "http://stt:8773"})
        resp = mock.Mock()
        resp.json.return_value = {
            "text": "hola", "language": "es", **REPORT_SPEECH,
            "trace": {"engine": "stt-service", "model": "m",
                      "prompt": "p", "timing_ms": {"vad": 1}},
        }
        trace: dict = {}
        with mock.patch(
            "bluedirector.voice.stt.httpx.post", return_value=resp
        ):
            out = t.transcribe_array(
                np.zeros(16, np.float32), trace=trace
            )
        self.assertEqual(out, ("hola", "es", REPORT_SPEECH))
        self.assertEqual(trace["model"], "m")
        self.assertEqual(trace["service_url"], "http://stt:8773")
        self.assertIn("roundtrip", trace["timing_ms"])
        self.assertEqual(trace["timing_ms"]["vad"], 1)

    def test_groq_fallback_trace(self):
        """Service down + ``stt.fallback: groq`` — the DIRECTOR's
        take routing (``TakeIntake.transcribe_take``) lands on Groq;
        the trace carries the fallback marks + the groq fields."""
        from bluedirector import groq_stt
        from bluedirector.take_intake import TakeIntake
        from bluedirector.voice import stt

        t = stt.Transcriber(
            {"service_url": "http://stt:8773", "language": "es"}
        )
        t._post_transcribe = mock.Mock(side_effect=OSError("down"))
        cloud, primary = groq_stt.cloud_engine(
            {"fallback": "groq", "language": "es"}
        )
        intake = TakeIntake(t, cloud=cloud, cloud_primary=primary)
        fake_groq = mock.MagicMock()
        fake_groq.return_value.audio.transcriptions.create.return_value = (
            SimpleNamespace(text=" hola ", language="es")
        )
        trace: dict = {}
        with mock.patch.dict(
            "sys.modules", {"groq": SimpleNamespace(Groq=fake_groq)}
        ):
            out = intake.transcribe_take(b"webm-blob", trace=trace)
        self.assertEqual(out, ("hola", "es", None))
        self.assertEqual(trace["engine"], "groq")
        self.assertEqual(trace["model"], groq_stt.GROQ_MODEL)
        self.assertEqual(trace["fallback_from"], "stt-service")
        self.assertIn("OSError", trace["primary_error"])
        self.assertEqual(trace["language_hint"], "es")
        self.assertEqual(trace["prompt"], t.base_prompt)
        self.assertFalse(trace["vad"]["ran"])
        self.assertIn("groq", trace["timing_ms"])


if __name__ == "__main__":
    unittest.main()
