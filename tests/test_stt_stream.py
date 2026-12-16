"""Unit tests for the shared STT service's WS /stream endpoint —
StreamSession segmentation + the socket plumbing.

The silero VAD is replaced by an energy-gate fake (VADIterator-shaped)
and whisper by a mocked engine — no torch/model/hardware needed.

Run: uv run python -m unittest tests.test_stt_stream -v
"""

import os
import queue
import threading
import time
import unittest
from unittest import mock

import numpy as np

from bluedirector.voice import config, stt_app
from bluedirector.voice.whisper_engine import WhisperEngine
from bluedirector.voice.opus import OpusStreamDecoder
from bluedirector.voice.streaming import transport as stream_transport
from bluedirector.voice.streaming.config import StreamConfig
from bluedirector.voice.streaming.session import StreamSession

SR = config.SAMPLE_RATE
WIN = StreamSession.WINDOW
FRAME_BYTES = stream_transport.STREAM_AUDIO_BLOCK * 4

try:
    import opuslib

    opuslib.Decoder(16000, 1)
    OPUS_OK = True
except Exception:
    OPUS_OK = False

PACKET_MS = 20
PACKET_SAMPLES = 16000 * PACKET_MS // 1000


def _packets(n: int) -> "list[bytes]":
    """``n`` real Opus packets of a 440 Hz sine, ``PACKET_MS`` each,
    16 kHz mono — encoded by libopus so the fixtures always match
    the decoder."""
    enc = opuslib.Encoder(16000, 1, opuslib.APPLICATION_VOIP)
    t = np.arange(PACKET_SAMPLES, dtype=np.float32) / 16000.0
    pcm = (0.3 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    return [
        enc.encode_float(pcm.tobytes(), PACKET_SAMPLES)
        for _ in range(n)
    ]


class FakeVad:
    """VADIterator-shaped energy gate: speech = rms > threshold,
    utterance ends after ``hang`` consecutive quiet windows. Returns
    ``(event, prob)`` tuples like the prob-tapped silero backend —
    boundaries are real sample indices so annotations exercise the
    stream clock."""

    def __init__(self, hang: int = 3, threshold: float = 0.05):
        self.hang = hang
        self.threshold = threshold
        self._open = False
        self._quiet = 0
        self._pos = 0

    def __call__(self, win):
        flat = np.asarray(win, dtype=np.float32).reshape(-1)
        rms = float(np.sqrt(np.mean(flat**2))) if flat.size else 0.0
        self._pos += flat.size
        if rms > self.threshold:
            self._quiet = 0
            if not self._open:
                self._open = True
                return {"start": self._pos - flat.size}, 0.9
            return None, 0.9
        self._quiet += 1
        if self._open and self._quiet >= self.hang:
            self._open = False
            return {"end": self._pos - self._quiet * flat.size}, 0.1
        return None, 0.1


def _block(seconds: float, amp: float = 0.0) -> np.ndarray:
    return np.full(int(SR * seconds), amp, dtype=np.float32)


def _engine(text="hola", language="es"):
    engine = WhisperEngine(model="m-test", idle_timeout_s=0)
    engine._engine_transcribe = mock.Mock(
        return_value={"text": text, "language": language}
    )
    return engine


def _feed(q, *blocks):
    for b in blocks:
        q.put((time.perf_counter(), b))


def _run_session(session, events, *blocks):
    q: "queue.Queue" = queue.Queue()
    t = threading.Thread(
        target=session.run, args=(q, events.append), daemon=True
    )
    t.start()
    _feed(q, *blocks)
    q.put((time.perf_counter(), None))
    t.join(timeout=10)
    return t


def _run_session_staged(session, events, *stages):
    """Like ``_run_session`` but waits for each stage's expected
    event type before feeding the next — the transcription worker
    drops queued partials for closed utterances, so closing audio
    must not race a partial that should be observed."""
    q: "queue.Queue" = queue.Queue()
    t = threading.Thread(
        target=session.run, args=(q, events.append), daemon=True
    )
    t.start()
    for blocks, expected in stages:
        _feed(q, *blocks)
        if expected is not None:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if any(e["type"] == expected for e in events):
                    break
                time.sleep(0.01)
    q.put((time.perf_counter(), None))
    t.join(timeout=10)
    return t


def _cfg(**over):
    cfg = {"stream_partial_min_s": 0.5, "stream_partial_interval_s": 1.0}
    cfg.update(over)
    return StreamConfig(cfg)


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


class StreamSessionTest(unittest.TestCase):
    def test_utterance_lifecycle(self):
        events: "list[dict]" = []
        engine = _engine()
        session = StreamSession(
            engine, _cfg(), vad=FakeVad()
        )
        t = _run_session_staged(
            session,
            events,
            ((_block(0.2), _block(1.5, 0.5)), "partial"),
            ((_block(0.5),), "final"),      # quiet: vad end
        )
        self.assertFalse(t.is_alive())
        kinds = [e["type"] for e in events]
        self.assertEqual(kinds[0], "start")
        self.assertIn("partial", kinds)
        self.assertEqual(kinds[-1], "final")
        final = events[-1]
        self.assertEqual(final["utterance"], 1)
        self.assertEqual(final["text"], "hola")
        self.assertEqual(final["language"], "es")
        self.assertEqual(final["reason"], "vad")
        self.assertIn("whisper_ms", final)
        self.assertIn("lag_ms", final)
        # The final pass sees the whole utterance (pad + speech + tail).
        audio = engine._engine_transcribe.call_args[0][0]
        self.assertGreater(audio.size, int(SR * 1.5))

    def test_annotations(self):
        """Finals carry the enriched segment annotations: VAD
        boundaries on the stream clock, pauses, confidence, energy,
        rate, language, question flag and word timings."""
        engine = _engine("¿hola?")
        engine._engine_transcribe = mock.Mock(
            return_value={
                "text": "¿hola?", "language": "es",
                "segments": [{
                    "words": [
                        {"word": " ¿hola?", "start": 0.3, "end": 0.8},
                    ],
                }],
            }
        )
        events: "list[dict]" = []
        session = StreamSession(
            engine, _cfg(), vad=FakeVad()
        )
        _run_session(
            session, events,
            _block(0.5),            # silence before the utterance
            _block(1.0, 0.5),       # speech
            _block(0.6),            # quiet: vad end
        )
        start = events[0]
        self.assertEqual(start["type"], "start")
        # The first utterance's pause_before is the leading silence.
        self.assertAlmostEqual(
            start["annotations"]["pause_before_ms"],
            start["annotations"]["start_ms"], delta=40,
        )
        final = [e for e in events if e["type"] == "final"][0]
        ann = final["annotations"]
        self.assertGreater(ann["start_ms"], 400)   # ~0.5s in
        self.assertLess(ann["start_ms"], 560)
        self.assertGreater(ann["end_ms"], 1300)    # speech ~0.5–1.5s
        self.assertLess(ann["end_ms"], 1700)
        self.assertGreater(ann["pause_before_ms"], 400)
        self.assertGreater(ann["pause_after_ms"], 0)
        self.assertGreater(ann["vad_conf"], 0.5)
        self.assertLessEqual(ann["vad_conf"], 1.0)
        self.assertGreater(ann["rms"], 0.1)
        self.assertGreater(ann["wps"], 0)
        self.assertEqual(ann["lang"], "es")
        self.assertTrue(ann["has_question_mark"])
        self.assertEqual(len(ann["words"]), 1)
        w = ann["words"][0]
        self.assertEqual(w["w"], "¿hola?")
        self.assertGreaterEqual(w["start_ms"], ann["start_ms"])
        self.assertLessEqual(w["end_ms"], ann["end_ms"])
        # word_timestamps was requested from whisper
        self.assertTrue(
            engine._engine_transcribe.call_args.kwargs[
                "word_timestamps"
            ]
        )
        # No speaker verifier wired — the fields are present, null;
        # queue_ms is always measured.
        self.assertIsNone(ann["speaker_ms"])
        self.assertGreaterEqual(ann["queue_ms"], 0)
        self.assertIsNone(ann["speaker"])
        self.assertIsNone(ann["speaker_score"])
        self.assertIsNone(ann["speaker_threshold"])

    def test_speaker_annotations(self):
        """With a verifier wired, the speaker fields ride every
        transcribed segment — classify gets the VAD-bounded speech
        audio, not the padded buffer."""
        speaker = mock.Mock()
        speaker.classify.return_value = {
            "speaker": "me",
            "speaker_score": 0.91,
            "speaker_threshold": 0.7,
        }
        events: "list[dict]" = []
        session = StreamSession(
            _engine(), _cfg(), vad=FakeVad(), speaker=speaker
        )
        _run_session(
            session, events,
            _block(0.5),            # silence before the utterance
            _block(1.0, 0.5),       # speech
            _block(0.6),            # quiet: vad end
        )
        final = [e for e in events if e["type"] == "final"][0]
        ann = final["annotations"]
        self.assertEqual(ann["speaker"], "me")
        self.assertEqual(ann["speaker_score"], 0.91)
        self.assertEqual(ann["speaker_threshold"], 0.7)
        # Per-stage timing rides the annotations.
        self.assertIsInstance(ann["speaker_ms"], int)
        self.assertGreaterEqual(ann["speaker_ms"], 0)
        self.assertIsInstance(ann["queue_ms"], int)
        self.assertGreaterEqual(ann["queue_ms"], 0)
        fed = speaker.classify.call_args[0][0]
        self.assertEqual(fed.dtype, np.float32)
        # Bounded to the ~1 s speech (start_ms..end_ms) — not the
        # ~1.8 s padded buffer with its preroll and silence tail.
        self.assertAlmostEqual(fed.size, SR, delta=1024)
        self.assertLess(fed.size, int(SR * 1.6))

    def test_speaker_failure_still_emits_nulls(self):
        """A verifier that raises can't kill the final event — the
        segment goes out with null speaker fields."""
        speaker = mock.Mock()
        speaker.classify.side_effect = RuntimeError("boom")
        events: "list[dict]" = []
        session = StreamSession(
            _engine(), _cfg(), vad=FakeVad(), speaker=speaker
        )
        _run_session(
            session, events, _block(1.0, 0.5), _block(0.6),
        )
        final = [e for e in events if e["type"] == "final"][0]
        self.assertEqual(final["text"], "hola")
        self.assertIsNone(final["annotations"]["speaker"])
        self.assertIsNone(final["annotations"]["speaker_score"])

    def test_pause_before_second_utterance(self):
        """The gap between two utterances lands on the second one's
        pause_before annotation."""
        events: "list[dict]" = []
        session = StreamSession(
            _engine(), _cfg(), vad=FakeVad(hang=2)
        )
        _run_session(
            session, events,
            _block(0.6, 0.5),       # utterance 1
            _block(0.5),            # quiet: end utt 1, gap
            _block(0.6, 0.5),       # utterance 2
            _block(0.5),            # end utt 2
        )
        starts = [e for e in events if e["type"] == "start"]
        self.assertEqual(len(starts), 2)
        gap = starts[1]["annotations"]["pause_before_ms"]
        self.assertGreater(gap, 300)
        finals = [e for e in events if e["type"] == "final"]
        self.assertEqual(
            finals[1]["annotations"]["pause_before_ms"], gap
        )

    def test_partial_annotations(self):
        events: "list[dict]" = []
        session = StreamSession(
            _engine(), _cfg(), vad=FakeVad()
        )
        _run_session_staged(
            session, events,
            ((_block(0.2), _block(1.5, 0.5)), "partial"),
            ((_block(0.5),), "final"),
        )
        partial = [e for e in events if e["type"] == "partial"][0]
        ann = partial["annotations"]
        self.assertGreater(ann["start_ms"], 0)
        self.assertGreater(ann["end_ms"], ann["start_ms"])
        self.assertIsNone(ann["pause_after_ms"])  # still open
        self.assertFalse(ann["has_question_mark"])

    def test_short_utterance_dropped(self):
        events: "list[dict]" = []
        engine = _engine()
        session = StreamSession(
            engine, _cfg(), vad=FakeVad(hang=1)
        )
        _run_session(
            session,
            events,
            _block(0.1, 0.5),   # opens the utterance
            _block(0.5),        # closes it (hang=1)
        )
        self.assertNotIn("final", [e["type"] for e in events])

    def test_close_flushes_open_utterance(self):
        events: "list[dict]" = []
        session = StreamSession(
            _engine(), _cfg(), vad=FakeVad(hang=99)
        )
        _run_session(session, events, _block(1.0, 0.5))
        self.assertEqual(events[-1]["type"], "final")
        self.assertEqual(events[-1]["reason"], "close")

    def test_max_utterance_caps(self):
        events: "list[dict]" = []
        session = StreamSession(
            _engine(),
            _cfg(stream_max_utterance_s=0.6),
            vad=FakeVad(hang=99),
        )
        _run_session(session, events, _block(1.5, 0.5))
        final = [e for e in events if e["type"] == "final"]
        self.assertEqual(final[0]["reason"], "max")

    def test_finals_chain_as_prompt(self):
        """Each utterance's final text becomes the next one's whisper
        prompt — the cross-utterance context."""
        engine = _engine("first")
        events: "list[dict]" = []
        session = StreamSession(
            engine, _cfg(), prompt="base", vad=FakeVad(hang=2)
        )
        _run_session(
            session,
            events,
            _block(1.0, 0.5),
            _block(0.3),          # end utterance 1
            _block(1.0, 0.5),     # utterance 2
            _block(0.5),          # end utterance 2 (via close flush)
        )
        calls = engine._engine_transcribe.call_args_list
        finals = [
            c for c in calls
            if "first" in (c.kwargs.get("prompt") or "")
        ]
        self.assertTrue(finals)  # utterance 2 saw utterance 1's text

    def test_vad_unavailable_emits_error(self):
        events: "list[dict]" = []
        session = StreamSession(_engine(), _cfg())
        session._new_vad = lambda: None  # silero backend missing
        q: "queue.Queue" = queue.Queue()
        session.run(q, events.append)
        self.assertEqual(
            events, [{"type": "error", "detail": "silero vad unavailable"}]
        )

    def test_finals_are_fifo(self):
        """Finals are the durable transcript: one worker draining a
        FIFO queue, so utterance N's final always precedes N+1's."""
        events: "list[dict]" = []
        session = StreamSession(
            _engine(), _cfg(), vad=FakeVad(hang=2)
        )
        _run_session(
            session,
            events,
            _block(0.6, 0.5),
            _block(0.4),        # vad end utt 1
            _block(0.6, 0.5),   # utt 2 — flushes on close
        )
        finals = [e for e in events if e["type"] == "final"]
        self.assertEqual([f["utterance"] for f in finals], [1, 2])
        self.assertEqual(finals[0]["reason"], "vad")
        self.assertEqual(finals[1]["reason"], "close")

    def test_queued_partial_for_closed_utterance_drops(self):
        """A stale partial loses to the final: a partial job the
        worker hasn't dequeued by the time its utterance closes is
        dropped — the closing final is what gets emitted."""
        release = threading.Event()
        entered = threading.Event()

        def transcribe(audio, **kw):
            entered.set()
            release.wait(10)
            return {"text": "hola", "language": "es"}

        engine = _engine()
        engine._engine_transcribe = mock.Mock(side_effect=transcribe)
        vad_calls = [0]
        inner = FakeVad(hang=2)

        def vad(win):
            vad_calls[0] += 1
            return inner(win)

        events: "list[dict]" = []
        session = StreamSession(
            engine,
            _cfg(
                stream_partial_min_s=0.1,
                stream_partial_interval_s=0.25,
            ),
            vad=vad,
        )
        q: "queue.Queue" = queue.Queue()
        t = threading.Thread(
            target=session.run, args=(q, events.append), daemon=True
        )
        t.start()
        # Utterance 1: its single partial occupies the worker.
        _feed(q, _block(0.05), _block(0.2, 0.5), _block(0.4))
        self.assertTrue(entered.wait(5))
        # Utterance 2 opens, queues its partial behind the blocked
        # worker, then closes — all before the worker can dequeue it.
        _feed(q, _block(0.6, 0.5), _block(0.5))
        total_windows = int((0.05 + 0.2 + 0.4 + 0.6 + 0.5) * SR) // WIN
        deadline = time.monotonic() + 5
        while vad_calls[0] < total_windows and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(vad_calls[0], total_windows)
        release.set()
        q.put((time.perf_counter(), None))
        t.join(timeout=10)
        self.assertFalse(t.is_alive())
        # Whether utterance 1's partial emitted before its close is a
        # real race — the pinned contract is utterance 2's queued
        # partial dropping once closed_utts has it.
        utt2 = [e["type"] for e in events if e.get("utterance") == 2]
        self.assertEqual(utt2, ["start", "final"])  # partial dropped
        finals = [e["utterance"] for e in events if e["type"] == "final"]
        self.assertEqual(finals, [1, 2])

    def test_transcribe_failure_on_final_emits_error(self):
        """A whisper exception on the final pass surfaces as an
        error event — the session ends cleanly, no final fabricated."""
        engine = _engine()
        engine._engine_transcribe = mock.Mock(
            side_effect=RuntimeError("boom")
        )
        events: "list[dict]" = []
        session = StreamSession(
            engine, _cfg(), vad=FakeVad()
        )
        t = _run_session(session, events, _block(0.8, 0.5), _block(0.5))
        self.assertFalse(t.is_alive())
        self.assertIn(
            {"type": "error", "detail": "transcription failed"}, events
        )
        self.assertNotIn("final", [e["type"] for e in events])


@unittest.skipUnless(OPUS_OK, "libopus not available on this system")
class OpusStreamDecoderTest(unittest.TestCase):
    """OpusStreamDecoder — the service's /stream?codec=opus packet
    intake: packets in, STREAM_AUDIO_BLOCK-sized f32le pieces out."""

    def test_packets_become_frame_sized_f32le(self):
        dec = OpusStreamDecoder(FRAME_BYTES)
        frames = []
        for pkt in _packets(7):  # 7 x 1280 B decoded -> 1 x 8192 B
            frames.extend(dec.feed(pkt))
        self.assertEqual(len(frames), 1)
        self.assertEqual(len(frames[0]), FRAME_BYTES)
        pcm = np.frombuffer(frames[0], dtype=np.float32)
        self.assertGreater(float(np.abs(pcm).max()), 0.05)

    def test_bad_packet_drops_without_raising(self):
        dec = OpusStreamDecoder(FRAME_BYTES)
        self.assertEqual(dec.feed(b"\xff\xfe\xfd\xfc"), [])
        self.assertEqual(dec.dropped, 1)
        # ... and the decoder still works afterwards.
        frames = []
        for pkt in _packets(7):
            frames.extend(dec.feed(pkt))
        self.assertEqual(len(frames), 1)

    def test_sub_frame_tail_waits_for_next_packet(self):
        """A 20 ms packet decodes to 1280 B — under one frame piece,
        so it is held until later packets complete a frame; nothing
        is emitted half-framed."""
        dec = OpusStreamDecoder(FRAME_BYTES)
        self.assertEqual(dec.feed(_packets(1)[0]), [])
        self.assertEqual(dec.feed(_packets(1)[0]), [])
        out = [f for p in _packets(5) for f in dec.feed(p)]
        self.assertEqual(len(out), 1)


class StreamEndpointTest(unittest.TestCase):
    """The WS plumbing — fake VAD + fake engine through TestClient."""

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

        self.filter = mock.Mock()
        self.filter.loaded = False
        self.filter.filter.side_effect = lambda a: (a, None)
        self.verifier = mock.Mock()
        self.verifier.loaded = False
        self.verifier.classify.return_value = {
            "speaker": None,
            "speaker_score": None,
            "speaker_threshold": None,
        }
        with mock.patch.object(
            stt_app, "SpeechFilter", return_value=self.filter
        ), mock.patch.object(
            stt_app, "SpeakerVerifier", return_value=self.verifier
        ):
            self._client = TestClient(stt_app.api)
            self.client = self._client.__enter__()
        self.addCleanup(self._client.__exit__, None, None, None)
        stt_app.api.state.stream_vad_factory = (
            lambda cfg: FakeVad()
        )
        self.addCleanup(
            setattr, stt_app.api.state, "stream_vad_factory", None
        )
        # Registered first so it stops LAST in cleanup: a session
        # still draining after the test can't reach real whisper.
        _forbid_real_whisper(self)
        # Endpoint engine with mocked transcription — the real
        # _engine_transcribe would resolve the m-test repo on
        # Hugging Face; every test in this class shares this seam.
        self.engine = stt_app.api.state.engine
        self.engine_mock = mock.Mock(
            return_value={"text": "hola", "language": "es"}
        )
        self.engine._engine_transcribe = self.engine_mock
        self.addCleanup(
            self.engine.__dict__.pop, "_engine_transcribe", None
        )

    def _collect_until(self, ws, kind, limit=20):
        seen = []
        for _ in range(limit):
            ev = ws.receive_json()
            seen.append(ev)
            if ev["type"] == kind:
                return seen
        return seen

    def test_partial_then_final_events(self):
        with self.client.websocket_connect("/stream") as ws:
            self.assertEqual(
                ws.receive_json(),
                {"type": "ready", "model": "m-test"},
            )
            ws.send_bytes(_block(0.2).tobytes())
            ws.send_bytes(_block(1.6, 0.5).tobytes())
            partial_seen = self._collect_until(ws, "partial")
            ws.send_bytes(_block(0.5).tobytes())
            seen = partial_seen + self._collect_until(ws, "final")
        kinds = [e["type"] for e in seen]
        self.assertIn("start", kinds)
        self.assertIn("partial", kinds)
        final = seen[-1]
        self.assertEqual(final["type"], "final")
        self.assertEqual(final["text"], "hola")

    def test_speaker_fields_ride_events(self):
        """The verifier the lifespan wired rides each session — the
        service's speaker annotations cross the socket."""
        self.verifier.classify.return_value = {
            "speaker": "other",
            "speaker_score": 0.21,
            "speaker_threshold": 0.7,
        }
        with self.client.websocket_connect("/stream") as ws:
            self.assertEqual(ws.receive_json()["type"], "ready")
            ws.send_bytes(_block(0.8, 0.5).tobytes())
            ws.send_bytes(_block(0.6).tobytes())
            seen = self._collect_until(ws, "final")
        final = seen[-1]
        self.assertEqual(final["type"], "final")
        self.assertEqual(final["annotations"]["speaker"], "other")
        self.assertEqual(
            final["annotations"]["speaker_score"], 0.21
        )
        self.assertTrue(self.verifier.classify.called)

    def test_vad_unavailable_event(self):
        stt_app.api.state.stream_vad_factory = lambda cfg: None
        with self.client.websocket_connect("/stream") as ws:
            self.assertEqual(ws.receive_json()["type"], "ready")
            self.assertEqual(
                ws.receive_json(),
                {"type": "error", "detail": "silero vad unavailable"},
            )

    def test_unknown_codec_errors_and_closes_1003(self):
        with self.client.websocket_connect("/stream?codec=mp3") as ws:
            self.assertEqual(
                ws.receive_json(),
                {"type": "error", "detail": "unsupported codec 'mp3'"},
            )
            msg = ws.receive()
        self.assertEqual(msg["type"], "websocket.close")
        self.assertEqual(msg["code"], 1003)

    def test_opus_unavailable_errors_and_closes_1011(self):
        """``?codec=opus`` on a host without libopus: an error event
        with the cause, then close 1011 — before ``ready``."""
        with mock.patch.object(
            stream_transport, "OpusStreamDecoder",
            side_effect=RuntimeError("libopus unavailable"),
        ), self.client.websocket_connect("/stream?codec=opus") as ws:
            self.assertEqual(
                ws.receive_json(),
                {"type": "error", "detail": "libopus unavailable"},
            )
            msg = ws.receive()
        self.assertEqual(msg["type"], "websocket.close")
        self.assertEqual(msg["code"], 1011)

    def test_disconnect_ends_session_threads(self):
        """Client disconnect with an open utterance: the intake
        sentinel flushes and stops the session — no stt-stream*
        threads linger after the socket closes."""
        with self.client.websocket_connect("/stream") as ws:
            self.assertEqual(ws.receive_json()["type"], "ready")
            ws.send_bytes(_block(0.8, 0.5).tobytes())  # open utterance
        deadline = time.monotonic() + 10
        while True:
            alive = [
                t.name for t in threading.enumerate()
                if t.name.startswith("stt-stream")
            ]
            if not alive or time.monotonic() > deadline:
                break
            time.sleep(0.05)
        self.assertEqual(alive, [])

    def test_concurrent_streams_have_separate_state(self):
        """Two /stream connections are two sessions: separate VAD
        instances, separate whisper prompts, separate utterance
        numbering — nothing is shared."""
        vads = []

        def factory(cfg):
            v = FakeVad(hang=2)
            vads.append(v)
            return v

        stt_app.api.state.stream_vad_factory = factory
        self.engine_mock.side_effect = lambda audio, **kw: {
            "text": f"prompt was {kw.get('prompt')!r}",
            "language": "es",
        }
        ws1 = self.client.websocket_connect("/stream?prompt=alpha")
        ws2 = self.client.websocket_connect("/stream?prompt=beta")
        with ws1, ws2:
            self.assertEqual(
                ws1.receive_json(), {"type": "ready", "model": "m-test"}
            )
            self.assertEqual(ws2.receive_json()["type"], "ready")
            for ws in (ws1, ws2):
                ws.send_bytes(_block(0.8, 0.5).tobytes())
                ws.send_bytes(_block(0.5).tobytes())
            f1 = self._collect_until(ws1, "final")[-1]
            f2 = self._collect_until(ws2, "final")[-1]
        self.assertEqual(f1["type"], "final")
        self.assertEqual(f2["type"], "final")
        self.assertEqual(f1["text"], "prompt was 'alpha'")
        self.assertEqual(f2["text"], "prompt was 'beta'")
        self.assertEqual(f1["utterance"], 1)
        self.assertEqual(f2["utterance"], 1)
        self.assertEqual(len(vads), 2)
        self.assertIsNot(vads[0], vads[1])

    def test_intake_drops_oldest_when_consumer_stalls(self):
        """The intake bound is measured in audio time: with the
        session's VAD deliberately slow, a burst of blocks overflows
        the queue — the oldest audio is evicted and the feed warns,
        instead of lag growing."""
        real_queue = stream_transport.DropOldestQueue
        made = []

        def factory(maxsize):
            q = real_queue(maxsize)
            made.append(q)
            return q

        class SlowVad(FakeVad):
            def __call__(self, win):
                time.sleep(0.05)
                return super().__call__(win)

        stt_app.api.state.stream_vad_factory = lambda cfg: SlowVad()
        # One message carrying ~6 s of audio = 48 intake blocks onto a
        # 16-block queue; the consumer needs ~50 ms per 32 ms window.
        payload = np.zeros(
            stream_transport.STREAM_AUDIO_BLOCK * 48, dtype=np.float32
        ).tobytes()
        with mock.patch.object(
            stream_transport, "DropOldestQueue", factory
        ), self.client.websocket_connect("/stream") as ws:
            self.assertEqual(ws.receive_json()["type"], "ready")
            with self.assertLogs(stream_transport.logger, level="WARNING") as logs:
                ws.send_bytes(payload)
                deadline = time.monotonic() + 5
                while (
                    made
                    and made[0].dropped
                    < stream_transport.STREAM_AUDIO_Q_MAX_BLOCKS
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.05)
        self.assertTrue(
            any("consumer behind" in m for m in logs.output), logs.output
        )
        self.assertEqual(len(made), 1)
        self.assertGreaterEqual(
            made[0].dropped, stream_transport.STREAM_AUDIO_Q_MAX_BLOCKS
        )

    @unittest.skipUnless(OPUS_OK, "libopus not available")
    def test_opus_packets_decode_into_the_queue(self):
        """``?codec=opus``: raw Opus packets per binary message are
        decoded service-side and land in the same bounded intake
        queue as STREAM_AUDIO_BLOCK f32le chunks — the decode→queue
        handoff, asserted on the queue itself."""
        puts = []

        class SpyQueue(stream_transport.DropOldestQueue):
            def put(self, item):
                puts.append(item)
                return super().put(item)

        with mock.patch.object(
            stream_transport, "DropOldestQueue", SpyQueue
        ), self.client.websocket_connect("/stream?codec=opus") as ws:
            self.assertEqual(ws.receive_json()["type"], "ready")
            for pkt in _packets(24):  # 24 x 1280 B -> ~3-4 frames
                ws.send_bytes(pkt)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and len(puts) < 3:
                time.sleep(0.02)
        blocks = [b for _ts, b in puts if b is not None]
        self.assertGreaterEqual(len(blocks), 3, puts)
        self.assertTrue(
            all(b.size == stream_transport.STREAM_AUDIO_BLOCK for b in blocks)
        )
        pcm = np.concatenate(blocks)
        self.assertGreater(float(np.abs(pcm).max()), 0.05)

    @unittest.skipUnless(OPUS_OK, "libopus not available")
    def test_pcm_alias_keeps_raw_contract(self):
        """``?codec=pcm``/``f32le`` is the raw path verbatim — the
        contract is unchanged by the param's existence."""
        puts = []

        class SpyQueue(stream_transport.DropOldestQueue):
            def put(self, item):
                puts.append(item)
                return super().put(item)

        payload = _block(0.5, 0.4).tobytes()
        with mock.patch.object(
            stream_transport, "DropOldestQueue", SpyQueue
        ), self.client.websocket_connect("/stream?codec=pcm") as ws:
            self.assertEqual(ws.receive_json()["type"], "ready")
            ws.send_bytes(payload)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and len(puts) < 4:
                time.sleep(0.02)
        got = np.concatenate(
            [b for _ts, b in puts if b is not None]
        )
        np.testing.assert_array_equal(got, _block(0.5, 0.4))


class SettingsEndpointTest(unittest.TestCase):
    """GET/PATCH /settings + POST /settings/save on a temp
    config.yaml — a real SpeakerVerifier (fake embed), no models."""

    def setUp(self):
        import tempfile
        from pathlib import Path

        import yaml
        from fastapi.testclient import TestClient

        from bluedirector.voice.speakerverify import SpeakerVerifier

        self.yaml = yaml
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(
            __import__("shutil").rmtree, self.tmp, True
        )
        self.ref = self.tmp / "me.wav"
        import soundfile as sf

        sf.write(str(self.ref), np.full(SR // 2, 0.3, np.float32), SR)
        self.cfg_file = self.tmp / "config.yaml"
        self.cfg_file.write_text(yaml.safe_dump({
            "stt": {
                "model": "m-keep",
                "service_url": "http://stt:1",
                "vad_filter_threshold": 0.4,
                "stream_min_silence_ms": 400,
                "speaker_threshold": 0.6,
            },
            "other": {"x": 1},
        }, sort_keys=False))
        patches = [
            mock.patch.dict(os.environ, {
                stt_app.STT_MODEL_ENV_VAR: "m-test",
                stt_app.STT_IDLE_ENV_VAR: "0",
                "BLUEDIRECTOR_HOME": str(self.tmp),
            }),
            mock.patch.object(
                config, "config_file", return_value=self.cfg_file
            ),
            mock.patch.object(
                stt_app, "SpeechFilter",
                return_value=mock.Mock(loaded=False),
            ),
            mock.patch.object(
                stt_app, "SpeakerVerifier",
                side_effect=lambda cfg: SpeakerVerifier(
                    cfg, embed=lambda a: np.array([a[0], a[-1]])
                ),
            ),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self._client = TestClient(stt_app.api)
        self.client = self._client.__enter__()
        self.addCleanup(self._client.__exit__, None, None, None)
        _forbid_real_whisper(self)

    def test_get_effective_and_persisted(self):
        r = self.client.get("/settings")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["shared"])
        eff, per = body["effective"], body["persisted"]
        self.assertEqual(eff["stream"]["min_silence_ms"], 400)
        self.assertEqual(eff["stream"]["pad_ms"], 200)  # default
        self.assertTrue(eff["stream"]["word_timestamps"])
        self.assertEqual(eff["speaker"]["threshold"], 0.6)
        self.assertEqual(eff["speaker"]["ref"], "")
        self.assertFalse(eff["speaker"]["active"])
        self.assertIsNone(eff["speaker"]["ref_path"])
        self.assertEqual(per["stream"], eff["stream"])
        self.assertEqual(
            per["speaker"],
            {"enabled": True, "ref": "", "threshold": 0.6},
        )

    def test_patch_stream_applies_to_next_connection(self):
        r = self.client.patch(
            "/settings",
            json={"stream": {"min_silence_ms": 250,
                             "partial_interval_s": 0.4,
                             "word_timestamps": False}},
        )
        self.assertEqual(r.status_code, 200, r.text)
        eff = r.json()["effective"]["stream"]
        self.assertEqual(eff["min_silence_ms"], 250)
        self.assertEqual(eff["partial_interval_s"], 0.4)
        self.assertFalse(eff["word_timestamps"])
        cfg = stt_app.api.state.stream_cfg
        self.assertEqual(cfg.end_silence_ms, 250)
        # persisted is untouched until save
        self.assertEqual(
            r.json()["persisted"]["stream"]["min_silence_ms"], 400
        )
        seen = []
        stt_app.api.state.stream_vad_factory = (
            lambda c: seen.append(c) or None
        )
        self.addCleanup(
            setattr, stt_app.api.state, "stream_vad_factory", None
        )
        with self.client.websocket_connect("/stream") as ws:
            ws.receive_json()
            ws.receive_json()
            # A live edit while a connection is open does not reach
            # that connection — its snapshot keeps the old values.
            self.client.patch(
                "/settings", json={"stream": {"min_silence_ms": 333}}
            )
            self.assertEqual(seen[0].end_silence_ms, 250)
            self.assertEqual(
                stt_app.api.state.stream_cfg.end_silence_ms, 333
            )
        self.assertIsNot(seen[0], cfg)
        # ...and it applies to the NEXT connection.
        with self.client.websocket_connect("/stream") as ws:
            ws.receive_json()
            ws.receive_json()
        self.assertEqual(seen[1].end_silence_ms, 333)
        self.assertIsNot(seen[1], stt_app.api.state.stream_cfg)

    def test_patch_speaker_is_live(self):
        r = self.client.patch(
            "/settings",
            json={"speaker": {"ref": str(self.ref), "threshold": 0.8}},
        )
        self.assertEqual(r.status_code, 200, r.text)
        spk = r.json()["effective"]["speaker"]
        self.assertTrue(spk["active"])
        self.assertEqual(spk["ref"], str(self.ref))
        self.assertEqual(spk["ref_path"], str(self.ref))
        self.assertEqual(spk["threshold"], 0.8)
        v = stt_app.api.state.speaker_verifier
        self.assertEqual(
            v.classify(np.full(SR, 0.5, np.float32))["speaker"], "me"
        )
        r = self.client.patch(
            "/settings", json={"speaker": {"enabled": False}}
        )
        spk = r.json()["effective"]["speaker"]
        self.assertFalse(spk["enabled"])
        self.assertFalse(spk["active"])
        self.assertEqual(spk["ref"], str(self.ref))  # kept

    def test_patch_validation(self):
        bad = [
            {"stream": {"threshold": 1.5}},
            {"stream": {"min_silence_ms": 0}},
            {"stream": {"pad_ms": -1}},
            {"stream": {"max_utterance_s": "x"}},
            {"stream": {"word_timestamps": 1}},
            {"stream": {"partial_min_s": True}},
            {"stream": {"nope": 1}},
            {"speaker": {"threshold": -0.1}},
            {"speaker": {"ref": 3}},
            {"bogus": {}},
            {"stream": [1]},
        ]
        for body in bad:
            r = self.client.patch("/settings", json=body)
            self.assertEqual(r.status_code, 422, body)
        # all-or-nothing: one bad field rejects the valid ones too
        self.client.patch(
            "/settings",
            json={"stream": {"pad_ms": 50, "threshold": 2}},
        )
        self.assertEqual(stt_app.api.state.stream_cfg.pad_ms, 200)

    def test_save_round_trip(self):
        self.client.patch(
            "/settings",
            json={
                "stream": {"min_silence_ms": 300, "pad_ms": 120},
                "speaker": {"ref": str(self.ref), "threshold": 0.75},
            },
        )
        r = self.client.post("/settings/save")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(
            body["persisted"]["stream"], body["effective"]["stream"]
        )
        self.assertEqual(body["persisted"]["speaker"]["threshold"], 0.75)
        saved = self.yaml.safe_load(self.cfg_file.read_text())
        stt = saved["stt"]
        # managed keys written
        self.assertEqual(stt["stream_min_silence_ms"], 300)
        self.assertEqual(stt["stream_pad_ms"], 120)
        self.assertEqual(stt["speaker_ref"], str(self.ref))
        self.assertEqual(stt["speaker_threshold"], 0.75)
        self.assertTrue(stt["speaker_enabled"])
        # everything else left alone
        self.assertEqual(stt["model"], "m-keep")
        self.assertEqual(stt["service_url"], "http://stt:1")
        self.assertEqual(stt["vad_filter_threshold"], 0.4)
        self.assertEqual(saved["other"], {"x": 1})
        # an empty ref drops the key instead of writing ""
        self.client.patch("/settings", json={"speaker": {"ref": ""}})
        self.client.post("/settings/save")
        saved = self.yaml.safe_load(self.cfg_file.read_text())
        self.assertNotIn("speaker_ref", saved["stt"])


if __name__ == "__main__":
    unittest.main()
