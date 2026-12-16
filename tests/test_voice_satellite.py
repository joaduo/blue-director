"""Behavior tests for the voice satellite HTTP surface
(``bluedirector/voice/server.py`` + its runtime/action modules).

Hermetic: the runtime is mounted with fakes — no PortAudio device, no
bus socket, no STT service, no `say` subprocess. ``TestClient`` is used
WITHOUT entering its context manager for the endpoint tests, so the
production lifespan (which builds the real audio/bus stack) never runs;
``_mount`` installs the fake runtime on ``api.state`` instead.

Run: .venv/bin/python -m unittest tests.test_voice_satellite -v
"""

import os
import queue
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")

from fastapi.testclient import TestClient  # noqa: E402
from bluedirector.voice import config, server, server_runtime  # noqa: E402
from bluedirector.voice.audio import PortAudio  # noqa: E402
from bluedirector.voice.latency import Latency  # noqa: E402
from bluedirector.voice.recorder import (  # noqa: E402
    AlreadyRecording,
    NotRecording,
)
from bluedirector.voice.server_runtime import VoiceRuntime  # noqa: E402


class FakeRecorder:
    """Recorder stand-in: start/stop state machine + canned take path."""

    def __init__(self):
        self.recording = False
        self.file = None
        self.started_at = None
        self.device = None
        self.device_name = None
        self.taps = []
        self.recordings_dir = None
        self.save_recordings = False
        self.streaming = False
        self.start_calls = 0
        self.stop_calls = 0

    def start(self):
        if self.recording:
            raise AlreadyRecording
        self.recording = True
        self.start_calls += 1
        self.file = Path("/tmp/fake-take.wav")
        self.started_at = datetime(2026, 1, 1, 12, 0, 0)
        return self.file

    def stop(self):
        if not self.recording:
            raise NotRecording
        self.recording = False
        self.stop_calls += 1
        self.started_at = None
        return self.file


class FakeTranscriber:
    def __init__(self, enabled=True):
        self.enabled = enabled
        self.language = None
        self.service_url = ""
        self.service_token = None
        self.prompt_cfg_calls = []
        self.warmed = False

    def set_prompt_cfg(self, initial_prompt, vocabulary):
        self.prompt_cfg_calls.append((initial_prompt, vocabulary))

    def warmup(self):
        self.warmed = True


class FakeSpeaker:
    def __init__(self, enabled=True):
        self.enabled = enabled
        self.language = "es"
        self.echo = False
        self.say_voice = None
        self.output_device = None
        self.output_device_name = None
        self.speaking = False
        self.queued = 0
        self.speak_result = True
        self.replay_result = False
        self.spoken = []  # (text, language, cache_key)
        self.replays = []
        self.beeps = []
        self.stop_calls = 0
        self.beeps_cfg = []
        self.warmed = False
        self.shutdown_called = False

    def speak(self, text, language=None, cache_key=None, **_kw):
        if not self.speak_result:
            return False
        self.spoken.append((text, language, cache_key))
        return True

    def replay(self, cache_key):
        self.replays.append(cache_key)
        return self.replay_result

    def beep(self, event="start", **_kw):
        self.beeps.append(event)

    def stop(self):
        self.stop_calls += 1

    def set_beeps(self, cfg):
        self.beeps_cfg.append(cfg)

    def warmup(self):
        self.warmed = True

    def shutdown(self):
        self.shutdown_called = True


class FakeAgent:
    def __init__(self, enabled=True, url="http://director:8766"):
        self.enabled = enabled
        self.url = url
        self.timeout = 120.0
        self.token = None
        self.last_reply_result = None

    def last_reply(self):
        return self.last_reply_result


class FakeBusClient:
    """BusClient stand-in: emit()/submit_prompt() record; push()
    injects bus events into a turn's registered handler."""

    def __init__(self, web_clients=0, submit_ok=True):
        self.web_clients = web_clients
        self.submit_ok = submit_ok
        self.emitted = []
        self.submitted = []
        self.handlers = {}
        self.speaker = "voice-server"
        self.shutdown_called = False

    def emit(self, type, **payload):
        self.emitted.append((type, payload))

    def speaker_for(self, _turn_id):
        return self.speaker

    def on_turn(self, turn_id, handler):
        self.handlers[turn_id] = handler
        return lambda: self.handlers.pop(turn_id, None)

    def submit_prompt(
        self, text, turn_id, on_behalf_of=None, conversation=None
    ):
        self.submitted.append((text, turn_id, on_behalf_of, conversation))
        return self.submit_ok

    def push(self, turn_id, **ev):
        self.handlers[turn_id](dict(ev, turn_id=turn_id))

    def shutdown(self):
        self.shutdown_called = True


