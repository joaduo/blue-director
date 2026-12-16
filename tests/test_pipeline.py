"""Unit tests for bluedirector.voice.pipeline (TurnPipeline): the
``speak_all_messages`` last-only mode and ``save_recordings``
transient takes.

Run: uv run python -m unittest discover -s tests -v
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bluedirector.voice.latency import Latency
from bluedirector.voice.pipeline import TurnPipeline


class FakeAgent:
    """AgentClient stand-in — prompts no longer flow through it (the
    pipeline submits over the bus); only `enabled` gates the path."""

    def __init__(self, enabled=True):
        self.enabled = enabled

    def last_reply(self):
        return None


class FakeBusClient:
    """BusClient stand-in: submit_prompt records, push() injects bus
    events into the turn's registered handler."""

    def __init__(self, speaker="voice-server", web_clients=0, ok=True):
        self._speaker = speaker
        self.web_clients = web_clients
        self.ok = ok
        self.emitted = []
        self.submitted = []  # (text, turn_id, source)
        self.handlers = {}   # turn_id -> handler

    def speaker_for(self, _turn_id):
        return self._speaker

    def emit(self, type, **payload):
        self.emitted.append((type, payload))

    def on_turn(self, turn_id, handler):
        self.handlers[turn_id] = handler
        return lambda: self.handlers.pop(turn_id, None)

    def submit_prompt(self, text, turn_id, on_behalf_of=None, conversation=None):
        if conversation:
            self.submitted.append((text, turn_id, on_behalf_of, conversation))
        else:
            self.submitted.append((text, turn_id, on_behalf_of))
        return self.ok

    def push(self, turn_id, **ev):
        self.handlers[turn_id](dict(ev, turn_id=turn_id))


def _feed_turn(bus, turn_id, events):
    """Push a scripted turn's bus events. Helpers:
    ("chunk", text) -> agent_chunk; ("msg", text) -> agent_message;
    ("end",) -> turn_end; ("assign", target) -> speech_assign."""
    for ev in events:
        kind = ev[0]
        if kind == "chunk":
            bus.push(turn_id, type="agent_chunk", text=ev[1])
        elif kind == "msg":
            bus.push(turn_id, type="agent_message", text=ev[1],
                     interrupted=False)
        elif kind == "end":
            bus.push(turn_id, type="turn_end")
        elif kind == "assign":
            bus.push(turn_id, type="speech_assign", target=ev[1])


class FakeSpeaker:
    def __init__(self, echo=False):
        self.echo = echo
        self.language = "es"
        self.spoken = []
        self.beeps = []

    def speak(self, text, language=None, cache_key=None, **_kw):
        self.spoken.append(text)
        return True

    def beep(self, event="start", **_kw):
        self.beeps.append(event)


class FakeTranscriber:
    def __init__(self, result=("hola", "es", None)):
        self.result = result
        self.array_calls = []

    def transcribe(self, _path):
        return self.result

    def transcribe_array(self, _audio, language=None, prompt=None,
                         trace=None):
        self.array_calls.append(language)
        return self.result


def _pipeline(agent=None, speaker=None, transcriber=None,
              bus_client=None):
    p = TurnPipeline(
        recorder=mock.MagicMock(),
        transcriber=transcriber or FakeTranscriber(),
        speaker=speaker or FakeSpeaker(),
        agent=agent or FakeAgent(),
        latency=Latency(),
    )
    # Default: the secretary assigned this turn to the Mac speaker.
    p.bus_client = bus_client if bus_client is not None else FakeBusClient()
    return p


