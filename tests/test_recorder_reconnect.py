"""Unit tests for BT device reconnect tolerance in bluedirector.voice.

Covers Recorder._open_input/_re_resolve_device, Recorder.stop on a
dead stream, and Speaker._ensure_stream lazy reopen — all with
sounddevice mocked, no audio hardware needed.

Run: uv run python -m unittest tests.test_recorder_reconnect -v
"""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import sounddevice as sd

from bluedirector.voice import config as voice_config
from bluedirector.voice.audio import PortAudio
from bluedirector.voice.recorder import Recorder
from bluedirector.voice.tts import Speaker


def _devices(*names):
    """Fake sd.query_devices() result; all devices in+out capable."""
    return [
        {
            "name": n,
            "max_input_channels": 1,
            "max_output_channels": 2,
            "default_samplerate": 48000.0,
        }
        for n in names
    ]


def _pa_error():
    return sd.PortAudioError(
        "Error opening InputStream: Internal PortAudio error", -9986
    )


def _live_stream():
    s = mock.MagicMock()
    s.active = True
    return s


class RecorderReconnectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(
            voice_config,
            "default_recordings_dir",
            return_value=Path(self.tmp.name),
        )
        self.addCleanup(patcher.stop)
        patcher.start()
        self.rec = Recorder()
        self.rec.save_recordings = True  # tests assert on kept files
        self.rec.OPEN_RETRY_S = 0
        self.rec.device = 1
        self.rec.device_name = "XT220"

    @mock.patch.object(sd, "InputStream")
    @mock.patch.object(sd, "query_devices")
    def test_rebinds_shifted_index_and_starts(self, qd, Stream):
        qd.return_value = _devices(
            "MacBook Pro Microphone", "Other", "XT220"
        )
        Stream.return_value = _live_stream()
        path = self.rec.start()
        self.assertTrue(self.rec.recording)
        self.rec.stop()
        self.assertEqual(self.rec.device, 2)
        self.assertEqual(Stream.call_args.kwargs["device"], 2)
        self.assertTrue(path.exists())

    @mock.patch.object(sd, "InputStream")
    @mock.patch.object(sd, "query_devices")
    def test_retries_transient_open_error(self, qd, Stream):
        qd.return_value = _devices("XT220")
        Stream.side_effect = [_pa_error(), _pa_error(), _live_stream()]
        self.rec.start()
        self.addCleanup(self.rec.stop)
        self.assertEqual(Stream.call_count, 3)

    @mock.patch.object(PortAudio, "reinit")
    @mock.patch.object(sd, "InputStream")
    @mock.patch.object(sd, "query_devices")
    def test_reinit_fires_and_recovers(self, qd, Stream, reinit):
        """PA_REINIT_AT consecutive failures -> PortAudio re-init ->
        next attempt opens with the refreshed device list."""
        reinit.return_value = True
        qd.return_value = _devices("XT220")
        Stream.side_effect = (
            [_pa_error()] * Recorder.PA_REINIT_AT + [_live_stream()]
        )
        self.rec.start()
        self.addCleanup(self.rec.stop)
        reinit.assert_called_once()
        self.assertEqual(Stream.call_count, Recorder.PA_REINIT_AT + 1)

    @mock.patch.object(sd, "InputStream")
    @mock.patch.object(sd, "query_devices")
    def test_falls_back_to_default_input(self, qd, Stream):
        qd.return_value = _devices("MacBook Pro Microphone")
        Stream.return_value = _live_stream()
        self.rec.start()
        self.addCleanup(self.rec.stop)
        self.assertIsNone(self.rec.device)
        self.assertIsNone(Stream.call_args.kwargs["device"])

    @mock.patch.object(PortAudio, "reinit")
    @mock.patch.object(sd, "InputStream")
    @mock.patch.object(sd, "query_devices")
    def test_raises_after_exhausting_retries(self, qd, Stream, reinit):
        reinit.return_value = True
        qd.return_value = _devices("XT220")
        Stream.side_effect = _pa_error()
        with self.assertRaises(sd.PortAudioError):
            self.rec.start()
        self.assertFalse(self.rec.recording)
        self.assertEqual(Stream.call_count, Recorder.OPEN_ATTEMPTS)
        reinit.assert_called_once()

    @mock.patch.object(sd, "InputStream")
    @mock.patch.object(sd, "query_devices")
    def test_stop_tolerates_dead_stream(self, qd, Stream):
        qd.return_value = _devices("XT220")
        stream = _live_stream()
        stream.stop.side_effect = _pa_error()
        stream.close.side_effect = _pa_error()
        Stream.return_value = stream
        path = self.rec.start()
        self.assertEqual(self.rec.stop(), path)
        self.assertFalse(self.rec.recording)

    @mock.patch.object(sd, "InputStream")
    @mock.patch.object(sd, "query_devices")
    def test_explicit_recordings_dir_wins(self, qd, Stream):
        """A Recorder built with recordings_dir writes there (creating
        nested parents) instead of the default recordings dir."""
        qd.return_value = _devices("XT220")
        Stream.return_value = _live_stream()
        custom = Path(self.tmp.name) / "nested" / "takes"
        rec = Recorder(recordings_dir=custom)
        rec.save_recordings = True
        rec.OPEN_RETRY_S = 0
        path = rec.start()
        # stop() joins the writer thread — the SoundFile exists for
        # sure once it returns (asserting before would race).
        rec.stop()
        self.assertEqual(path.parent, custom)
        self.assertTrue(path.exists())


