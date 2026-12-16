"""Unit tests for bluedirector.take_intake (TakeIntake): the director's
uploaded-take orchestration — background STT → prompt for remote-mic
takes (``POST /transcribe?forward=1``) and the ``notice`` that closes
drops.

Run: uv run python -m unittest discover -s tests -v
"""

import time
import unittest
from unittest import mock

from bluedirector.take_intake import TakeIntake

BLOB = b"\x1aE\xdf\xa3blob"


class FakeTranscriber:
    """The service-side Transcriber's contract as TakeIntake uses it:
    ``enabled``/``service_url``/``base_prompt`` config attrs,
    ``transcribe_blob`` and ``detect_speech``."""

    enabled = True
    service_url = "http://stt:8773"
    base_prompt = ""

    def __init__(self, result=("hola", "es", None), detect=None):
        self.result = result
        self.detect_result = detect
        self.blob_calls = []     # (data, language, content_type)
        self.override_calls = []
        self.detect_calls = 0

    def transcribe_blob(self, data, language=None, content_type=None,
                        prompt=None, trace=None, prompt_override=None):
        self.blob_calls.append((data, language, content_type))
        self.override_calls.append(prompt_override)
        if trace is not None:
            # Like the real client: engine stamps on success, the
            # failure lands as ``error`` for the director's routing.
            if self.result is None:
                trace["error"] = "service down"
            else:
                trace.setdefault("engine", "stt-service")
        return self.result

    def detect_speech(self, _data, content_type=None):
        self.detect_calls += 1
        return self.detect_result


class FakeCloud:
    """groq_stt.GroqStt stand-in: the director's cloud engine."""

    def __init__(self, result=("hola", "es", None)):
        self.result = result
        self.calls = []  # (data, content_type, language, prompt)

    def transcribe_blob(self, data, content_type=None, language=None,
                        prompt=None, trace=None):
        self.calls.append((data, content_type, language, prompt))
        if trace is not None:
            trace.update(engine="groq", model="whisper-large-v3-turbo")
        return self.result


class FakeSink:
    """submit_prompt + emit stand-ins: the intake's two outputs."""

    def __init__(self):
        self.submitted = []  # (text, source, turn_id, submitter[, conv])
        self.stt = []        # the stt kwarg per submit_prompt call
        self.emitted = []    # (type, payload)

    def submit_prompt(self, text, source, turn_id, submitter,
                      conversation=None, stt=None):
        self.stt.append(stt)
        if conversation:
            self.submitted.append(
                (text, source, turn_id, submitter, conversation)
            )
        else:
            self.submitted.append((text, source, turn_id, submitter))
        return {"turn_id": turn_id, "queued": False}

    def emit(self, type, **payload):
        self.emitted.append((type, payload))


def _intake(transcriber=None, sink=None):
    s = sink or FakeSink()
    return TakeIntake(
        transcriber or FakeTranscriber(),
        submit_prompt=s.submit_prompt,
        emit=s.emit,
    ), s


def _wait(cond, timeout=5):
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.01)