class SpeakAllMessagesTest(unittest.TestCase):
    """Multi-message turns: agent_message boundaries split
    utterances; the last-only flag holds everything but the final
    message."""

    def _run(self, events, speak_all):
        speaker = FakeSpeaker()
        bus = FakeBusClient()
        pipeline = _pipeline(speaker=speaker, bus_client=bus)
        pipeline.speak_all_messages = speak_all
        pipeline.stream_agent_reply("hola", "es")
        turn_id = bus.submitted[-1][1]
        _feed_turn(bus, turn_id, events)
        return speaker

    def test_speak_all_speaks_each_message(self):
        speaker = self._run(
            [
                ("chunk", "uno. "), ("msg", "uno."),
                ("chunk", "dos. "), ("msg", "dos."),
                ("chunk", "tres."), ("msg", "tres."),
                ("end",),
            ],
            True,
        )
        self.assertEqual(
            speaker.spoken,
            ["uno.", "dos.", "tres."],
        )

    def test_last_only_speaks_only_last_message(self):
        speaker = self._run(
            [
                ("chunk", "uno. "), ("msg", "uno."),
                ("chunk", "dos. "), ("msg", "dos."),
                ("chunk", "tres."), ("msg", "tres."),
                ("end",),
            ],
            False,
        )
        self.assertEqual(
            speaker.spoken, ["tres."]
        )

    def test_last_only_trailing_boundary_keeps_last(self):
        """Boundaries land after *every* message (trailing one
        included) — the last message's held share must survive it."""
        speaker = self._run(
            [
                ("chunk", "uno. "), ("msg", "uno."),
                ("chunk", "dos. "), ("msg", "dos."),
                ("chunk", "tres."), ("msg", "tres."), ("end",),
            ],
            False,
        )
        self.assertEqual(
            speaker.spoken, ["tres."]
        )

    def test_last_only_single_message_unchanged(self):
        speaker = self._run(
            [("chunk", "uno. "), ("chunk", "dos."), ("end",)],
            False,
        )
        self.assertEqual(
            speaker.spoken, ["uno.", "dos."]
        )

    def test_last_reply_keeps_last_message(self):
        bus = FakeBusClient()
        pipeline = _pipeline(bus_client=bus)
        pipeline.stream_agent_reply("hola", "es")
        turn_id = bus.submitted[-1][1]
        _feed_turn(
            bus,
            turn_id,
            [
                ("chunk", "uno. "), ("msg", "uno."),
                ("chunk", "dos. "), ("msg", "dos."),
                ("end",),
            ],
        )
        self.assertEqual(pipeline.last_agent_reply[0], "dos.")


class SpeechAssignmentTest(unittest.TestCase):
    """The secretary's speech_assign decides who renders: the Mac
    speaker only speaks turns assigned to "voice-server"."""

    def _run(self, events, speaker_target):
        speaker = FakeSpeaker()
        bus = FakeBusClient(speaker=speaker_target)
        pipeline = _pipeline(speaker=speaker, bus_client=bus)
        pipeline.stream_agent_reply("hola", "es")
        turn_id = bus.submitted[-1][1]
        _feed_turn(bus, turn_id, events)
        return speaker

    def test_assigned_voice_server_speaks(self):
        speaker = self._run(
            [("chunk", "hola. "), ("end",)], "voice-server"
        )
        self.assertEqual(speaker.spoken, ["hola."])

    def test_assigned_web_client_stays_silent(self):
        speaker = self._run(
            [("chunk", "hola. "), ("end",)], "webclient-abc"
        )
        self.assertEqual(speaker.spoken, [])

    def test_assigned_none_stays_silent(self):
        speaker = self._run(
            [("chunk", "hola. "), ("end",)], "none"
        )
        self.assertEqual(speaker.spoken, [])

    def test_midturn_reassignment_takes_over(self):
        """A live lookup per chunk: when the secretary reassigns the
        turn (the web renderer dropped), later chunks render here."""
        speaker = FakeSpeaker()
        bus = FakeBusClient(speaker="webclient-x")
        pipeline = _pipeline(speaker=speaker, bus_client=bus)
        pipeline.stream_agent_reply("hola", "es")
        turn_id = bus.submitted[-1][1]
        _feed_turn(bus, turn_id, [("chunk", "primera parte. ")])
        bus._speaker = "voice-server"  # reassigned mid-turn
        _feed_turn(bus, turn_id, [("chunk", "segunda. "), ("end",)])
        self.assertEqual(
            speaker.spoken, ["segunda."]
        )

    def test_submit_failure_beeps_agent_down(self):
        """Bus down at submit time — local ack for the physical
        button user."""
        speaker = FakeSpeaker()
        bus = FakeBusClient(ok=False)
        pipeline = _pipeline(speaker=speaker, bus_client=bus)
        pipeline.stream_agent_reply("hola", "es")
        self.assertEqual(speaker.beeps, ["agent_down"])

    def test_agent_down_beeps_only_when_assigned(self):
        speaker = FakeSpeaker()
        bus = FakeBusClient(speaker="voice-server")
        pipeline = _pipeline(speaker=speaker, bus_client=bus)
        pipeline.stream_agent_reply("hola", "es")
        _feed_turn(bus, bus.submitted[-1][1], [("end",)])
        self.assertIn("agent_down", speaker.beeps)

    def test_agent_down_silent_when_not_assigned(self):
        speaker = FakeSpeaker()
        bus = FakeBusClient(speaker="webclient-abc")
        pipeline = _pipeline(speaker=speaker, bus_client=bus)
        pipeline.stream_agent_reply("hola", "es")
        _feed_turn(bus, bus.submitted[-1][1], [("end",)])
        self.assertEqual(speaker.beeps, [])
        self.assertEqual(speaker.spoken, [])

    def test_quiet_turn_silent_no_agent_down_beep(self):
        """A quiet-only turn (`__QUIET__` note) speaks nothing and is
        not a dead agent."""
        speaker = FakeSpeaker()
        bus = FakeBusClient(speaker="voice-server")
        pipeline = _pipeline(speaker=speaker, bus_client=bus)
        pipeline.stream_agent_reply("hola", "es")
        tid = bus.submitted[-1][1]
        bus.push(tid, type="agent_message", text="waiting", quiet=True)
        bus.push(tid, type="turn_end", interrupted=False)
        self.assertEqual(speaker.beeps, [])
        self.assertEqual(speaker.spoken, [])
        self.assertIsNone(pipeline._last_agent_reply)

    def test_interrupted_turn_no_agent_down_beep(self):
        speaker = FakeSpeaker()
        bus = FakeBusClient(speaker="voice-server")
        pipeline = _pipeline(speaker=speaker, bus_client=bus)
        pipeline.stream_agent_reply("hola", "es")
        bus.push(
            bus.submitted[-1][1], type="turn_end", interrupted=True
        )
        self.assertEqual(speaker.beeps, [])