class RecordingsDirResolveTest(unittest.TestCase):
    """config.recordings_dir: env var > config key > <home>/recordings."""

    def test_default(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                voice_config.recordings_dir({}),
                voice_config.default_recordings_dir(),
            )

    def test_relative_resolves_against_home(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                voice_config.recordings_dir({"recordings_dir": "takes"}),
                voice_config.home_dir() / "takes",
            )

    def test_absolute_passthrough(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                voice_config.recordings_dir(
                    {"recordings_dir": "/tmp/takes"}
                ),
                Path("/tmp/takes"),
            )

    def test_env_var_overrides_config(self):
        env = {voice_config.RECORDINGS_DIR_ENV_VAR: "/tmp/env-takes"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                voice_config.recordings_dir({"recordings_dir": "takes"}),
                Path("/tmp/env-takes"),
            )


class SpeakerReconnectTest(unittest.TestCase):
    def _speaker(self):
        spk = Speaker({"enabled": True})
        spk.output_device = 1
        spk.output_device_name = "XT220"
        return spk

    @mock.patch.object(sd, "OutputStream")
    @mock.patch.object(sd, "query_devices")
    def test_dead_stream_reopens_on_shifted_index(self, qd, Stream):
        spk = self._speaker()
        dead = mock.MagicMock()
        dead.active = False
        spk._stream = dead
        qd.return_value = _devices(
            "MacBook Pro Speakers", "Other", "XT220"
        )
        Stream.return_value = _live_stream()
        self.assertTrue(spk._ensure_stream())
        self.assertEqual(spk.output_device, 2)
        self.assertEqual(Stream.call_args.kwargs["device"], 2)
        dead.close.assert_called_once()

    @mock.patch.object(PortAudio, "reinit")
    @mock.patch.object(sd, "OutputStream")
    @mock.patch.object(sd, "query_devices")
    def test_failed_reopen_returns_false_and_backs_off(
        self, qd, Stream, reinit
    ):
        reinit.return_value = False  # skipped (cooldown / recording)
        spk = self._speaker()
        spk._stream = None
        qd.return_value = _devices("XT220")
        Stream.side_effect = _pa_error()
        self.assertFalse(spk._ensure_stream())
        self.assertFalse(spk._ensure_stream())  # inside backoff window
        self.assertEqual(Stream.call_count, 1)

    @mock.patch.object(PortAudio, "reinit")
    @mock.patch.object(sd, "OutputStream")
    @mock.patch.object(sd, "query_devices")
    def test_reopen_retries_after_portaudio_reinit(
        self, qd, Stream, reinit
    ):
        """Failed reopen -> re-init -> second reopen succeeds."""
        reinit.return_value = True
        spk = self._speaker()
        spk._stream = None
        qd.return_value = _devices("XT220")
        Stream.side_effect = [_pa_error(), _live_stream()]
        self.assertTrue(spk._ensure_stream())
        self.assertEqual(Stream.call_count, 2)
        reinit.assert_called_once()

    @mock.patch.object(sd, "OutputStream")
    @mock.patch.object(sd, "query_devices")
    def test_live_stream_is_kept(self, qd, Stream):
        spk = self._speaker()
        spk._stream = _live_stream()
        self.assertTrue(spk._ensure_stream())
        Stream.assert_not_called()
        qd.assert_not_called()


