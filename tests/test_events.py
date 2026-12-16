"""Event ids and storage of the secretary bus (bluedirector.events).

Run: uv run python -m unittest tests.test_events -v
"""

import time
import unittest

from bluedirector.events import IDS_PER_MS, EventBus, IdGenerator


class IdGeneratorTest(unittest.TestCase):
    def test_utc_millisecond_based(self):
        ids = IdGenerator()
        first = ids.next()
        self.assertAlmostEqual(first // IDS_PER_MS / 1000, time.time(), delta=2)

    def test_strictly_increasing_within_one_ms(self):
        ids = IdGenerator(clock=lambda: 1_000)
        got = [ids.next() for _ in range(5)]
        self.assertEqual(got, [1_000_000, 1_000_001, 1_000_002, 1_000_003, 1_000_004])

    def test_clock_step_back_keeps_increasing(self):
        clock = [2_000]
        ids = IdGenerator(clock=lambda: clock[0])
        a = ids.next()
        clock[0] = 1_000
        b = ids.next()
        self.assertEqual(b, a + 1)
        clock[0] = 3_000
        self.assertEqual(ids.next(), 3_000_000)

    def test_seed_after_restart(self):
        ids = IdGenerator(clock=lambda: 1_000)
        ids.seed(5_000_000)
        self.assertEqual(ids.next(), 5_000_001)


class StoredKindsTest(unittest.TestCase):
    def test_stored_kinds_carry_ref_and_reach_the_sink(self):
        bus = EventBus()
        stored = []
        bus.sink = stored.append
        bus.ref = "2026-11-17#001"
        bus.emit("agent_message", text="hi", turn_id="t1")
        bus.emit("agent_chunk", text="h", turn_id="t1")
        bus.emit("client_presence", web=1)
        self.assertEqual([e["type"] for e in stored], ["agent_message"])
        self.assertEqual(stored[0]["ref"], "2026-11-17#001")

    def test_nothing_is_stored_without_a_conversation(self):
        bus = EventBus()
        stored = []
        bus.sink = stored.append
        bus.emit("agent_message", text="hi")
        self.assertEqual(stored, [])

    def test_subscribers_get_live_events_only(self):
        bus = EventBus()
        bus.emit("agent_message", text="old")
        q = bus.subscribe()
        self.assertTrue(q.empty())
        ev = bus.emit("agent_message", text="new")
        self.assertEqual(q.get_nowait().id, ev.id)

    def test_connected(self):
        bus = EventBus()
        q = bus.subscribe({"client": "mobile", "client_id": "blue-smart-1"})
        self.assertTrue(bus.connected("blue-smart-1"))
        bus.unsubscribe(q)
        self.assertFalse(bus.connected("blue-smart-1"))


if __name__ == "__main__":
    unittest.main()
