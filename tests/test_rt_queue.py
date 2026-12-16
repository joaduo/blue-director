"""Unit tests for DropOldestQueue — the bounded drop-oldest pipe the
real-time audio paths (HUD client queue, STT /stream intake) share.

Run: uv run python -m unittest tests.test_rt_queue -v
"""

import unittest

from bluedirector.voice.rt_queue import DropOldestQueue


class DropOldestQueueTest(unittest.TestCase):
    def test_fifo_within_bound(self):
        q = DropOldestQueue(3)
        q.put("a")
        q.put("b")
        self.assertEqual(q.get(), "a")
        self.assertEqual(q.get(), "b")
        self.assertEqual(q.dropped, 0)

    def test_full_queue_evicts_oldest(self):
        q = DropOldestQueue(3)
        for i in range(5):
            q.put(i)
        self.assertEqual(q.qsize(), 3)
        self.assertEqual(q.dropped, 2)
        self.assertEqual(q.get(), 2)  # 0 and 1 were evicted
        self.assertEqual(q.get(), 3)
        self.assertEqual(q.get(), 4)

    def test_put_returns_eviction_count(self):
        q = DropOldestQueue(2)
        self.assertEqual(q.put(1), 0)
        self.assertEqual(q.put(2), 0)
        self.assertEqual(q.put(3), 1)
        self.assertEqual(q.put(4), 1)
        self.assertEqual(q.put(5), 1)

    def test_sentinel_survives_a_full_queue(self):
        """The None end marker is put last and is never evicted —
        consumers always see the tail end of the stream."""
        q = DropOldestQueue(2)
        q.put("a")
        q.put("b")
        q.put(None)
        self.assertEqual(q.get(), "b")
        self.assertIsNone(q.get())


if __name__ == "__main__":
    unittest.main()