class FakePipeline:
    """TurnPipeline stand-in — records the post-stop call, serves a
    canned last agent reply."""

    def __init__(self):
        self.bus_client = None
        self.segmenter = None
        self.speak_all_messages = True
        self.save_recordings = False
        self.lang_detect = mock.Mock()
        self.last_agent_reply = None  # (text, language, cache_key)
        self.fetch_result = None
        self.cancel_calls = 0
        self.transcribe_result = ("hola", "es")
        self.transcribe_calls = []

    def cancel_agent(self):
        self.cancel_calls += 1

    def fetch_last_reply(self):
        return self.fetch_result

    def transcribe_and_speak(self, path):
        self.transcribe_calls.append(path)
        return self.transcribe_result


class FakeSegmenter:
    """VadSegmenter stand-in — carries the same _segments state the
    status endpoint reads, plus the public snapshot the refactored
    endpoint consumes."""

    def __init__(self, enabled=False, segments=()):
        self.enabled = enabled
        self._segments = list(segments)
        self.tap = queue.Queue()
        self.worker_started = False

    def status_snapshot(self):
        return (
            len(self._segments),
            (" ".join(self._segments) or None) if self.enabled else None,
        )

    def start_worker(self):
        self.worker_started = True


def _runtime(**overrides) -> VoiceRuntime:
    """A voice runtime filled with fakes — overridable per test."""
    rt = VoiceRuntime(
        pa=PortAudio(),
        recorder=FakeRecorder(),
        transcriber=FakeTranscriber(),
        speaker=FakeSpeaker(),
        agent=FakeAgent(),
        latency=Latency(),
        pipeline=FakePipeline(),
        segmenter=FakeSegmenter(),
        bus_client=FakeBusClient(),
        button_mode="auto",
        button_path=None,
        last_toggle_at=None,
    )
    for key, value in overrides.items():
        setattr(rt, key, value)
    return rt


def _mount(rt) -> None:
    """Install the test runtime where the endpoints read it."""
    server.api.state.runtime = rt


def _rt():
    """The mounted runtime."""
    return server.api.state.runtime


class SatelliteTestCase(unittest.TestCase):
    def setUp(self):
        self.rt = _runtime()
        _mount(self.rt)
        self.client = TestClient(server.api)

    def button(self, action):
        return self.client.post("/button", json={"action": action})


class NoHudRoutesTest(unittest.TestCase):
    def test_no_hud_routes_remain(self):
        paths = {r.path for r in server.api.routes}
        for p in paths:
            self.assertFalse(p.startswith("/hud"), p)

    def test_satellite_surface_intact(self):
        paths = {r.path for r in server.api.routes}
        for p in (
            "/recording/start",
            "/recording/stop",
            "/recording/status",
            "/transcribe",
            "/speak",
        ):
            self.assertIn(p, paths)


