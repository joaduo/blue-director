"""The secretary's music_mode tool: emits a live ``music_mode`` bus
event (``enter``/``interrupt``, optional ``text``) that Blue Smart
turns into its conversation/music transition — never stored, never
spoken itself.

Run: uv run python -m unittest tests.test_music_mode -v
"""

import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bluedirector.events import STORED_KINDS, EventBus  # noqa: E402
from bluedirector.secretary import Secretary  # noqa: E402


def _secretary(bus):
    """Bare-bones Secretary for calling the tool directly — it only
    touches self.bus."""
    sec = types.SimpleNamespace(bus=bus)
    sec._tool_music_mode = Secretary._tool_music_mode.__get__(sec)
    return sec


class MusicModeToolTest(unittest.TestCase):
    def setUp(self):
        self.bus = EventBus()
        self.queue = self.bus.subscribe()
        self.sec = _secretary(self.bus)

    def _event(self):
        ev = self.queue.get_nowait()
        self.assertEqual(ev.type, "music_mode")
        return ev.payload

    def test_enter_emits_the_event(self):
        out = self.sec._tool_music_mode("enter")
        self.assertEqual(out, {"ok": True, "action": "enter"})
        self.assertEqual(self._event()["action"], "enter")

    def test_interrupt_carries_the_text(self):
        out = self.sec._tool_music_mode("interrupt", text="algo pasó")
        self.assertTrue(out["ok"])
        ev = self._event()
        self.assertEqual(ev["action"], "interrupt")
        self.assertEqual(ev["text"], "algo pasó")

    def test_bare_interrupt_has_no_text(self):
        self.sec._tool_music_mode("interrupt")
        self.assertNotIn("text", self._event())

    def test_unknown_action_is_an_error_and_emits_nothing(self):
        out = self.sec._tool_music_mode("bogus")
        self.assertIn("unknown action", out["error"])
        self.assertTrue(self.queue.empty())

    def test_the_event_is_never_stored(self):
        stored = []
        self.bus.sink = stored.append
        self.bus.ref = "2026-11-23#001"
        self.sec._tool_music_mode("enter")
        self.assertEqual(stored, [])
        self.assertNotIn("music_mode", STORED_KINDS)


if __name__ == "__main__":
    unittest.main()
