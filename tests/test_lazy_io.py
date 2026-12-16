"""Unit tests for bluedirector.lazy_io (TimedFlusher, JsonlList, JsonFile).

Run: uv run python -m unittest discover -s tests -v
"""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from bluedirector.lazy_io import JsonFile, JsonlList, TimedFlusher


def wait_until(cond, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


class TimedFlusherTest(unittest.TestCase):
    def test_append_batches_puts_into_one_write(self):
        calls = []
        f = TimedFlusher(0.1, calls.append, mode="append")
        f.put("a")
        f.put("b")
        f.put("c")
        self.assertTrue(wait_until(lambda: calls))
        self.assertEqual(calls, [["a", "b", "c"]])
        f.close()

    def test_replace_keeps_latest_only(self):
        calls = []
        f = TimedFlusher(0.1, calls.append, mode="replace")
        f.put("a")
        f.put("b")
        f.put("c")
        self.assertTrue(wait_until(lambda: calls))
        self.assertEqual(calls, ["c"])
        f.close()

    def test_leading_edge_not_debounce(self):
        calls = []
        f = TimedFlusher(0.3, calls.append, mode="append")
        t0 = time.monotonic()
        f.put("a")
        time.sleep(0.25)
        f.put("b")  # must NOT extend the window (debounce -> flush ~0.55)
        self.assertTrue(wait_until(lambda: calls))
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.45)
        self.assertEqual(calls, [["a", "b"]])
        f.close()

    def test_flush_now_writes_immediately(self):
        calls = []
        f = TimedFlusher(60, calls.append, mode="append")
        f.put("a")
        f.flush_now()
        self.assertEqual(calls, [["a"]])
        f.close()

    def test_close_flushes_then_rejects_put(self):
        calls = []
        f = TimedFlusher(60, calls.append, mode="append")
        f.put("a")
        f.close()
        self.assertEqual(calls, [["a"]])
        with self.assertRaises(RuntimeError):
            f.put("b")

    def test_failure_keeps_pending_for_retry(self):
        calls = []
        attempts = []

        def writer(payload):
            attempts.append(payload)
            if len(attempts) == 1:
                raise OSError("disk full")
            calls.append(payload)

        f = TimedFlusher(0.05, writer, mode="append")
        f.put("a")
        self.assertTrue(wait_until(lambda: attempts))  # first flush failed
        f.put("b")  # re-arms; retry must carry "a" then "b"
        self.assertTrue(wait_until(lambda: calls))
        self.assertEqual(calls, [["a", "b"]])
        f.close()

    def test_pending_exposes_unflushed_payloads(self):
        f = TimedFlusher(60, lambda p: None, mode="append")
        self.assertIsNone(f.pending())
        f.put("x")
        self.assertEqual(f.pending(), ["x"])
        f.close()
        self.assertIsNone(f.pending())

    def test_bad_mode_rejected(self):
        with self.assertRaises(ValueError):
            TimedFlusher(0.1, lambda p: None, mode="nope")

    def test_drains_write_in_capture_order(self):
        """A slow older flush can't clobber a newer payload — the
        newer drain waits its turn instead of writing concurrently."""
        calls = []
        gate = threading.Event()

        def writer(payload):
            calls.append(payload)
            if payload == "old":
                gate.wait(2)

        f = TimedFlusher(0, writer, mode="replace")
        f.put("old")
        # "old"'s drain is captured and blocked inside the writer.
        self.assertTrue(wait_until(lambda: calls))
        f.put("new")
        time.sleep(0.05)  # let the "new" drain reach the write gate
        self.assertEqual(calls, ["old"])  # still waiting its turn
        gate.set()
        self.assertTrue(wait_until(lambda: calls[-1:] == ["new"]))
        f.close()

    def test_close_waits_for_inflight_drain(self):
        """A timer drain that already captured pending can still be
        mid-write when close() runs — close must wait for it instead
        of returning with the last write still in flight."""
        calls = []
        gate = threading.Event()

        def writer(payload):
            if payload == "old":
                gate.wait(2)
            calls.append(payload)

        f = TimedFlusher(0, writer, mode="replace")
        f.put("old")
        self.assertTrue(wait_until(lambda: not calls and f._seq == 1 or calls))
        # "old"'s drain captured the payload and is blocked in the
        # writer; a newer put rides the next drain.
        f.put("new")
        done = threading.Event()
        t = threading.Thread(target=lambda: (f.close(), done.set()))
        t.start()
        time.sleep(0.05)
        self.assertFalse(done.is_set())  # close can't outrun the writes
        gate.set()
        self.assertTrue(wait_until(done.is_set))
        t.join()
        self.assertEqual(calls, ["old", "new"])

    def test_failed_replace_restore_skipped_when_newer_put(self):
        """When a replace flush fails after a newer put already
        superseded it, restoring the old payload would clobber the
        newer write — it must be dropped instead."""
        calls = []
        gate = threading.Event()

        def writer(payload):
            if payload == "old":
                gate.wait(2)
                raise OSError("disk full")
            calls.append(payload)

        f = TimedFlusher(0, writer, mode="replace")
        f.put("old")
        self.assertTrue(wait_until(lambda: f._seq == 1))
        f.put("new")  # supersedes "old" while its write is blocked
        gate.set()  # "old" fails; "new" must not be clobbered
        self.assertTrue(wait_until(lambda: calls))
        self.assertEqual(calls, ["new"])
        self.assertIsNone(f.pending())
        f.close()
        self.assertEqual(calls, ["new"])

    def test_failed_replace_retries_when_still_newest(self):
        """A failed replace flush restores its payload for retry as
        long as no newer put arrived."""
        calls = []
        attempts = []

        def writer(payload):
            attempts.append(payload)
            if len(attempts) == 1:
                raise OSError("disk full")
            calls.append(payload)

        f = TimedFlusher(0.02, writer, mode="replace")
        f.put("a")
        self.assertTrue(wait_until(lambda: attempts))  # first failed
        self.assertTrue(wait_until(lambda: f.pending() == "a"))  # restored
        f.close()
        self.assertEqual(calls, ["a"])


class JsonlListTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "2026-10-30" / "001.jsonl"

    def test_append_and_iterate(self):
        f = JsonlList(self.path)
        msgs = [{"n": i, "t": f"msg {i} — español"} for i in range(5)]
        for m in msgs:
            f.append(m)
        self.assertEqual(list(f), msgs)
        f.close()

    def test_getitem_positive_negative(self):
        f = JsonlList(self.path)
        for i in range(4):
            f.append({"n": i})
        self.assertEqual(f[0], {"n": 0})
        self.assertEqual(f[2], {"n": 2})
        self.assertEqual(f[-1], {"n": 3})
        self.assertEqual(f[-4], {"n": 0})
        with self.assertRaises(IndexError):
            f[4]
        with self.assertRaises(IndexError):
            f[-5]
        f.close()

    def test_slice(self):
        f = JsonlList(self.path)
        for i in range(5):
            f.append({"n": i})
        self.assertEqual(f[1:3], [{"n": 1}, {"n": 2}])
        self.assertEqual(f[-2:], [{"n": 3}, {"n": 4}])
        f.close()

    def test_len(self):
        f = JsonlList(self.path)
        self.assertEqual(len(f), 0)
        f.append({"a": 1})
        f.append({"b": 2})
        self.assertEqual(len(f), 2)
        f.close()

    def test_head_and_tail(self):
        f = JsonlList(self.path)
        for i in range(6):
            f.append({"n": i})
        self.assertEqual(f.head(2), [{"n": 0}, {"n": 1}])
        self.assertEqual(f.tail(2), [{"n": 4}, {"n": 5}])
        self.assertEqual(len(f.tail(99)), 6)
        self.assertEqual(f.head(0), [])
        f.close()

    def test_torn_trailing_line_invisible(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(
            b'{"n":0}\n{"n":1}\n{"n":2}\n{"n":3,"partial'
        )
        f = JsonlList(self.path)
        self.assertEqual(len(f), 3)
        self.assertEqual(f[-1], {"n": 2})
        self.assertEqual(f.tail(2), [{"n": 1}, {"n": 2}])
        self.assertEqual(len(list(f)), 3)
        f.close()

    def test_persistence_reopen(self):
        f = JsonlList(self.path)
        f.append({"msg": "hola"})
        f.close()
        g = JsonlList(self.path)
        self.assertEqual(list(g), [{"msg": "hola"}])
        g.close()

    def test_empty_file(self):
        f = JsonlList(self.path)
        self.assertEqual(len(f), 0)
        self.assertEqual(list(f), [])
        self.assertEqual(f.head(3), [])
        self.assertEqual(f.tail(3), [])
        with self.assertRaises(IndexError):
            f[0]
        f.close()

    def test_creates_parent_dirs(self):
        deep = Path(self.tmp.name) / "a" / "b" / "c.jsonl"
        f = JsonlList(deep)
        f.append({"x": 1})
        f.close()
        self.assertTrue(deep.exists())

    def test_buffered_mode_reads_see_pending(self):
        f = JsonlList(self.path, write_delay_s=30)
        f.append({"n": 0})
        f.append({"n": 1})
        self.assertEqual(len(f), 2)
        self.assertEqual(f[-1], {"n": 1})
        self.assertEqual(list(f), [{"n": 0}, {"n": 1}])
        self.assertEqual(f.tail(1), [{"n": 1}])
        self.assertEqual(f.head(1), [{"n": 0}])
        self.assertEqual(self.path.read_bytes(), b"")  # nothing flushed yet
        f.flush_now()
        self.assertEqual(len(list(f)), 2)
        lines = self.path.read_text().splitlines()
        self.assertEqual([json.loads(l) for l in lines], [{"n": 0}, {"n": 1}])
        f.close()

    def test_buffered_mode_timer_flushes(self):
        f = JsonlList(self.path, write_delay_s=0.05)
        f.append({"n": 0})
        self.assertTrue(
            wait_until(
                lambda: self.path.exists()
                and self.path.read_bytes() != b""
            )
        )
        self.assertEqual(json.loads(self.path.read_text()), {"n": 0})
        f.close()

    def test_buffered_and_disk_lines_merge(self):
        f = JsonlList(self.path)
        f.append({"n": 0})
        f.close()
        g = JsonlList(self.path, write_delay_s=30)
        g.append({"n": 1})
        self.assertEqual(len(g), 2)
        self.assertEqual(g[0], {"n": 0})
        self.assertEqual(g[-1], {"n": 1})
        self.assertEqual(g.tail(2), [{"n": 0}, {"n": 1}])
        g.close()

    def test_append_after_flush(self):
        f = JsonlList(self.path, write_delay_s=0.05)
        f.append({"n": 0})
        self.assertTrue(
            wait_until(
                lambda: self.path.exists()
                and self.path.stat().st_size > 0
            )
        )
        f.append({"n": 1})
        f.flush_now()
        self.assertEqual([m["n"] for m in f], [0, 1])
        f.close()


class JsonFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "conversations" / "index.json"

    def test_missing_file_data_empty(self):
        jf = JsonFile(self.path, delay_s=30)
        self.assertEqual(jf.data(), {})
        jf.close()

    def test_update_and_flush(self):
        jf = JsonFile(self.path, delay_s=30)
        jf.update(lambda d: d.setdefault("recent", []).append("a"))
        self.assertFalse(self.path.exists())  # batched, not yet written
        jf.flush_now()
        doc = json.loads(self.path.read_text())
        self.assertEqual(doc, {"recent": ["a"]})
        jf.close()

    def test_batched_updates_single_write(self):
        jf = JsonFile(self.path, delay_s=0.2)
        for i in range(10):
            jf.update(lambda d, i=i: d.__setitem__(f"k{i}", i))
        self.assertFalse(self.path.exists())
        self.assertTrue(wait_until(lambda: self.path.exists()))
        doc = json.loads(self.path.read_text())
        self.assertEqual(doc, {f"k{i}": i for i in range(10)})
        jf.close()

    def test_touch_after_direct_mutation(self):
        jf = JsonFile(self.path, delay_s=30)
        jf.data()["n"] = 5
        self.assertFalse(self.path.exists())  # not marked yet
        jf.touch()
        jf.flush_now()
        self.assertEqual(json.loads(self.path.read_text())["n"], 5)
        jf.close()

    def test_data_is_cached_and_live(self):
        jf = JsonFile(self.path, delay_s=30)
        jf.update(lambda d: d.__setitem__("a", 1))
        self.assertIs(jf.data(), jf.data())
        self.assertEqual(jf.data()["a"], 1)
        jf.close()

    def test_corrupt_file_starts_empty(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{corrupt!!")
        jf = JsonFile(self.path, delay_s=30)
        self.assertEqual(jf.data(), {})
        jf.close()

    def test_atomic_write_leaves_no_tmp(self):
        jf = JsonFile(self.path, delay_s=30)
        jf.update(lambda d: d.__setitem__("x", 1))
        jf.flush_now()
        leftovers = list(self.path.parent.glob("*.tmp"))
        self.assertEqual(leftovers, [])
        jf.close()

    def test_close_flushes_and_rejects(self):
        jf = JsonFile(self.path, delay_s=30)
        jf.update(lambda d: d.__setitem__("x", 1))
        jf.close()
        self.assertEqual(json.loads(self.path.read_text())["x"], 1)
        with self.assertRaises(RuntimeError):
            jf.touch()

    def test_reopen_sees_persisted_doc(self):
        jf = JsonFile(self.path, delay_s=30)
        jf.update(lambda d: d.__setitem__("recent", ["r1", "r2"]))
        jf.close()
        jf2 = JsonFile(self.path, delay_s=30)
        self.assertEqual(jf2.data(), {"recent": ["r1", "r2"]})
        jf2.close()


if __name__ == "__main__":
    unittest.main()