class RecordingEndpointsTest(SatelliteTestCase):
    def test_start_returns_file_and_emits_state(self):
        r = self.client.post("/recording/start")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json(), {"recording": True, "file": "/tmp/fake-take.wav"}
        )
        self.assertEqual(
            self.rt.bus_client.emitted,
            [("voice.recording_state", {"recording": True})],
        )
        self.assertEqual(self.rt.speaker.beeps, ["start"])

    def test_start_conflict_409(self):
        self.rt.recorder.recording = True
        r = self.client.post("/recording/start")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.rt.bus_client.emitted, [])

    def test_stop_conflict_409(self):
        r = self.client.post("/recording/stop")
        self.assertEqual(r.status_code, 409)

    def test_stop_returns_transcript_and_marks_turn(self):
        self.client.post("/recording/start")
        self.rt.bus_client.emitted.clear()
        r = self.client.post("/recording/stop")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json(),
            {
                "recording": False,
                "file": "/tmp/fake-take.wav",
                "transcript": "hola",
                "language": "es",
            },
        )
        self.assertEqual(
            self.rt.pipeline.transcribe_calls,
            [Path("/tmp/fake-take.wav")],
        )
        self.assertEqual(
            self.rt.bus_client.emitted,
            [("voice.recording_state", {"recording": False})],
        )
        self.assertEqual(self.rt.speaker.beeps, ["start", "stop"])

    def test_status_idle(self):
        r = self.client.get("/recording/status")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json(),
            {
                "recording": False,
                "file": None,
                "started_at": None,
                "segments": 0,
                "partial_transcript": None,
            },
        )

    def test_status_with_active_segmenter(self):
        self.rt.segmenter = FakeSegmenter(
            enabled=True, segments=["hola", "mundo"]
        )
        _mount(self.rt)
        self.client.post("/recording/start")
        r = self.client.get("/recording/status")
        body = r.json()
        self.assertTrue(body["recording"])
        self.assertEqual(body["file"], "/tmp/fake-take.wav")
        self.assertEqual(body["started_at"], "2026-01-01T12:00:00")
        self.assertEqual(body["segments"], 2)
        self.assertEqual(body["partial_transcript"], "hola mundo")

    def test_status_disabled_segmenter_partial_none(self):
        self.rt.segmenter = FakeSegmenter(enabled=False, segments=["x"])
        _mount(self.rt)
        r = self.client.get("/recording/status")
        body = r.json()
        self.assertEqual(body["segments"], 1)
        self.assertIsNone(body["partial_transcript"])

    def test_toggle_starts_then_debounces(self):
        r = self.client.post("/recording/toggle")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["recording"])
        r = self.client.post("/recording/toggle")
        self.assertEqual(r.status_code, 429)

    def test_toggle_after_debounce_stops(self):
        self.client.post("/recording/toggle")
        time.sleep(0.35)  # DEBOUNCE_SECONDS = 0.3
        r = self.client.post("/recording/toggle")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["recording"])


class SpeakEndpointsTest(SatelliteTestCase):
    def test_speak(self):
        r = self.client.post("/speak", json={"text": "hola"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"speaking": True, "chars": 4})
        self.assertEqual(self.rt.speaker.spoken, [("hola", None, None)])

    def test_speak_disabled_503(self):
        self.rt.speaker.speak_result = False
        r = self.client.post("/speak", json={"text": "hola"})
        self.assertEqual(r.status_code, 503)

    def test_speak_stop_cancels_agent_and_speaker(self):
        r = self.client.post("/speak/stop")
        self.assertEqual(r.json(), {"speaking": False})
        self.assertEqual(self.rt.pipeline.cancel_calls, 1)
        self.assertEqual(self.rt.speaker.stop_calls, 1)

    def test_speak_status(self):
        self.rt.speaker.speaking = True
        self.rt.speaker.queued = 2
        r = self.client.get("/speak/status")
        self.assertEqual(r.json(), {"speaking": True, "queued": 2})

    def test_repeat_no_reply_404(self):
        r = self.client.post("/speak/repeat")
        self.assertEqual(r.status_code, 404)

    def test_repeat_replays_cached_audio(self):
        self.rt.pipeline.last_agent_reply = ("texto", "es", "reply-1")
        self.rt.speaker.replay_result = True
        r = self.client.post("/speak/repeat")
        self.assertEqual(r.json(), {"speaking": True, "text": "texto"})
        self.assertEqual(self.rt.speaker.replays, ["reply-1"])
        self.assertEqual(self.rt.speaker.spoken, [])
        self.assertEqual(self.rt.speaker.beeps, ["repeat"])
        self.assertEqual(self.rt.speaker.stop_calls, 1)

    def test_repeat_falls_back_to_speak(self):
        self.rt.pipeline.last_agent_reply = ("texto", "es", "reply-1")
        r = self.client.post("/speak/repeat")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            self.rt.speaker.spoken, [("texto", "es", "reply-1")]
        )

    def test_repeat_fetches_last_reply_when_empty(self):
        self.rt.pipeline.fetch_result = ("otro", "en", "reply-2")
        r = self.client.post("/speak/repeat")
        self.assertEqual(r.json()["text"], "otro")

    def test_repeat_503_when_tts_refuses(self):
        self.rt.pipeline.last_agent_reply = ("texto", "es", "reply-1")
        self.rt.speaker.speak_result = False
        r = self.client.post("/speak/repeat")
        self.assertEqual(r.status_code, 503)


