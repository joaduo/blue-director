"""Unit tests for beep spec resolution and buffer rendering.

Covers resolve_beep_specs (merge/validation over BEEP_DEFAULTS),
build_beep_buffer (count/gap/vol shaping) and Speaker.beep event
resolution — all with sounddevice mocked, no audio hardware needed.

Run: uv run python -m unittest tests.test_beeps -v
"""

import unittest
from unittest import mock

import numpy as np

from bluedirector.voice.tts import (
    BEEP_DEFAULTS,
    Speaker,
    build_beep_buffer,
    resolve_beep_specs,
)

SR = 24000


def _spec(**over):
    spec = dict(BEEP_DEFAULTS["start"])
    spec.update(over)
    return spec


class ResolveBeepSpecsTest(unittest.TestCase):
    def test_none_gives_defaults(self):
        self.assertEqual(resolve_beep_specs(None), BEEP_DEFAULTS)

    def test_partial_override_keeps_other_fields(self):
        specs = resolve_beep_specs({"start": {"freq": 440}})
        self.assertEqual(specs["start"]["freq"], 440.0)
        self.assertEqual(specs["start"]["ms"], BEEP_DEFAULTS["start"]["ms"])
        # untouched events stay at defaults
        self.assertEqual(specs["stop"], BEEP_DEFAULTS["stop"])

    def test_unknown_event_ignored(self):
        specs = resolve_beep_specs({"bogus": {"freq": 100}})
        self.assertNotIn("bogus", specs)

    def test_unknown_field_ignored(self):
        specs = resolve_beep_specs({"start": {"wat": 1}})
        self.assertNotIn("wat", specs["start"])

    def test_non_dict_event_ignored(self):
        specs = resolve_beep_specs({"start": 880})
        self.assertEqual(specs["start"], BEEP_DEFAULTS["start"])

    def test_bad_value_falls_back(self):
        specs = resolve_beep_specs({"start": {"freq": "loud"}})
        self.assertEqual(
            specs["start"]["freq"], BEEP_DEFAULTS["start"]["freq"]
        )

    def test_values_clamped(self):
        specs = resolve_beep_specs(
            {"start": {"freq": 99999, "count": 99, "vol": 4}}
        )
        self.assertEqual(specs["start"]["freq"], 20000.0)
        self.assertEqual(specs["start"]["count"], 10)
        self.assertEqual(specs["start"]["vol"], 1.0)


class BuildBeepBufferTest(unittest.TestCase):
    def test_single_pulse_length(self):
        buf = build_beep_buffer(_spec(ms=100), SR)
        self.assertEqual(buf.size, int(SR * 0.1))
        self.assertEqual(buf.dtype, np.float32)

    def test_count_and_gap_length(self):
        buf = build_beep_buffer(
            _spec(ms=100, count=3, gap_ms=50), SR
        )
        self.assertEqual(
            buf.size, 3 * int(SR * 0.1) + 2 * int(SR * 0.05)
        )

    def test_gap_is_silent(self):
        ms = int(SR * 0.1)
        buf = build_beep_buffer(_spec(ms=100, count=2, gap_ms=50), SR)
        gap = buf[ms : ms + int(SR * 0.05)]
        self.assertTrue(np.all(gap == 0.0))

    def test_vol_is_peak_amplitude(self):
        buf = build_beep_buffer(_spec(vol=0.4), SR)
        self.assertAlmostEqual(float(np.abs(buf).max()), 0.4, places=2)


class SpeakerBeepTest(unittest.TestCase):
    def _speaker(self, beeps=None):
        spk = Speaker({"enabled": True}, beeps=beeps)
        stream = mock.MagicMock()
        stream.active = True
        spk._stream = stream
        spk._stream_sr = SR
        return spk

    def test_beep_pushes_one_buffer(self):
        spk = self._speaker()
        spk.beep("start")
        self.assertEqual(len(spk._play_q), 1)
        spec = BEEP_DEFAULTS["start"]
        self.assertEqual(spk._play_q[0].size, int(SR * spec["ms"] / 1000))

    def test_configured_event_uses_spec(self):
        spk = self._speaker(
            beeps={
                "no_client": {
                    "freq": 220, "ms": 100, "count": 2, "gap_ms": 50,
                }
            }
        )
        spk.beep("no_client")
        self.assertEqual(
            spk._play_q[0].size,
            2 * int(SR * 0.1) + int(SR * 0.05),
        )

    def test_unknown_event_falls_back_to_start(self):
        spk = self._speaker()
        spk.beep("bogus")
        spec = BEEP_DEFAULTS["start"]
        self.assertEqual(spk._play_q[0].size, int(SR * spec["ms"] / 1000))

    def test_overrides_apply_for_one_shot(self):
        spk = self._speaker()
        spk.beep("start", ms=200)
        self.assertEqual(spk._play_q[0].size, int(SR * 0.2))
        # spec map untouched by the one-shot override
        self.assertEqual(
            spk._beep_specs["start"]["ms"], BEEP_DEFAULTS["start"]["ms"]
        )

    def test_disabled_speaker_stays_silent(self):
        spk = Speaker({"enabled": False})
        spk.beep("start")
        self.assertEqual(len(spk._play_q), 0)

    def test_dead_stream_stays_silent(self):
        spk = Speaker({"enabled": True})
        with mock.patch.object(spk, "_ensure_stream", return_value=False):
            spk.beep("start")
        self.assertEqual(len(spk._play_q), 0)


if __name__ == "__main__":
    unittest.main()
