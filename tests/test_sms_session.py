"""The secretary's sms_session_end tool: emits a live ``sms_session``
bus event (``action: "end"``) that the SMS client turns into a session
close — the phone holding the session stops receiving replies and
notifications. Never stored, never spoken itself.

Run: uv run python -m unittest tests.test_sms_session -v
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
    sec._tool_sms_session_end = (
        Secretary._tool_sms_session_end.__get__(sec)
    )
    return sec


class SmsSessionToolTest(unittest.TestCase):
    def setUp(self):
        self.bus = EventBus()
        self.queue = self.bus.subscribe()
        self.sec = _secretary(self.bus)

    def test_end_emits_the_event(self):
        out = self.sec._tool_sms_session_end()
        self.assertEqual(out, {"ok": True, "action": "end"})
        ev = self.queue.get_nowait()
        self.assertEqual(ev.type, "sms_session")
        self.assertEqual(ev.payload["action"], "end")

    def test_the_event_is_never_stored(self):
        stored = []
        self.bus.sink = stored.append
        self.bus.ref = "2026-12-06#001"
        self.sec._tool_sms_session_end()
        self.assertEqual(stored, [])
        self.assertNotIn("sms_session", STORED_KINDS)


if __name__ == "__main__":
    unittest.main()
