"""Conversation memory — kind:"memory" records, sections, persistence."""

import json
import tempfile
import unittest
from pathlib import Path

from bluedirector.conversation import Conversation
from bluedirector.sessions import SessionStore


class MemoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.conv = Conversation()

    def test_set_and_get_section(self):
        out = self.conv.set_memory("goals", "ship the agents panel")
        self.assertTrue(out["ok"])
        self.assertEqual(out["section"], "goals")
        mem = self.conv.memory("goals")
        self.assertEqual(
            mem["goals"]["content"], "ship the agents panel"
        )
        self.assertIn("ts", mem["goals"])

    def test_memory_all_sections(self):
        self.conv.set_memory("projects", "bluebutton, blue-agent")
        self.conv.set_memory("goals", "v1 dispatch")
        mem = self.conv.memory()
        self.assertEqual(set(mem), {"projects", "goals"})

    def test_empty_content_deletes_section(self):
        self.conv.set_memory("goals", "x")
        self.conv.set_memory("goals", "")
        self.assertEqual(self.conv.memory(), {})
        self.assertEqual(self.conv.memory("goals"), {})

    def test_replace_keeps_single_entry(self):
        self.conv.set_memory("goals", "first")
        self.conv.set_memory("goals", "second")
        mem = self.conv.memory()
        self.assertEqual(len(mem), 1)
        self.assertEqual(mem["goals"]["content"], "second")

    def test_section_slugified(self):
        out = self.conv.set_memory("Current Goals!", "x")
        self.assertEqual(out["section"], "current-goals")
        bad = self.conv.set_memory("!!!", "x")
        self.assertIn("error", bad)

    def test_persists_through_session_jsonl(self):
        store = SessionStore(self.root / "conversations")
        self.addCleanup(store.close)
        s = store.create()
        s.close()
        session, _ = store.open(s.ref)
        self.conv.bind(session)
        self.conv.set_memory("projects", "blue-agent")
        session.close()
        # reload: memory records fold back, latest write wins
        _, records = store.open(s.ref)
        conv2 = Conversation()
        conv2.load(records)
        self.assertEqual(
            conv2.memory()["projects"]["content"], "blue-agent"
        )
        # memory records do not become chat messages
        self.assertEqual(conv2.history(), [])

    def test_latest_memory_record_wins_on_load(self):
        conv = Conversation()
        conv.load(
            [
                {
                    "kind": "memory",
                    "section": "goals",
                    "content": "old",
                    "ts": "t1",
                },
                {
                    "kind": "memory",
                    "section": "goals",
                    "content": "new",
                    "ts": "t2",
                },
                {
                    "kind": "memory",
                    "section": "goals",
                    "content": "",
                    "ts": "t3",
                },
            ]
        )
        # empty content = delete → section gone
        self.assertEqual(conv.memory(), {})

    def test_memory_record_shape_on_disk(self):
        store = SessionStore(self.root / "conversations")
        self.addCleanup(store.close)
        s = store.create()
        s.close()
        session, _ = store.open(s.ref)
        self.conv.bind(session)
        self.conv.set_memory("goals", "x")
        session.close()
        path = next((self.root / "conversations").rglob("*.jsonl"))
        lines = path.read_text().splitlines()
        rec = json.loads(lines[-1])
        self.assertEqual(rec["kind"], "memory")
        self.assertEqual(rec["section"], "goals")
        self.assertEqual(rec["content"], "x")


if __name__ == "__main__":
    unittest.main()