class TranscribeDelegateTest(SatelliteTestCase):
    def test_agent_disabled_503(self):
        self.rt.agent.enabled = False
        r = self.client.post("/transcribe", content=b"audio")
        self.assertEqual(r.status_code, 503)

    def test_empty_body_422(self):
        r = self.client.post("/transcribe", content=b"")
        self.assertEqual(r.status_code, 422)

    def test_forwards_blob_and_params_to_director(self):
        self.rt.agent.token = "sec-token"
        resp = mock.Mock()
        resp.status_code = 200
        resp.content = b'{"text":"hola"}'
        resp.headers = {"content-type": "application/json"}
        with mock.patch("httpx.post", return_value=resp) as post:
            r = self.client.post(
                "/transcribe?forward=1&language=es", content=b"blob"
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b'{"text":"hola"}')
        self.assertEqual(
            r.headers["content-type"], "application/json"
        )
        args, kwargs = post.call_args
        self.assertEqual(args[0], "http://director:8766/transcribe")
        self.assertEqual(kwargs["content"], b"blob")
        self.assertEqual(kwargs["params"]["forward"], "1")
        self.assertEqual(kwargs["params"]["language"], "es")
        self.assertEqual(
            kwargs["headers"]["Authorization"], "Bearer sec-token"
        )
        self.assertEqual(kwargs["timeout"], 120.0)

    def test_no_token_no_auth_header(self):
        resp = mock.Mock()
        resp.status_code = 200
        resp.content = b"{}"
        resp.headers = {}
        with mock.patch("httpx.post", return_value=resp) as post:
            self.client.post("/transcribe", content=b"blob")
        self.assertNotIn("Authorization", post.call_args.kwargs["headers"])

    def test_director_unreachable_502(self):
        import httpx

        with mock.patch(
            "httpx.post", side_effect=httpx.ConnectError("down")
        ):
            r = self.client.post("/transcribe", content=b"blob")
        self.assertEqual(r.status_code, 502)

    def test_relays_director_status(self):
        resp = mock.Mock()
        resp.status_code = 422
        resp.content = b'{"detail":"bad audio"}'
        resp.headers = {"content-type": "application/json"}
        with mock.patch("httpx.post", return_value=resp):
            r = self.client.post("/transcribe", content=b"blob")
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.content, b'{"detail":"bad audio"}')