class SpeakerIdleReleaseTest(unittest.TestCase):
    """The output stream is lazy (no eager open at boot) and closes
    after STREAM_IDLE_S of silence — an open context pins coreaudiod's
    PreventUserIdleSystemSleep assertion even while it plays zeros."""

    def _speaker(self):
        return Speaker({"enabled": True})

    def test_release_closes_silent_stream(self):
        spk = self._speaker()
        stream = _live_stream()
        spk._stream = stream
        spk._last_play_at = 0.0
        spk._release_stream_if_idle()
        stream.close.assert_called_once()
        self.assertIsNone(spk._stream)

    def test_recent_playback_keeps_stream(self):
        spk = self._speaker()
        spk._stream = _live_stream()
        spk._last_play_at = time.monotonic()
        spk._release_stream_if_idle()
        self.assertIsNotNone(spk._stream)

    def test_active_playback_keeps_stream(self):
        spk = self._speaker()
        stream = _live_stream()
        spk._stream = stream
        spk._playing = True
        spk._last_play_at = 0.0
        spk._release_stream_if_idle()
        self.assertIs(spk._stream, stream)
        stream.close.assert_not_called()

    def test_release_noop_without_stream(self):
        self._speaker()._release_stream_if_idle()  # must not raise

    def test_playback_end_marks_idle_start(self):
        """The callback stamps _last_play_at when the queue runs dry —
        the idle clock starts at the end of playback, not the push."""
        spk = self._speaker()
        spk._playing = True
        out = np.zeros((16, 1), dtype=np.float32)
        spk._audio_callback(out, 16, None, None)
        self.assertFalse(spk._playing)
        self.assertGreater(spk._last_play_at, 0.0)

    def test_silent_callback_does_not_restamp(self):
        """A silent stream re-stamping every tick would never look
        idle — only the playing->silent transition may stamp."""
        spk = self._speaker()
        spk._playing = False
        spk._last_play_at = 1.0
        out = np.zeros((16, 1), dtype=np.float32)
        spk._audio_callback(out, 16, None, None)
        self.assertEqual(spk._last_play_at, 1.0)

    def test_push_reopens_released_stream(self):
        """After an idle release the next _push_audio lazily reopens
        and the chunk is not stranded."""
        spk = self._speaker()
        released = _live_stream()
        spk._stream = released
        spk._last_play_at = 0.0
        spk._release_stream_if_idle()
        self.assertIsNone(spk._stream)
        with mock.patch.object(sd, "OutputStream") as Stream:
            Stream.return_value = _live_stream()
            spk._push_audio(np.zeros(8, dtype=np.float32), 44100)
        self.assertIs(spk._stream, Stream.return_value)
        self.assertEqual(spk._buffered, 8)
        self.assertTrue(spk._playing)
        self.assertGreater(spk._last_play_at, 0.0)

    def test_worker_opens_no_stream_at_boot(self):
        """Idle boot must not open the output context — that open is
        what pins the PreventUserIdleSystemSleep assertion."""
        spk = self._speaker()
        with mock.patch.object(sd, "OutputStream") as Stream:
            spk.warmup()
            time.sleep(0.05)
            spk.shutdown()
        Stream.assert_not_called()

    def test_worker_releases_stream_when_idle(self):
        spk = self._speaker()
        spk.IDLE_CHECK_S = 0.01
        spk._stream = _live_stream()
        spk._last_play_at = 0.0
        spk.warmup()
        try:
            for _ in range(200):
                if spk._stream is None:
                    break
                time.sleep(0.01)
            self.assertIsNone(spk._stream)
        finally:
            spk.shutdown()


if __name__ == "__main__":
    unittest.main()