class BusLiveOnlyTest(unittest.TestCase):
    """bus_client takes state from the hello_ack snapshot and passes
    live events straight to the turn handler (nothing is replayed)."""

    def _bus(self):
        from bluedirector.voice.bus_client import BusClient

        bc = BusClient("ws://127.0.0.1:9/events")
        self.addCleanup(bc.shutdown)
        got = []
        bc.on_turn("t1", got.append)
        return bc, got

    def test_connects_without_since(self):
        bc, _got = self._bus()
        self.assertNotIn("since", bc.url)

    def test_snapshot_sets_presence_mute_and_open_turns(self):
        bc, _got = self._bus()
        bc._handle({
            "type": "hello_ack", "id": 1, "muted": True,
            "presence": {"web": 2, "voice": 1, "mobile": 0},
            "open_turns": [{"turn_id": "t9", "target": "voice-server"}],
        })
        self.assertEqual(bc.web_clients, 2)
        self.assertTrue(bc.muted)
        self.assertEqual(bc.speaker_for("t9"), "voice-server")

    def test_turn_events_reach_handler(self):
        bc, got = self._bus()
        bc._handle({"type": "agent_chunk", "turn_id": "t1", "text": "nuevo.", "id": 5})
        self.assertEqual([g["text"] for g in got], ["nuevo."])


class SaveRecordingsTest(unittest.TestCase):
    """save_recordings=False: takes are transient — the wav (and any
    .txt sidecar) is deleted once the turn closes."""

    def _wav(self, tmp):
        p = Path(tmp) / "20260101-000000.wav"
        p.write_bytes(b"RIFFfake")
        return p

    def test_agent_path_deletes_take_and_writes_no_txt(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._wav(tmp)
            bus = FakeBusClient()
            pipeline = _pipeline(bus_client=bus)
            pipeline.save_recordings = False
            pipeline.transcribe_and_speak(path)
            turn_id = bus.submitted[-1][1]
            _feed_turn(bus, turn_id, [("end",)])
            self.assertFalse(path.exists())
            self.assertFalse(path.with_suffix(".txt").exists())

    def test_agent_path_keeps_take_when_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._wav(tmp)
            bus = FakeBusClient()
            pipeline = _pipeline(bus_client=bus)
            pipeline.save_recordings = True
            pipeline.transcribe_and_speak(path)
            turn_id = bus.submitted[-1][1]
            _feed_turn(
                bus,
                turn_id,
                [("chunk", "ok. "), ("msg", "ok."), ("end",)],
            )
            self.assertTrue(path.exists())
            self.assertEqual(
                path.with_suffix(".txt").read_text(), "hola\n"
            )

    def test_echo_speaks_and_frees_take_now(self):
        """Echo playback (agent off): the wav is discarded as soon as
        the echo is queued — nothing needs it afterwards."""
        with tempfile.TemporaryDirectory() as tmp:
            path = self._wav(tmp)
            speaker = FakeSpeaker(echo=True)
            pipeline = _pipeline(
                agent=FakeAgent(enabled=False), speaker=speaker
            )
            pipeline.save_recordings = False
            pipeline.transcribe_and_speak(path)
            self.assertEqual(speaker.spoken, ["hola"])
            self.assertFalse(path.exists())

    def test_failed_transcript_deletes_take(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._wav(tmp)
            pipeline = _pipeline(transcriber=FakeTranscriber(None))
            pipeline.save_recordings = False
            pipeline.transcribe_and_speak(path)
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