class ButtonDispatchTest(SatelliteTestCase):
    def test_unknown_action_400(self):
        r = self.button("bogus")
        self.assertEqual(r.status_code, 400)

    def test_toggle_with_client_goes_browser(self):
        self.rt.bus_client.web_clients = 2
        r = self.button("toggle")
        self.assertEqual(
            r.json(),
            {"action": "toggle", "path": "browser", "clients": 2},
        )
        self.assertEqual(
            self.rt.bus_client.emitted,
            [("voice.button_press", {"action": "toggle"})],
        )
        self.assertFalse(self.rt.recorder.recording)

    def test_toggle_without_client_uses_mac_and_beeps(self):
        r = self.button("toggle")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["recording"])
        self.assertEqual(self.rt.speaker.beeps, ["no_client", "start"])
        self.assertTrue(self.rt.recorder.recording)

    def test_mac_mode_ignores_web_clients(self):
        self.rt.button_mode = "mac_mic_browser_tts"
        _mount(self.rt)
        self.rt.bus_client.web_clients = 3
        r = self.button("toggle")
        self.assertTrue(r.json()["recording"])
        self.assertEqual(self.rt.bus_client.emitted[0][0],
                         "voice.recording_state")
        self.assertNotIn("no_client", self.rt.speaker.beeps)

    def test_press_release_stick_to_press_path(self):
        """The path is picked at press time — a release with web
        clients still lands on the mac recorder when the press did."""
        self.rt.bus_client.web_clients = 1
        self.button("press")  # browser path
        self.rt.bus_client.web_clients = 0
        r = self.button("release")  # sticky: still browser
        self.assertEqual(r.json()["path"], "browser")
        self.assertFalse(self.rt.recorder.recording)
        self.assertEqual(
            self.rt.bus_client.emitted,
            [
                ("voice.button_press", {"action": "press"}),
                ("voice.button_press", {"action": "release"}),
            ],
        )

    def test_press_release_mac_path(self):
        r = self.button("press")
        self.assertTrue(r.json()["recording"])
        self.assertEqual(self.rt.speaker.beeps, ["no_client", "press"])
        r = self.button("release")
        self.assertFalse(r.json()["recording"])
        self.assertIn("release", self.rt.speaker.beeps)
        self.assertEqual(
            self.rt.pipeline.transcribe_calls,
            [Path("/tmp/fake-take.wav")],
        )

    def test_release_without_press(self):
        self.rt.button_mode = "mac_mic_browser_tts"
        self.rt.recorder.recording = True
        self.rt.recorder.file = Path("/tmp/fake-take.wav")
        _mount(self.rt)
        r = self.button("release")
        self.assertFalse(r.json()["recording"])
        self.assertIn("release", self.rt.speaker.beeps)

    def test_toggle_while_recording_stops(self):
        self.rt.recorder.recording = True
        self.rt.recorder.file = Path("/tmp/fake-take.wav")
        r = self.button("toggle")
        self.assertFalse(r.json()["recording"])

    def test_stop_speaking(self):
        self.rt.bus_client.web_clients = 1
        r = self.button("stop_speaking")
        self.assertEqual(
            r.json(), {"action": "stop_speaking", "clients": 1}
        )
        self.assertEqual(self.rt.pipeline.cancel_calls, 1)
        self.assertEqual(self.rt.speaker.stop_calls, 1)
        self.assertEqual(self.rt.speaker.beeps, ["stop_speaking"])
        self.assertEqual(
            self.rt.bus_client.emitted,
            [("voice.speak_stop", {})],
        )

    def test_stop_speaking_no_clients_no_emit(self):
        r = self.button("stop_speaking")
        self.assertEqual(r.json()["clients"], 0)
        self.assertEqual(self.rt.bus_client.emitted, [])

    def test_repeat_with_client_delegates_to_browser(self):
        self.rt.bus_client.web_clients = 1
        r = self.button("repeat")
        self.assertEqual(
            r.json(),
            {"action": "repeat", "path": "browser", "clients": 1},
        )
        self.assertEqual(
            self.rt.bus_client.emitted,
            [("voice.speak_repeat", {})],
        )

    def test_repeat_without_client_speaks_locally(self):
        self.rt.pipeline.last_agent_reply = ("texto", "es", "reply-1")
        r = self.button("repeat")
        self.assertEqual(r.json(), {"speaking": True, "text": "texto"})

    def test_reload_config(self):
        cfg = {
            "beeps": {"start": {"freq": 500}},
            "button": {"mode": "mac_mic_browser_tts"},
            "tts": {"enabled": False, "language": "en", "echo": True,
                    "say_voice": "Samantha",
                    "language_detection": {"enabled": False}},
            "stt": {"enabled": False, "language": "en",
                    "service_url": "http://stt:8773/",
                    "initial_prompt": "p", "vocabulary": ["v"]},
            "agent": {"enabled": False, "url": "http://agent:1/",
                      "timeout_s": 5, "speak_all_messages": False},
            "save_recordings": True,
            "recordings_dir": "/tmp/recs",
        }
        with mock.patch.object(
            config, "load_config", return_value=cfg
        ):
            r = self.button("reload_config")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json(),
            {
                "action": "reload_config",
                "applied": [
                    "beeps", "button.mode", "tts", "stt", "agent",
                    "recordings_dir",
                ],
            },
        )
        self.assertEqual(self.rt.speaker.beeps, ["reload"])
        self.assertEqual(self.rt.speaker.beeps_cfg, [{"start": {"freq": 500}}])
        self.assertEqual(_rt().button_mode, "mac_mic_browser_tts")
        self.assertFalse(self.rt.speaker.enabled)
        self.assertEqual(self.rt.speaker.language, "en")
        self.assertTrue(self.rt.speaker.echo)
        self.assertEqual(self.rt.speaker.say_voice, "Samantha")
        self.rt.pipeline.lang_detect.configure.assert_called_once_with(
            {"enabled": False}
        )
        self.assertFalse(self.rt.transcriber.enabled)
        self.assertEqual(self.rt.transcriber.language, "en")
        self.assertEqual(
            self.rt.transcriber.service_url, "http://stt:8773"
        )
        self.assertEqual(
            self.rt.transcriber.prompt_cfg_calls, [("p", ["v"])]
        )
        self.assertFalse(self.rt.agent.enabled)
        self.assertEqual(self.rt.agent.url, "http://agent:1")
        self.assertEqual(self.rt.agent.timeout, 5.0)
        self.assertFalse(self.rt.pipeline.speak_all_messages)
        self.assertEqual(
            self.rt.recorder.recordings_dir, Path("/tmp/recs")
        )
        self.assertTrue(self.rt.recorder.save_recordings)
        self.assertTrue(self.rt.pipeline.save_recordings)

    def test_reload_unknown_button_mode_keeps_current(self):
        with mock.patch.object(
            config,
            "load_config",
            return_value={"button": {"mode": "bogus"}},
        ):
            r = self.button("reload_config")
        self.assertNotIn("button.mode", r.json()["applied"])
        self.assertEqual(_rt().button_mode, "auto")

    def test_reload_browser_mic_alias_maps_to_auto(self):
        with mock.patch.object(
            config,
            "load_config",
            return_value={"button": {"mode": "browser_mic"}},
        ):
            r = self.button("reload_config")
        self.assertIn("button.mode", r.json()["applied"])
        self.assertEqual(_rt().button_mode, "auto")