class ForwardTakeTest(unittest.TestCase):
    """forward_take: background STT → conversation prompt. No turn
    handler, no local rendering — the requester holds the turn_id;
    failures close as a stored notice."""

    def test_transcript_submits_prompt_with_source(self):
        sink = FakeSink()
        tr = FakeTranscriber(("hola", "es", None))
        intake, _ = _intake(tr, sink)
        intake.forward_take(
            BLOB, "es", "android-client", "t-fwd"
        )
        _wait(lambda: sink.submitted)
        self.assertEqual(
            sink.submitted,
            [("hola", "android-client", "t-fwd", "android-client")],
        )
        self.assertEqual(tr.blob_calls, [(BLOB, "es", None)])

    def test_conversation_pins_the_prompt(self):
        sink = FakeSink()
        tr = FakeTranscriber(("hola", "es", None))
        intake, _ = _intake(tr, sink)
        intake.forward_take(
            BLOB, "es", "android-client", "t-fwd",
            "2026-11-18#002",
        )
        _wait(lambda: sink.submitted)
        self.assertEqual(
            sink.submitted,
            [
                (
                    "hola",
                    "android-client",
                    "t-fwd",
                    "android-client",
                    "2026-11-18#002",
                )
            ],
        )

    def test_prompt_override_reaches_transcriber(self):
        """``?prompt=`` on the upload rides the forwarded take as a
        per-request whisper prompt override (``prompt_override``)."""
        sink = FakeSink()
        tr = FakeTranscriber(("hola", "es", None))
        intake, _ = _intake(tr, sink)
        intake.forward_take(
            BLOB, "es", "android-client", "t-fwd",
            prompt="punctuation: plain",
        )
        _wait(lambda: tr.override_calls)
        self.assertEqual(tr.override_calls, ["punctuation: plain"])
        _wait(lambda: sink.submitted)

    def test_no_prompt_override_is_none(self):
        tr = FakeTranscriber(("hola", "es", None))
        intake, _ = _intake(tr, FakeSink())
        intake.forward_take(
            BLOB, None, "remote", "t-fwd"
        )
        _wait(lambda: tr.override_calls)
        self.assertEqual(tr.override_calls, [None])

    def test_no_transcript_drops_turn(self):
        sink = FakeSink()
        tr = FakeTranscriber(None)
        intake, _ = _intake(tr, sink)
        intake.forward_take(
            BLOB, None, "remote", "t-fwd"
        )
        _wait(lambda: tr.blob_calls)
        time.sleep(0.05)  # settle — the submit leg must not run
        self.assertEqual(sink.submitted, [])
        # The requester learns its turn will never be answered.
        self.assertEqual(
            sink.emitted,
            [
                (
                    "notice",
                    {
                        "turn_id": "t-fwd",
                        "source": "remote",
                        "source_kind": "user",
                        "reason": "no_transcript",
                        "text": "The take had no speech to transcribe.",
                    },
                )
            ],
        )

    def test_empty_transcript_drops_turn(self):
        sink = FakeSink()
        tr = FakeTranscriber(("", "es", None))
        intake, _ = _intake(tr, sink)
        intake.forward_take(
            BLOB, None, "remote", "t-fwd"
        )
        _wait(lambda: tr.blob_calls)
        time.sleep(0.05)
        self.assertEqual(sink.submitted, [])

    def test_no_speech_report_drops_turn(self):
        """The service's silence gate rejected the take — the
        requester gets a stored `no_speech` notice, no prompt."""
        sink = FakeSink()
        report = {
            "speech_detected": False,
            "speech_ms": 0,
            "total_ms": 500,
            "segments": [],
        }
        tr = FakeTranscriber(("", None, report))
        intake, _ = _intake(tr, sink)
        intake.forward_take(
            BLOB, None, "remote", "t-fwd"
        )
        _wait(lambda: tr.blob_calls)
        time.sleep(0.05)
        self.assertEqual(sink.submitted, [])
        self.assertEqual(
            sink.emitted,
            [
                (
                    "notice",
                    {
                        "turn_id": "t-fwd",
                        "source": "remote",
                        "source_kind": "user",
                        "reason": "no_speech",
                        "text": "The take had no speech to transcribe.",
                        "stt": {"engine": "stt-service"},
                    },
                )
            ],
        )

    def test_no_submitter_drops_turn(self):
        """No submit_prompt wired (a minimal test intake): the take
        still transcribes and closes as a drop."""
        tr = FakeTranscriber(("hola", "es", None))
        intake = TakeIntake(tr, submit_prompt=None, emit=None)
        intake.forward_take(
            BLOB, None, "remote", "t-fwd"
        )
        _wait(lambda: tr.blob_calls)
        self.assertEqual(tr.blob_calls, [(BLOB, None, None)])

    def test_blob_forwarded_verbatim_with_content_type(self):
        """The director brokers: the exact upload bytes reach the
        transcriber — payload identity — with the request's content
        type alongside for the service's decode path."""
        sink = FakeSink()
        tr = FakeTranscriber(("hola", "es", None))
        intake, _ = _intake(tr, sink)
        blob = b"OggSbytes"
        intake.forward_take(
            blob, None, "remote", "t-fwd",
            content_type="audio/ogg;codecs=opus",
        )
        _wait(lambda: tr.blob_calls)
        self.assertEqual(
            tr.blob_calls, [(blob, None, "audio/ogg;codecs=opus")]
        )
        self.assertIs(tr.blob_calls[0][0], blob)

    def test_engine_rides_the_submitted_prompt(self):
        """The trace's engine identity reaches the turn: the intake
        hands ``stt`` to submit_prompt, which forwards it onto the
        turn's ``speech_assign``/``turn_end`` events."""
        sink = FakeSink()
        tr = FakeTranscriber(("hola", "es", None))
        intake, _ = _intake(tr, sink)
        intake.forward_take(BLOB, "es", "remote", "t-fwd")
        _wait(lambda: sink.submitted)
        self.assertEqual(sink.stt, [{"engine": "stt-service"}])

    def test_cloud_fallback_engine_rides_the_prompt(self):
        """Service down + ``stt.fallback: groq``: the turn's ``stt``
        says Groq served the take and why the primary was skipped."""
        sink = FakeSink()
        tr = FakeTranscriber(None)  # service call fails
        intake, _ = _intake(tr, sink)
        intake.cloud = FakeCloud(("hola", "es", None))
        intake.forward_take(BLOB, "es", "remote", "t-fwd")
        _wait(lambda: sink.submitted)
        (stt,) = sink.stt
        self.assertEqual(stt["engine"], "groq")
        self.assertEqual(stt["fallback_from"], "stt-service")
        self.assertIn("service down", stt["primary_error"])


