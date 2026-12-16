"""Unit tests for the Recorder's input-stream lifecycle: a take opens
the stream, the WAV writer and per-take taps are fed, and everything
gets its ``None`` sentinel when the take ends.

sounddevice is mocked; no audio hardware needed.

Run: uv run python -m unittest tests.test_recorder_stream -v
"""

import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import sounddevice as sd

from bluedirector.voice import config as voice_config
from bluedirector.voice.recorder import (
    AlreadyRecording,
    NotRecording,
    Recorder,
)


def _devices(*names):
    return [
        {
            "name": n,
            "max_input_channels": 1,
            "max_output_channels": 2,
            "default_samplerate": 48000.0,
        }
        for n in names
    ]


def _live_stream():
    s = mock.MagicMock()
    s.active = True
    return s


class RecorderStreamTest(unittest.TestCase):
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
        self.rec.save_recordings = True
        self.rec.OPEN_RETRY_S = 0
        self.rec.device = 1
        self.rec.device_name = "XT220"
        qd = mock.patch.object(
            sd, "query_devices", return_value=_devices("Other", "XT220")
        )
        self.addCleanup(qd.stop)
        qd.start()
        stream = mock.patch.object(sd, "InputStream")
        self.addCleanup(stream.stop)
        self.Stream = stream.start()
        self.Stream.return_value = _live_stream()

    def _callback(self):
        """The sd callback passed to the mocked InputStream."""
        return self.Stream.call_args.kwargs["callback"]

    def _block(self):
        return np.ones((64, 1), dtype=np.int16)

    def test_take_stop_closes_stream(self):
        self.rec.start()
        self.assertTrue(self.rec.streaming)
        self.rec.stop()
        self.assertFalse(self.rec.streaming)
        self.Stream.return_value.close.assert_called_once()

    def test_per_take_taps_see_none_on_take_end(self):
        """Per-take taps (the VAD segmenter) are fed while the take
        runs and get a sentinel on take end."""
        tap = queue.Queue()
        self.rec.taps.append(tap)
        self.rec.start()
        self._callback()(self._block())
        self.assertIsNotNone(tap.get(timeout=1))
        self.rec.stop()
        self.assertIsNone(tap.get(timeout=1))  # take-end sentinel
        self.assertFalse(self.rec.streaming)

    def test_start_while_take_raises(self):
        self.rec.start()
        self.addCleanup(lambda: self.rec.stop())
        with self.assertRaises(AlreadyRecording):
            self.rec.start()

    def test_stop_without_take_raises(self):
        with self.assertRaises(NotRecording):
            self.rec.stop()

    def test_failed_stream_open_rolls_back_take(self):
        self.rec.OPEN_ATTEMPTS = 1  # never reach the PA re-init path
        self.Stream.side_effect = sd.PortAudioError("no device", -9999)
        with self.assertRaises(sd.PortAudioError):
            self.rec.start()
        self.assertFalse(self.rec.streaming)
        self.assertFalse(self.rec.recording)


if __name__ == "__main__":
    unittest.main()
