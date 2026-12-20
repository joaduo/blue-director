"""Unit tests for bluedirector.bookmarks — saved message bubbles
(store CRUD + dead-link handling) and the /bookmarks routes.

Run: uv run python -m unittest tests.test_bookmarks -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from bluedirector import bookmarks as bms
from bluedirector.events import EventBus
from bluedirector.server import api
from bluedirector.sessions import SessionStore


def _frame(seq, kind, text, ts=1.0):
    return {"seq": seq, "ts": ts, "kind": kind, "data": {"text": text}}


def _journal(eid, kind, text, seq=1):
    return {
        "kind": "event",
        "id": eid,
        "type": "journal",
        "frame": _frame(seq, kind, text),
    }


def _event_record(eid, etype, **payload):
    return {"kind": "event", "id": eid, "type": etype, **payload}


def _conversation(store, title, records):
    s = store.create(title)
    for r in records:
        s.lines.append({**r, "ref": s.ref})
    return s.ref


class _FakeSecretary:
    """Routes read ``mode_conflict`` off api.state.secretary."""

    mode_conflict = None


class BookmarkStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = SessionStore(
            Path(self.tmp.name) / "conversations", index_delay_s=30
        )
        self.addCleanup(self.store.close)
        self.ref = _conversation(
            self.store,
            "deploy notes",
            [
                _journal(1000, "user_message", "how do I deploy?"),
                _journal(1001, "thought", "thinking"),
                _journal(1002, "message", "run the deploy script"),
                _journal(1003, "user_message", "and rollback?"),
                _journal(1004, "message", "use --rollback"),
            ],
        )

    def test_add_and_list_fields(self):
        b, created = bms.add_bookmark(self.store, self.ref, 1002)
        self.assertTrue(created)
        self.assertEqual(b["ref"], self.ref)
        self.assertEqual(b["event_id"], 1002)
        self.assertEqual(b["frame_kind"], "message")
        self.assertEqual(b["role"], "agent")
        self.assertEqual(b["text"], "run the deploy script")
        self.assertEqual(b["context"], "how do I deploy?")
        self.assertEqual(b["title"], "deploy notes")
        self.assertFalse(b["dead"])
        listed = bms.list_bookmarks(self.store)
        self.assertEqual([x["id"] for x in listed], [b["id"]])

    def test_add_user_message(self):
        b, _ = bms.add_bookmark(self.store, self.ref, 1000)
        self.assertEqual(b["role"], "user")
        self.assertIsNone(b["context"])

    def test_add_idempotent(self):
        b1, _ = bms.add_bookmark(self.store, self.ref, 1002)
        b2, created = bms.add_bookmark(self.store, self.ref, 1002)
        self.assertFalse(created)
        self.assertEqual(b1["id"], b2["id"])
        self.assertEqual(len(bms.list_bookmarks(self.store)), 1)

    def test_add_validates_target(self):
        with self.assertRaises(KeyError):
            bms.add_bookmark(self.store, "2099-01-01#999", 1)
        with self.assertRaises(KeyError):
            bms.add_bookmark(self.store, self.ref, 9999)
        # A thought frame renders, but only message bubbles bookmark.
        with self.assertRaises(ValueError):
            bms.add_bookmark(self.store, self.ref, 1001)

    def test_add_rejects_non_journal_events(self):
        ref = _conversation(
            self.store, "x", [_event_record(7, "notice", text="hi")]
        )
        with self.assertRaises(ValueError):
            bms.add_bookmark(self.store, ref, 7)

    def test_primer_and_notes_stripped(self):
        ref = _conversation(
            self.store,
            "x",
            [
                _journal(
                    10,
                    "user_message",
                    "[System note: this conversation continues from an "
                    "earlier transcript.]\n...\nReply only to what "
                    "follows.]\nreal question\n\n[System note: the "
                    "default title is a placeholder]",
                )
            ],
        )
        b, _ = bms.add_bookmark(self.store, ref, 10)
        self.assertEqual(b["text"], "real question")

    def test_search_hits_each_field(self):
        b, _ = bms.add_bookmark(self.store, self.ref, 1002, note="deploy")
        hits = bms.list_bookmarks(self.store, q="deploy")
        self.assertEqual(len(hits), 1)
        hits = bms.list_bookmarks(self.store, q="rollback")
        self.assertEqual(len(hits), 0)
        bms.update_bookmark(self.store, b["id"], note="prod runbook")
        hits = bms.list_bookmarks(self.store, q="runbook")
        self.assertEqual(len(hits), 1)
        hits = bms.list_bookmarks(self.store, q="how do i deploy")
        self.assertEqual(len(hits), 1)  # context match

    def test_sort_orders(self):
        bms.add_bookmark(self.store, self.ref, 1000)
        bms.add_bookmark(self.store, self.ref, 1002)
        ref2 = _conversation(
            self.store, "alpha", [_journal(20, "message", "zzz text")]
        )
        bms.add_bookmark(self.store, ref2, 20)
        # date desc is the default — newest bookmark first.
        by_date = bms.list_bookmarks(self.store)
        self.assertEqual(by_date[0]["event_id"], 20)
        by_conv = bms.list_bookmarks(
            self.store, sort="conversation", order="asc"
        )
        self.assertEqual(by_conv[0]["title"], "alpha")
        by_text = bms.list_bookmarks(
            self.store, sort="text", order="asc"
        )
        self.assertEqual(by_text[-1]["text"], "zzz text")
        with self.assertRaises(ValueError):
            bms.list_bookmarks(self.store, sort="bogus")

    def test_scope_filter(self):
        ref2 = _conversation(
            self.store, "other", [_journal(20, "message", "m")]
        )
        bms.add_bookmark(self.store, self.ref, 1002)
        bms.add_bookmark(self.store, ref2, 20)
        scoped = bms.list_bookmarks(self.store, ref=ref2)
        self.assertEqual(len(scoped), 1)
        self.assertEqual(scoped[0]["ref"], ref2)

    def test_update_note_and_remove(self):
        b, _ = bms.add_bookmark(self.store, self.ref, 1000)
        b = bms.update_bookmark(self.store, b["id"], note="keep")
        self.assertEqual(b["note"], "keep")
        b = bms.update_bookmark(self.store, b["id"], note="  ")
        self.assertIsNone(b["note"])
        bms.remove_bookmark(self.store, b["id"])
        self.assertEqual(bms.list_bookmarks(self.store), [])
        with self.assertRaises(KeyError):
            bms.remove_bookmark(self.store, b["id"])
        with self.assertRaises(KeyError):
            bms.update_bookmark(self.store, b["id"], note="x")

    def test_target(self):
        b, _ = bms.add_bookmark(self.store, self.ref, 1004)
        t = bms.target(self.store, b["id"])
        self.assertEqual(
            t,
            {
                "ref": self.ref,
                "event_id": 1004,
                "frame_kind": "message",
                "role": "agent",
            },
        )
        with self.assertRaises(KeyError):
            bms.target(self.store, "nope")

    def test_dead_link_marks_and_target_refuses(self):
        b, _ = bms.add_bookmark(self.store, self.ref, 1002)
        other, _ = bms.add_bookmark(
            self.store,
            _conversation(
                self.store, "alive", [_journal(50, "message", "ok")]
            ),
            50,
        )
        self.store.delete(self.ref)
        listed = bms.list_bookmarks(self.store)
        dead = {x["id"]: x["dead"] for x in listed}
        self.assertTrue(dead[b["id"]])
        self.assertFalse(dead[other["id"]])
        with self.assertRaises(LookupError):
            bms.target(self.store, b["id"])

    def test_bookmarks_persist_across_reopen(self):
        b, _ = bms.add_bookmark(self.store, self.ref, 1000)
        self.store._index.flush_now()
        store2 = SessionStore(
            Path(self.tmp.name) / "conversations", index_delay_s=30
        )
        self.addCleanup(store2.close)
        self.assertEqual(
            [x["id"] for x in bms.list_bookmarks(store2)], [b["id"]]
        )


class BookmarkRoutesTest(unittest.TestCase):
    """The /bookmarks REST surface over a temp store."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = SessionStore(
            Path(self.tmp.name) / "conversations", index_delay_s=30
        )
        self.addCleanup(self.store.close)
        self.ref = _conversation(
            self.store,
            "deploy notes",
            [
                _journal(1000, "user_message", "how do I deploy?"),
                _journal(1002, "message", "run the deploy script"),
            ],
        )
        saved = {
            k: getattr(api.state, k, None)
            for k in ("sessions", "secretary", "bus")
        }
        self.addCleanup(self._restore, saved)
        api.state.sessions = self.store
        api.state.secretary = _FakeSecretary()
        api.state.bus = EventBus()
        self.client = TestClient(api)

    @staticmethod
    def _restore(saved):
        for k, v in saved.items():
            if v is None:
                try:
                    delattr(api.state, k)
                except AttributeError:
                    pass
            else:
                setattr(api.state, k, v)

    def test_crud_roundtrip(self):
        res = self.client.post(
            "/bookmarks", json={"ref": self.ref, "event_id": 1002}
        )
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["created"])
        bid = body["bookmark"]["id"]
        # Idempotent re-bookmark.
        res = self.client.post(
            "/bookmarks", json={"ref": self.ref, "event_id": 1002}
        )
        self.assertFalse(res.json()["created"])
        # List + scope + search.
        res = self.client.get("/bookmarks", params={"ref": self.ref})
        self.assertEqual([b["id"] for b in res.json()["bookmarks"]], [bid])
        res = self.client.get("/bookmarks", params={"q": "deploy"})
        self.assertEqual(len(res.json()["bookmarks"]), 1)
        res = self.client.get("/bookmarks", params={"q": "nope"})
        self.assertEqual(res.json()["bookmarks"], [])
        # Note patch.
        res = self.client.patch(
            f"/bookmarks/{bid}", json={"note": "prod"}
        )
        self.assertEqual(res.json()["bookmark"]["note"], "prod")
        # Jump target.
        res = self.client.get(f"/bookmarks/{bid}/target")
        self.assertEqual(res.json()["event_id"], 1002)
        # Delete.
        self.assertEqual(
            self.client.delete(f"/bookmarks/{bid}").status_code, 200
        )
        self.assertEqual(
            self.client.get(f"/bookmarks/{bid}/target").status_code, 404
        )

    def test_errors(self):
        self.assertEqual(
            self.client.post(
                "/bookmarks",
                json={"ref": "2099-01-01#999", "event_id": 1},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/bookmarks", json={"ref": self.ref, "event_id": 9999}
            ).status_code,
            404,
        )
        res = self.client.get("/bookmarks", params={"sort": "bogus"})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(
            self.client.delete("/bookmarks/nope").status_code, 404
        )

    def test_dead_bookmark_target_404s_structured(self):
        bid = self.client.post(
            "/bookmarks", json={"ref": self.ref, "event_id": 1000}
        ).json()["bookmark"]["id"]
        self.store.delete(self.ref)
        res = self.client.get(f"/bookmarks/{bid}/target")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.json()["detail"]["code"], "dead_bookmark")
        listed = self.client.get("/bookmarks").json()["bookmarks"]
        self.assertTrue(listed[0]["dead"])

    def test_mutations_emit_bus_event(self):
        q = api.state.bus.subscribe()
        res = self.client.post(
            "/bookmarks", json={"ref": self.ref, "event_id": 1000}
        )
        bid = res.json()["bookmark"]["id"]
        ev = q.get(timeout=2)
        self.assertEqual(ev.type, "bookmarks_changed")
        self.client.delete(f"/bookmarks/{bid}")
        ev = q.get(timeout=2)
        self.assertEqual(ev.type, "bookmarks_changed")


if __name__ == "__main__":
    unittest.main()