class HealthTest(SatelliteTestCase):
    def test_health(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"ok": True})


class LifespanTest(SatelliteTestCase):
    """The real lifespan mounts the runtime, warms it and shuts it
    down — with ``build_runtime`` patched to the fake runtime."""

    def test_lifespan_mounts_warms_and_shuts_down(self):
        rt = _runtime()
        calls = []
        rt.warmup = lambda: calls.append("warmup")
        rt.shutdown = lambda: calls.append("shutdown")
        with mock.patch.object(
            server, "build_runtime", return_value=rt
        ) as build:
            with TestClient(server.api) as client:
                self.assertIs(server.api.state.runtime, rt)
                self.assertEqual(calls, ["warmup"])
                self.assertEqual(client.get("/health").status_code, 200)
        self.assertEqual(calls, ["warmup", "shutdown"])
        build.assert_called_once_with(own_token=None)


class VoiceRuntimeTest(unittest.TestCase):
    """warmup/shutdown ordering on the typed runtime itself."""

    def test_warmup_order(self):
        rt = _runtime()
        seq = []
        rt.transcriber.warmup = lambda: seq.append("transcriber")
        rt.speaker.warmup = lambda: seq.append("speaker")
        rt.segmenter.start_worker = lambda: seq.append("segmenter")
        rt.warmup()
        self.assertEqual(seq, ["transcriber", "speaker", "segmenter"])

    def test_shutdown_stops_in_flight_take(self):
        rt = _runtime()
        rt.recorder.recording = True
        rt.shutdown()
        self.assertTrue(rt.bus_client.shutdown_called)
        self.assertEqual(rt.recorder.stop_calls, 1)
        self.assertTrue(rt.speaker.shutdown_called)

    def test_shutdown_idle_recorder_not_stopped(self):
        rt = _runtime()
        rt.shutdown()
        self.assertEqual(rt.recorder.stop_calls, 0)


class _BusFactory:
    """bus_client_factory seam for build_runtime — records the
    (url, token) construction, returns a FakeBusClient."""

    def __init__(self):
        self.calls = []

    def __call__(self, url, token=None):
        self.calls.append((url, token))
        return FakeBusClient()