class DropTakeTest(unittest.TestCase):
    """drop_take: the stored notice that closes a take rejected
    before/without a transcript."""

    def test_emits_notice_with_reason_and_ref(self):
        sink = FakeSink()
        intake, _ = _intake(sink=sink)
        intake.drop_take(
            "android-1", "t-9", "2026-11-18#002", reason="no_speech"
        )
        self.assertEqual(
            sink.emitted,
            [
                (
                    "notice",
                    {
                        "turn_id": "t-9",
                        "source": "android-1",
                        "source_kind": "user",
                        "reason": "no_speech",
                        "text": "The take had no speech to transcribe.",
                        "ref": "2026-11-18#002",
                    },
                )
            ],
        )

    def test_no_conversation_omits_ref(self):
        sink = FakeSink()
        intake, _ = _intake(sink=sink)
        intake.drop_take("android-1", "t-9")
        _type, payload = sink.emitted[0]
        self.assertEqual(payload["reason"], "no_transcript")
        self.assertNotIn("ref", payload)

    def test_stt_fields_ride_the_notice(self):
        """The engine identity is a companion field on the drop
        notice — present only when the trace named an engine."""
        sink = FakeSink()
        intake, _ = _intake(sink=sink)
        intake.drop_take(
            "android-1", "t-9",
            stt={"engine": "groq", "fallback_from": "stt-service"},
        )
        _type, payload = sink.emitted[0]
        self.assertEqual(
            payload["stt"],
            {"engine": "groq", "fallback_from": "stt-service"},
        )

    def test_no_emit_is_noop(self):
        intake = TakeIntake(FakeTranscriber(), emit=None)
        intake.drop_take("android-1", "t-9")  # must not raise