class BuildRuntimeTest(unittest.TestCase):
    """build_runtime wiring: peer tokens, the .voice-token file, bus
    connection order, segmenter tap, device re-resolution, button-mode
    normalization — all hermetic (faked bus + keeper lookup, tmp home,
    mocked sounddevice)."""

    def _env(self, tmp, **extra):
        patcher = mock.patch.dict(
            os.environ,
            {"BLUEDIRECTOR_HOME": str(tmp), "BLUEDIRECTOR_ENV": "dev",
             **extra},
        )
        patcher.start()
        for var in (
            config.DEVICE_ENV_VAR,
            config.OUTPUT_DEVICE_ENV_VAR,
            config.AGENT_URL_ENV_VAR,
            config.STT_URL_ENV_VAR,
            config.RECORDINGS_DIR_ENV_VAR,
        ):
            if var not in extra:
                os.environ.pop(var, None)
        self.addCleanup(patcher.stop)

    def _build(self, cfg, **kw):
        kw.setdefault(
            "peer_token_fn", lambda env, role: f"tok:{env}/{role}"
        )
        self.bus_factory = _BusFactory()
        kw.setdefault("bus_client_factory", self.bus_factory)
        return server_runtime.build_runtime(cfg, **kw)

    def test_wiring_and_tokens(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            self._env(tmp)
            rt = self._build(
                {"stt": {"enabled": False}}, own_token="own-tok"
            )
            self.assertEqual(rt.agent.token, "tok:dev/blue-director")
            self.assertEqual(
                rt.transcriber.service_token, "tok:shared/stt-server"
            )
            self.assertEqual(
                (Path(tmp) / ".voice-token").read_text(), "own-tok\n"
            )
            self.assertEqual(
                self.bus_factory.calls,
                [("ws://127.0.0.1:8766/events", "tok:dev/blue-director")],
            )
            self.assertIs(rt.pipeline.bus_client, rt.bus_client)
            self.assertIs(rt.pipeline.segmenter, rt.segmenter)
            self.assertIs(rt.pa.recorder, rt.recorder)
            self.assertIs(rt.pa.speaker, rt.speaker)
            self.assertEqual(rt.recorder.taps, [])  # segmenter disabled
            self.assertEqual(rt.button_mode, "auto")
            rt.shutdown()

    def test_enabled_segmenter_joins_taps(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            self._env(tmp)
            rt = self._build({"stt": {"enabled": True}})
            self.assertTrue(rt.segmenter.enabled)
            self.assertIn(rt.segmenter.tap, rt.recorder.taps)
            rt.shutdown()

    def test_button_mode_normalization(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            self._env(tmp)
            rt = self._build({"button": {"mode": "mac_mic_browser_tts"}})
            self.assertEqual(rt.button_mode, "mac_mic_browser_tts")
            rt.shutdown()
            rt = self._build({"button": {"mode": "browser_mic"}})
            self.assertEqual(rt.button_mode, "auto")
            rt.shutdown()
            with self.assertLogs(server_runtime.logger, "WARNING"):
                rt = self._build({"button": {"mode": "bogus"}})
            self.assertEqual(rt.button_mode, "auto")
            rt.shutdown()

    def test_agent_url_env_override(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            self._env(
                tmp, **{config.AGENT_URL_ENV_VAR: "http://agent:9/"}
            )
            rt = self._build({})
            self.assertEqual(rt.agent.url, "http://agent:9")
            self.assertEqual(
                self.bus_factory.calls[0][0], "ws://agent:9/events"
            )
            rt.shutdown()

    def test_missing_named_device_keeps_name_for_reresolve(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            self._env(tmp)
            with mock.patch.object(
                server_runtime, "resolve_device",
                side_effect=Exception("gone"),
            ):
                rt = self._build({"device": "BT Headset"})
            self.assertIsNone(rt.recorder.device)
            self.assertEqual(rt.recorder.device_name, "BT Headset")
            rt.shutdown()

    def test_missing_numeric_device_has_no_name(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            self._env(tmp)
            with mock.patch.object(
                server_runtime, "resolve_device",
                side_effect=Exception("gone"),
            ):
                rt = self._build({"device": "42"})
            self.assertIsNone(rt.recorder.device)
            self.assertIsNone(rt.recorder.device_name)
            rt.shutdown()

    def test_resolved_devices_set_index_and_name(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            self._env(tmp)
            sd = mock.Mock()
            sd.query_devices.side_effect = lambda i: {
                "name": {3: "USB Mic", 4: "BT Out"}[i]
            }
            with mock.patch.object(
                server_runtime, "resolve_device", side_effect=[3, 4]
            ), mock.patch.object(server_runtime, "sd", sd):
                rt = self._build(
                    {"device": "usb", "output_device": "bt"}
                )
            self.assertEqual(rt.recorder.device, 3)
            self.assertEqual(rt.recorder.device_name, "USB Mic")
            self.assertEqual(rt.speaker.output_device, 4)
            self.assertEqual(
                rt.speaker.output_device_name, "BT Out"
            )
            rt.shutdown()

    def test_no_own_token_no_voice_token_file(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            self._env(tmp)
            rt = self._build({}, own_token=None)
            self.assertFalse((Path(tmp) / ".voice-token").exists())
            rt.shutdown()


if __name__ == "__main__":
    unittest.main()