class CloudRoutingTest(unittest.TestCase):
    """transcribe_take: THE local-vs-cloud decision — the director
    routes takes to the STT service or Groq per stt.model /
    stt.fallback (wired as cloud / cloud_primary)."""

    def test_service_result_wins_over_cloud(self):
        cloud = FakeCloud(("groq", "en", None))
        tr = FakeTranscriber(("hola", "es", None))
        intake, _ = _intake(tr)
        intake.cloud = cloud
        out = intake.transcribe_take(BLOB)
        self.assertEqual(out, ("hola", "es", None))
        self.assertEqual(tr.blob_calls, [(BLOB, None, None)])
        self.assertEqual(cloud.calls, [])

    def test_gate_rejection_is_not_cloud_retried(self):
        """A service answer that is a gate REJECTION
        (``("", None, report)``) is a verdict — the cloud never
        re-judges it."""
        cloud = FakeCloud()
        report = {"speech_detected": False}
        tr = FakeTranscriber(("", None, report))
        intake, _ = _intake(tr)
        intake.cloud = cloud
        out = intake.transcribe_take(BLOB)
        self.assertEqual(out, ("", None, report))
        self.assertEqual(cloud.calls, [])

    def test_service_down_falls_back_to_cloud(self):
        """Service call returns nothing (transport failure) → Groq,
        with fallback marks on the trace."""
        cloud = FakeCloud(("groq!", "en", None))
        tr = FakeTranscriber(None)
        intake, _ = _intake(tr)
        intake.cloud = cloud
        trace: dict = {}
        out = intake.transcribe_take(
            BLOB, content_type="audio/webm", trace=trace
        )
        self.assertEqual(out, ("groq!", "en", None))
        self.assertEqual(
            cloud.calls, [(BLOB, "audio/webm", None, None)]
        )
        self.assertEqual(trace["fallback_from"], "stt-service")
        self.assertEqual(trace["engine"], "groq")

    def test_unconfigured_service_goes_straight_to_cloud(self):
        """service_url unset → no service post at all, Groq serves
        the take."""
        cloud = FakeCloud(("groq!", "en", None))
        tr = FakeTranscriber()
        tr.service_url = ""
        intake, _ = _intake(tr)
        intake.cloud = cloud
        trace: dict = {}
        out = intake.transcribe_take(BLOB, trace=trace)
        self.assertEqual(out, ("groq!", "en", None))
        self.assertEqual(tr.blob_calls, [])
        self.assertEqual(
            trace["primary_error"], "stt.service_url not configured"
        )

    def test_cloud_primary_skips_the_service(self):
        """``stt.model: groq`` — cloud-only takes: the service is
        never consulted."""
        cloud = FakeCloud(("groq!", "en", None))
        tr = FakeTranscriber(("hola", "es", None))
        intake = TakeIntake(
            tr, cloud=cloud, cloud_primary=True
        )
        out = intake.transcribe_take(BLOB, prompt="custom style")
        self.assertEqual(out, ("groq!", "en", None))
        self.assertEqual(tr.blob_calls, [])
        self.assertEqual(cloud.calls[0][3], "custom style")

    def test_no_cloud_returns_none_on_failure(self):
        tr = FakeTranscriber(None)
        intake, _ = _intake(tr)
        self.assertIsNone(intake.transcribe_take(BLOB))

    def test_disabled_transcriber_no_engines(self):
        tr = FakeTranscriber(("hola", "es", None))
        tr.enabled = False
        intake = TakeIntake(
            tr, cloud=FakeCloud(), cloud_primary=True
        )
        self.assertIsNone(intake.transcribe_take(BLOB))

    def test_base_prompt_rides_the_cloud_call(self):
        """No ``?prompt=`` override → the configured base prompt is
        what Groq gets."""
        cloud = FakeCloud()
        tr = FakeTranscriber(None)
        tr.base_prompt = "Devin, Claude"
        intake, _ = _intake(tr)
        intake.cloud = cloud
        intake.transcribe_take(BLOB)
        self.assertEqual(cloud.calls[0][3], "Devin, Claude")

    def test_preflight_degrades_to_none_with_cloud(self):
        """Service dead + cloud configured → preflight is
        inconclusive (Groq has no gate), not a 503."""
        tr = FakeTranscriber()
        tr.detect_speech = mock.Mock(side_effect=RuntimeError("down"))
        intake, _ = _intake(tr)
        intake.cloud = FakeCloud()
        self.assertIsNone(intake.preflight(BLOB))

    def test_preflight_skipped_on_cloud_primary(self):
        tr = FakeTranscriber(detect={"speech_detected": False})
        intake = TakeIntake(tr, cloud=FakeCloud(), cloud_primary=True)
        self.assertIsNone(intake.preflight(BLOB))
        self.assertEqual(tr.detect_calls, 0)

    def test_forwarded_take_uses_the_cloud(self):
        """forward_take goes through transcribe_take: a cloud-only
        config still submits the transcript as a prompt."""
        sink = FakeSink()
        cloud = FakeCloud(("hola", "es", None))
        tr = FakeTranscriber()
        intake = TakeIntake(
            tr, submit_prompt=sink.submit_prompt, emit=sink.emit,
            cloud=cloud, cloud_primary=True,
        )
        intake.forward_take(BLOB, None, "remote", "t-fwd")
        _wait(lambda: sink.submitted)
        self.assertEqual(
            sink.submitted,
            [("hola", "remote", "t-fwd", "remote")],
        )
        self.assertEqual(sink.stt, [{"engine": "groq"}])
        self.assertEqual(tr.blob_calls, [])


class PreflightTest(unittest.TestCase):
    """preflight: the STT service's detection-only check — a report
    on speech, None when inconclusive."""

    def test_passes_through_the_report(self):
        report = {"speech_detected": True, "speech_ms": 300}
        tr = FakeTranscriber(detect=report)
        intake, _ = _intake(tr)
        self.assertEqual(
            intake.preflight(BLOB, "audio/webm"), report
        )
        self.assertEqual(tr.detect_calls, 1)

    def test_blob_reaches_detect_verbatim(self):
        """Preflight posts the upload bytes as-is — the service
        decodes containers itself."""
        tr = FakeTranscriber(detect={"speech_detected": True})
        seen = []
        tr.detect_speech = lambda data, content_type=None: (
            seen.append((data, content_type)),
            {"speech_detected": True},
        )[1]
        intake, _ = _intake(tr)
        intake.preflight(BLOB, "audio/webm;codecs=opus")
        self.assertEqual(seen, [(BLOB, "audio/webm;codecs=opus")])

    def test_inconclusive_returns_none(self):
        tr = FakeTranscriber(detect=None)
        intake, _ = _intake(tr)
        self.assertIsNone(intake.preflight(BLOB))

    def test_failure_raises(self):
        tr = FakeTranscriber()
        tr.detect_speech = mock.Mock(side_effect=RuntimeError("down"))
        intake, _ = _intake(tr)
        with self.assertRaises(RuntimeError):
            intake.preflight(BLOB)


if __name__ == "__main__":
    unittest.main()
