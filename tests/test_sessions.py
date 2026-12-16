"""Unit tests for bluedirector.sessions (SessionStore) and session wiring
in Secretary (echo agent via a fake sidecar — no real agent needed).

Run: uv run python -m unittest discover -s tests -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import json
import queue
import tempfile
import unittest
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient

from bluedirector.conversation import Conversation
from bluedirector.events import EventBus
from bluedirector.server import api
from bluedirector.secretary import (
    ActiveConversationError,
    ConversationChoiceError,
    ModeConflictError,
    TITLE_REMINDER_NOTE,
    _sentence_deltas,
)
from bluedirector.agent_chat import AgentTurn
from bluedirector.sidecar_client import BlueApiError
from tests.blue_fakes import make_echo_secretary, make_runner
from bluedirector.sessions import (
    SessionStore,
    _MONTHS,
    _WEEKDAYS,
    archived_view,
    organize_view,
)

TODAY = date.today().isoformat()


class _FakeChat:
    """Agent chat stand-in (planted on an echo secretary's current
    conversation): records every prompt it would send and replies with
    nothing (the turn ends as "(no reply)")."""

    blue_id = "fake-001"  # bound: no transcript primer
    agent = "devin"
    model = None

    def __init__(self):
        self.sent = []

    def pending_messages(self):
        return []

    def send_stream(self, text):
        self.sent.append(text)
        return AgentTurn([])
        yield  # generator


class SessionStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "conversations"
        self.store = SessionStore(self.root, index_delay_s=30)
        self.addCleanup(self.store.close)

    def test_create_writes_meta_and_ref(self):
        s = self.store.create()
        self.assertEqual(s.ref, f"{TODAY}#001")
        path = self.root / TODAY / "001.jsonl"
        self.assertTrue(path.exists())
        meta = json.loads(path.read_text().splitlines()[0])
        self.assertEqual(meta["kind"], "meta")
        self.assertEqual(meta["title_source"], "auto")
        s.close()

    def test_create_default_label(self):
        s = self.store.create()
        # "Friday Oct 30 - N1" style: weekday, month, day, N<num>
        d = date.today()
        self.assertRegex(s.title, r"^\w+ \w{3} \d+ - N1$")
        self.assertIn(_WEEKDAYS[d.weekday()], s.title)
        self.assertIn(f"{_MONTHS[d.month - 1]} {d.day}", s.title)
        self.assertEqual(s.title_source, "auto")
        s.close()

    def test_create_explicit_title_source(self):
        s = self.store.create(title="Mi tema")
        self.assertEqual(s.title, "Mi tema")
        self.assertEqual(s.title_source, "explicit")
        s.close()

    def test_create_numbers_within_day(self):
        a = self.store.create()
        b = self.store.create()
        self.assertEqual(a.ref, f"{TODAY}#001")
        self.assertEqual(b.ref, f"{TODAY}#002")

    def test_append_persists_record(self):
        s = self.store.create()
        s.append({"kind": "msg", "role": "user", "text": "hola", "ts": "t"})
        s.append({"kind": "tool", "name": "x", "args": {}, "response": {}, "ts": "t"})
        records = list(s.lines)
        self.assertEqual([r["kind"] for r in records], ["meta", "msg", "tool"])

    def test_open_continues_in_place(self):
        s = self.store.create()
        s.append({"kind": "msg", "role": "user", "text": "hola", "ts": "t"})
        s.close()
        session, records = self.store.open(f"{TODAY}#001")
        self.assertEqual(len(records), 2)  # meta + msg
        session.append({"kind": "msg", "role": "agent", "text": "ok", "ts": "t"})
        session.close()
        self.assertEqual(len(self.store.read("1")), 3)

    def test_resolve_forms(self):
        s = self.store.create()
        s.close()
        self.assertEqual(self.store.resolve(f"{TODAY}#1"), f"{TODAY}#001")
        self.assertEqual(self.store.resolve(f"{TODAY}/1"), f"{TODAY}#001")
        self.assertEqual(self.store.resolve("1"), f"{TODAY}#001")
        self.assertEqual(self.store.resolve("latest"), f"{TODAY}#001")
        self.assertIsNone(self.store.resolve("999"))
        self.assertIsNone(self.store.resolve("no such thing"))

    def test_resolve_title(self):
        s = self.store.create()
        s.set_title("Chatterbox voice tuning")
        s.close()
        self.assertEqual(
            self.store.resolve("voice tuning"), f"{TODAY}#001"
        )

    def test_set_title_appends_meta(self):
        s = self.store.create()
        s.set_title("Título en español")
        records = list(s.lines)
        self.assertEqual(records[-1]["kind"], "meta")
        self.assertEqual(records[-1]["title"], "Título en español")
        self.assertEqual(records[-1]["title_source"], "explicit")
        self.assertEqual(s.title, "Título en español")
        self.assertEqual(s.title_source, "explicit")

    def test_rename_closed_session(self):
        s = self.store.create()
        ref = s.ref
        s.close()
        canonical = self.store.rename(ref, "Nuevo nombre")
        self.assertEqual(canonical, ref)
        records = self.store.read(ref)
        metas = [r for r in records if r["kind"] == "meta"]
        self.assertEqual(metas[-1]["title"], "Nuevo nombre")
        self.assertEqual(metas[-1]["title_source"], "explicit")
        entry = next(e for e in self.store.recent() if e["ref"] == ref)
        self.assertEqual(entry["title"], "Nuevo nombre")
        _, entries = self.store.list_day(TODAY)
        self.assertEqual(entries[0]["title"], "Nuevo nombre")

    def test_rename_open_session_updates_object(self):
        s = self.store.create()
        self.store.rename(s.ref, "Vivo")
        self.assertEqual(s.title, "Vivo")
        self.assertEqual(s.title_source, "explicit")
        s.close()

    def test_rename_unknown_raises(self):
        with self.assertRaises(KeyError):
            self.store.rename("99", "x")

    def test_archive_closed_session_appends_meta(self):
        s = self.store.create()
        ref = s.ref
        s.close()
        canonical = self.store.archive(ref, True)
        self.assertEqual(canonical, ref)
        records = self.store.read(ref)
        metas = [r for r in records if r["kind"] == "meta"]
        self.assertIs(metas[-1]["archived"], True)
        entry = self.store.entry(ref)
        self.assertIs(entry["archived"], True)
        # Unarchiving is another meta record — last one wins.
        self.store.archive(ref, False)
        self.assertIs(self.store.entry(ref)["archived"], False)

    def test_archive_open_session(self):
        s = self.store.create()
        self.store.archive(s.ref, True)
        self.assertIs(self.store.entry(s.ref)["archived"], True)
        _, entries = self.store.list_day(TODAY)
        self.assertIs(entries[0]["archived"], True)

    def test_archive_unknown_raises(self):
        with self.assertRaises(KeyError):
            self.store.archive("99", True)

    def test_archived_view_filter(self):
        a = self.store.create()
        b = self.store.create()
        a.close()
        b.close()
        self.store.archive(a.ref, True)
        _, entries = self.store.list_day(TODAY)
        self.assertEqual(
            [e["ref"] for e in archived_view(entries, None)], [b.ref]
        )
        self.assertEqual(
            [e["ref"] for e in archived_view(entries, "only")], [a.ref]
        )
        self.assertEqual(
            len(archived_view(entries, "all")), 2
        )

    def test_create_with_projects_files_from_record_one(self):
        s = self.store.create(projects=["alpha", "beta"])
        path = self.root / TODAY / "001.jsonl"
        meta = json.loads(path.read_text().splitlines()[0])
        self.assertEqual(meta["projects"], ["alpha", "beta"])
        self.assertEqual(s.projects, ["alpha", "beta"])
        entry = self.store.entry(s.ref)
        self.assertEqual(entry["projects"], ["alpha", "beta"])
        s.close()

    def test_organize_appends_meta_records_last_wins(self):
        s = self.store.create()
        self.store.organize(s.ref, projects=["alpha"], tags=["x"])
        records = list(s.lines)
        self.assertEqual(records[-1]["kind"], "meta")
        self.assertEqual(records[-1]["projects"], ["alpha"])
        self.assertEqual(records[-1]["tags"], ["x"])
        self.assertEqual(s.projects, ["alpha"])
        # A later record replaces only the field it carries.
        self.store.organize(s.ref, tags=["y", "z"])
        self.assertEqual(s.projects, ["alpha"])
        self.assertEqual(s.tags, ["y", "z"])
        entry = self.store.entry(s.ref)
        self.assertEqual(entry["projects"], ["alpha"])
        self.assertEqual(entry["tags"], ["y", "z"])
        # Empty list clears a field.
        self.store.organize(s.ref, projects=[])
        self.assertEqual(s.projects, [])
        self.assertEqual(s.tags, ["y", "z"])
        s.close()

    def test_organize_closed_session(self):
        s = self.store.create()
        ref = s.ref
        s.close()
        self.store.organize(ref, projects=["alpha"])
        self.assertEqual(self.store.entry(ref)["projects"], ["alpha"])
        # And it survives reopen — the session object carries it.
        session, _ = self.store.open(ref)
        self.assertEqual(session.projects, ["alpha"])
        session.close()

    def test_organize_unknown_raises(self):
        with self.assertRaises(KeyError):
            self.store.organize("99", projects=["x"])

    def test_organize_view_filters(self):
        a = self.store.create()
        b = self.store.create()
        c = self.store.create()
        for s in (a, b, c):
            s.close()
        self.store.organize(a.ref, projects=["alpha"], tags=["x"])
        self.store.organize(
            b.ref, projects=["alpha", "beta"], tags=["x", "y"]
        )
        self.store.organize(c.ref, tags=["z"])
        _, entries = self.store.list_day(TODAY)
        self.assertEqual(
            [e["ref"] for e in organize_view(entries, project="alpha")],
            [a.ref, b.ref],
        )
        self.assertEqual(
            [e["ref"] for e in organize_view(entries, project="beta")],
            [b.ref],
        )
        # Every requested name must sit on the entry (AND).
        self.assertEqual(
            [
                e["ref"]
                for e in organize_view(
                    entries, project=["alpha", "beta"]
                )
            ],
            [b.ref],
        )
        self.assertEqual(
            [e["ref"] for e in organize_view(entries, tags="x")],
            [a.ref, b.ref],
        )
        self.assertEqual(
            [
                e["ref"]
                for e in organize_view(
                    entries, project="alpha", tags="y"
                )
            ],
            [b.ref],
        )
        # No filters — the listing passes through.
        self.assertEqual(len(organize_view(entries)), 3)

    def test_resolve_by_default_label(self):
        s = self.store.create()
        s.close()
        d = date.today()
        weekday = _WEEKDAYS[d.weekday()].lower()
        month_day = f"{_MONTHS[d.month - 1]} {d.day}".lower()
        self.assertEqual(self.store.resolve(weekday), s.ref)
        self.assertEqual(self.store.resolve(month_day), s.ref)

    def test_title_source_survives_reopen(self):
        s = self.store.create()
        s.set_title("LLM title", "llm")
        ref = s.ref
        s.close()
        session, _ = self.store.open(ref)
        self.assertEqual(session.title, "LLM title")
        self.assertEqual(session.title_source, "llm")

    def test_old_file_without_source_defaults(self):
        # file predating title_source: titled -> explicit, untitled -> auto
        old_dir = self.root / TODAY
        old_dir.mkdir(parents=True, exist_ok=True)
        (old_dir / "009.jsonl").write_text(
            '{"kind":"meta","id":"x","created_at":"t","title":null}\n'
        )
        (old_dir / "010.jsonl").write_text(
            '{"kind":"meta","id":"y","created_at":"t","title":"Viejo"}\n'
        )
        _, entries = self.store.list_day(TODAY)
        by_ref = {e["ref"]: e for e in entries}
        self.assertEqual(by_ref[f"{TODAY}#009"]["title_source"], "auto")
        self.assertEqual(by_ref[f"{TODAY}#010"]["title_source"], "explicit")

    def test_list_day_defaults_to_latest_active(self):
        # fake a conversation from a week ago
        old = self.root / "2026-10-20"
        old.mkdir(parents=True)
        (old / "001.jsonl").write_text(
            '{"kind":"meta","id":"x","created_at":"t","title":null}\n'
        )
        day, entries = self.store.list_day(None)
        self.assertEqual(day, "2026-10-20")
        self.assertEqual(len(entries), 1)
        s = self.store.create()
        s.close()
        day, entries = self.store.list_day(None)
        self.assertEqual(day, TODAY)
        self.assertEqual(len(entries), 1)
        day, entries = self.store.list_day("2026-10-20")
        self.assertEqual(len(entries), 1)

    def test_entry_reports_counts_and_title(self):
        s = self.store.create()
        s.append({"kind": "msg", "role": "user", "text": "a", "ts": "t1"})
        s.append({"kind": "msg", "role": "agent", "text": "b", "ts": "t2"})
        s.set_title("Mi charla")
        s.close()
        _, entries = self.store.list_day(TODAY)
        self.assertEqual(entries[0]["msg_count"], 2)
        self.assertEqual(entries[0]["title"], "Mi charla")
        self.assertEqual(entries[0]["last_ts"], "t2")

    def test_index_mru_order_and_title(self):
        a = self.store.create()
        b = self.store.create()
        a.append({"kind": "msg", "role": "user", "text": "x", "ts": "t"})
        b.append({"kind": "msg", "role": "user", "text": "y", "ts": "t"})
        a.append({"kind": "msg", "role": "user", "text": "z", "ts": "t"})
        refs = [e["ref"] for e in self.store.recent()]
        self.assertEqual(refs[0], a.ref)  # most recently touched first
        a.set_title("Primera")
        entry = next(e for e in self.store.recent() if e["ref"] == a.ref)
        self.assertEqual(entry["title"], "Primera")

    def test_index_unbounded(self):
        # No cap: every conversation stays in the index until deleted.
        sessions = [self.store.create() for _ in range(25)]
        for s in sessions:
            s.append({"kind": "msg", "role": "user", "text": "x", "ts": "t"})
        recent = self.store.recent()
        self.assertEqual(len(recent), len(sessions))
        self.assertEqual(
            [e["ref"] for e in recent],
            [s.ref for s in reversed(sessions)],
        )

    def test_index_reconciles_with_files_on_boot(self):
        a = self.store.create(title="Alpha")
        b = self.store.create(title="Beta")
        a.append({"kind": "msg", "role": "user", "text": "x", "ts": "t"})
        a.close()
        b.close()
        self.store.close()
        # Hand-edit the index: drop b's row, add a stale row pointing
        # at a conversation file that does not exist.
        index_path = self.root / "index.json"
        doc = json.loads(index_path.read_text())
        doc["recent"] = [
            e for e in doc["recent"] if e["ref"] != b.ref
        ] + [
            {
                "ref": f"{TODAY}#099",
                "title": "Ghost",
                "last_used_at": "2999-01-01T00:00:00",
            }
        ]
        index_path.write_text(json.dumps(doc))
        store2 = SessionStore(self.root, index_delay_s=30)
        self.addCleanup(store2.close)
        recent = store2.recent()
        refs = {e["ref"] for e in recent}
        self.assertEqual(refs, {a.ref, b.ref})
        entry_b = next(e for e in recent if e["ref"] == b.ref)
        self.assertEqual(entry_b["title"], "Beta")
        # Backfilled last_used_at comes from the file's meta.
        self.assertEqual(
            entry_b["last_used_at"],
            store2.entry(b.ref)["created_at"],
        )

    def test_index_persists_across_stores(self):
        s = self.store.create(title="Guardada")
        s.append({"kind": "msg", "role": "user", "text": "x", "ts": "t"})
        s.close()
        self.store.close()
        store2 = SessionStore(self.root, index_delay_s=30)
        self.addCleanup(store2.close)
        recent = store2.recent()
        self.assertEqual(recent[0]["ref"], s.ref)
        self.assertEqual(recent[0]["title"], "Guardada")

    def test_open_unknown_raises(self):
        with self.assertRaises(KeyError):
            self.store.open("42")

    def test_check_mode_stamps_when_missing(self):
        self.assertIsNone(self.store.mode())
        self.assertIsNone(self.store.check_mode("records"))
        self.assertEqual(self.store.mode(), "records")

    def test_check_mode_match_and_conflict(self):
        self.store.check_mode("records")
        self.assertIsNone(self.store.check_mode("records"))
        conflict = self.store.check_mode("journal")
        self.assertEqual(conflict["stored"], "records")
        self.assertEqual(conflict["configured"], "journal")
        self.assertEqual(conflict["store_dir"], str(self.root))
        # A mismatch leaves the stamp (and the store) untouched.
        self.assertEqual(self.store.mode(), "records")

    def test_delete_removes_file_index_and_day_dir(self):
        s = self.store.create(title="Borrable")
        ref = s.ref
        s.close()
        out = self.store.delete(ref)
        self.assertEqual(out["ref"], ref)
        self.assertIsNotNone(out["meta_id"])
        self.assertFalse((self.root / TODAY / "001.jsonl").exists())
        # last file gone -> the day dir goes too
        self.assertFalse((self.root / TODAY).exists())
        self.assertEqual(self.store.recent(), [])
        self.assertIsNone(self.store.resolve(ref))
        with self.assertRaises(KeyError):
            self.store.open(ref)
        with self.assertRaises(KeyError):
            self.store.read(ref)

    def test_delete_keeps_day_dir_with_siblings(self):
        a = self.store.create()
        b = self.store.create()
        a.close()
        b.close()
        self.store.delete(a.ref)
        self.assertTrue((self.root / TODAY / "002.jsonl").exists())
        _, entries = self.store.list_day(TODAY)
        self.assertEqual([e["ref"] for e in entries], [b.ref])
        self.assertEqual([e["ref"] for e in self.store.recent()], [b.ref])

    def test_delete_closes_stale_open_session(self):
        s = self.store.create()
        ref = s.ref
        self.store.delete(ref)
        self.assertNotIn(s, self.store._open)
        self.assertFalse((self.root / TODAY / "001.jsonl").exists())

    def test_delete_unknown_raises(self):
        with self.assertRaises(KeyError):
            self.store.delete("42")


class SecretarySessionsTest(unittest.TestCase):
    """Session lifecycle through the echo backend (no agent sidecar needed)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = {
            "agent": {
                "plans_dir": "plans",
                "sessions": {
                    "resume_latest": True,
                    "title_reminder_user_msgs": 3,
                },
            }
        }
        self.store = SessionStore(self.root / "conversations")
        self.conversation = Conversation()
        self.runner, _ = make_runner(self.root)
        self.addCleanup(self.runner.close)
        self.sec, _ = make_echo_secretary(
            self.cfg,
            EventBus(),
            self.conversation,
            self.runner,
            self.root,
            self.store,
        )
        self.addCleanup(self.sec.close)

    def test_boot_creates_session(self):
        self.assertIsNotNone(self.sec._session)
        self.assertTrue(
            (self.root / "conversations" / TODAY / "001.jsonl").exists()
        )

    def test_respond_persists_messages(self):
        self.sec.respond("hola")
        records = list(self.sec._session.lines)
        msgs = [r for r in records if r["kind"] == "msg"]
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["text"], "hola")
        self.assertEqual(msgs[1]["text"], "hola")
        # The bus events of the turn are stored in the same file.
        events = [r for r in records if r["kind"] == "event"]
        types = [e["type"] for e in events]
        self.assertEqual(types[0], "user_message")
        self.assertEqual(types[-1], "agent_message")
        self.assertEqual(
            [t for t in types if t != "journal"],
            ["user_message", "agent_message"],
        )
        self.assertTrue(types.count("journal") >= 3)
        self.assertEqual({e["ref"] for e in events}, {self.sec._session.ref})
        self.assertLess(events[0]["id"], events[-1]["id"])

    def test_new_session_creates_second_file(self):
        first = self.sec._session.ref
        self.sec.respond("hola")
        out = self.sec.new_session()
        self.assertNotEqual(out["ref"], first)
        self.assertTrue(
            (self.root / "conversations" / TODAY / "002.jsonl").exists()
        )
        self.assertEqual(self.conversation.history(), [])

    def test_resume_restores_messages(self):
        self.sec.respond("primera")
        ref = self.sec._session.ref
        self.sec.new_session()
        self.sec.respond("segunda")
        out = self.sec.resume(ref)
        self.assertEqual(out["ref"], ref)
        texts = [m["text"] for m in self.conversation.history()]
        self.assertIn("primera", texts)
        self.assertNotIn("segunda", texts)

    def test_restart_auto_resumes_latest(self):
        self.sec.respond("antes del restart")
        ref = self.sec._session.ref
        self.sec.close()
        store2 = SessionStore(self.root / "conversations")
        conv2 = Conversation()
        runner2, _ = make_runner(self.root)
        self.addCleanup(runner2.close)
        sec2, _ = make_echo_secretary(
            self.cfg,
            EventBus(),
            conv2,
            runner2,
            self.root,
            store2,
        )
        self.addCleanup(sec2.close)
        self.assertEqual(sec2._session.ref, ref)
        texts = [m["text"] for m in conv2.history()]
        self.assertIn("antes del restart", texts)

    def test_tool_calls_persisted_in_stream(self):
        # echo backend never calls tools; simulate the record the
        # stream loop writes and confirm it lands on disk + loads back.
        self.conversation.add_tool(
            "list_plans", {}, {"plans": []}, call_id="call-abc"
        )
        records = list(self.sec._session.lines)
        tool = next(r for r in records if r["kind"] == "tool")
        self.assertEqual(tool["name"], "list_plans")
        self.assertEqual(tool["response"], {"plans": []})
        self.assertEqual(tool["call_id"], "call-abc")

    def test_notify_dispatch_silent_when_muted(self):
        # notify_secretary=False suppresses the secretary's composed
        # announce but never the system record or its bus event;
        # re-enabling restores the announce — viewers don't matter.
        d = self.runner.start("/tmp/plan.md", project="proj")
        d.exit_kind = "turn_result"
        d.state = "idle"
        base = self.conversation.count("agent")
        notes = self.conversation.count("system")
        q = self.sec.bus.subscribe()

        self.runner.set_notify(d.blue_id, False)
        self.sec.notify_dispatch(d)
        self.assertEqual(self.conversation.count("agent"), base)
        self.assertEqual(self.conversation.count("system"), notes + 1)
        types = []
        while True:
            try:
                types.append(q.get(timeout=0.5).type)
            except queue.Empty:
                break
        self.assertIn("notice", types)

        self.runner.set_notify(d.blue_id, True)
        self.sec.notify_dispatch(d)
        self.assertEqual(self.conversation.count("agent"), base + 1)

    def _finished_dispatch(self, finish=None, **kw):
        """A done turn_result dispatch carrying the parsed
        ``__FINISH_PLAN__`` marker (dispatcher finalize parses it —
        covered in test_dispatcher)."""
        d = self.runner.start("/tmp/plan.md", project="proj", **kw)
        d.done = True
        d.exit_kind = "turn_result"
        d.state = "idle"
        d.finish = finish
        return d

    def test_notify_publishes_and_session_tags_the_head(self):
        # The hub data flow: marker-declared branch -> canonical
        # store, pushed head -> session/<blue_id> tag, all folded
        # into the finish note.
        d = self._finished_dispatch(
            {"branch": "feat-one", "status": "done", "head": "h1"},
            model="swe-1",
        )
        pub_calls = []
        self.runner.repo_publish = lambda _p, **kw: (
            pub_calls.append(kw) or {
                "target": {"sha": "cafef00d"},
                "source": {"sha": "cafef00d"},
            }
        )
        tags = []
        self.sec._store_repo = lambda p: "ssh://git@gitserver/proj.git"
        self.sec._gitserver_fn = lambda name: (
            lambda repo, tag, target, msg="": (
                tags.append((repo, tag, target, msg)) or
                {"state": "tagged", "sha": target, "tag": tag}
            )
        )
        self.sec.notify_dispatch(d)
        self.assertEqual(
            pub_calls,
            [{"source_ref": "feat-one", "checkout": "main"}],
        )
        self.assertEqual(len(tags), 1)
        self.assertEqual(
            tags[0][:3],
            ("ssh://git@gitserver/proj.git",
             f"session/{d.blue_id}", "cafef00d"),
        )
        # The annotation records who produced the branch.
        msg = tags[0][3]
        self.assertIn(f"agent={d.agent}", msg)
        self.assertIn("model=swe-1", msg)
        self.assertIn(f"plan={d.plan_path}", msg)
        note = self.conversation.history()[-1]["text"]
        self.assertIn("published feat-one", note)
        self.assertIn(f"session/{d.blue_id}", note)

    def test_notify_without_marker_publishes_nothing(self):
        d = self._finished_dispatch(None)
        self.runner.repo_publish = lambda _p, **kw: self.fail(
            "no marker must not publish"
        )
        self.sec.notify_dispatch(d)
        note = self.conversation.history()[-1]["text"]
        self.assertIn("no finish marker", note)

    def test_notify_non_done_status_publishes_nothing(self):
        d = self._finished_dispatch(
            {"branch": "feat", "status": "failed"}
        )
        self.runner.repo_publish = lambda _p, **kw: self.fail(
            "failed status must not publish"
        )
        self.sec.notify_dispatch(d)
        self.assertIn("'failed'", self.conversation.history()[-1]["text"])

    def test_notify_publish_refusal_degrades_to_a_note(self):
        d = self._finished_dispatch(
            {"branch": "feat", "status": "done"}
        )

        def boom(_p, **kw):
            raise BlueApiError(400, "non_fast_forward")

        self.runner.repo_publish = boom
        self.sec.notify_dispatch(d)
        note = self.conversation.history()[-1]["text"]
        self.assertIn("publish refused", note)

    def test_notify_tag_failure_keeps_the_publish_report(self):
        d = self._finished_dispatch(
            {"branch": "feat", "status": "done"}
        )
        self.runner.repo_publish = lambda _p, **kw: {
            "target": {"sha": "cafef00d"}
        }
        self.sec._store_repo = lambda p: "ssh://git@gitserver/proj.git"

        def boom(repo, tag, target, msg=""):
            raise RuntimeError("tag refused: conflict")

        self.sec._gitserver_fn = lambda name: boom
        self.sec.notify_dispatch(d)
        note = self.conversation.history()[-1]["text"]
        self.assertIn("published feat", note)
        self.assertIn(f"session/{d.blue_id} failed", note)

    def test_notify_interrupted_turn_never_publishes(self):
        d = self.runner.start("/tmp/plan.md", project="proj")
        d.done = True
        d.exit_kind = "interrupted"
        d.state = "interrupted"
        self.runner.repo_publish = lambda _p, **kw: self.fail(
            "interrupted turns must not publish"
        )
        self.sec.notify_dispatch(d)
        note = self.conversation.history()[-1]["text"]
        self.assertIn("interrupted", note)

    def test_agent_message_turn_id_echo(self):
        # A client turn_id rides the agent_message echo; turns from
        # producers that don't send one emit no key at all.
        q = self.sec.bus.subscribe()
        self.sec.respond("hola", turn_id="turn-1")
        self.sec.respond("otra")
        msgs = []
        while True:
            try:
                ev = q.get(timeout=0.5)
            except queue.Empty:
                break
            if ev.type == "agent_message":
                msgs.append(ev)
        self.assertEqual(msgs[0].payload["turn_id"], "turn-1")
        self.assertNotIn("turn_id", msgs[1].payload)

    def test_resume_unknown_ref_raises(self):
        with self.assertRaises(KeyError):
            self.sec.resume("does-not-exist")

    def test_tool_resume_and_list(self):
        self.sec.respond("algo")
        out = self.sec._tool_list_conversations()
        self.assertEqual(out["day"], TODAY)
        self.assertEqual(len(out["conversations"]), 1)
        ref = self.sec._session.ref
        self.sec._tool_new_conversation()
        out = self.sec._tool_resume_conversation(ref)
        self.assertEqual(out["ref"], ref)
        bad = self.sec._tool_resume_conversation("999")
        self.assertIn("error", bad)

    def test_midturn_new_session_switches_now(self):
        """A switch inside a turn applies at once; the turn's reply
        still lands in the conversation that started it."""
        self.sec.respond("hola")
        old_ref = self.sec._session.ref
        old_ctx = self.sec._ctx
        old_ctx.active += 1  # a turn in flight there
        out = self.sec.new_session()
        self.assertNotIn("deferred", out)
        self.assertEqual(self.sec._session.ref, f"{TODAY}#002")
        self.sec._finalize("listo, nueva charla", ctx=old_ctx)
        old_ctx.active -= 1
        self.sec._release(old_ctx)
        self.assertEqual(self.sec.conversation.history(), [])
        old = [r for r in self.store.read(old_ref) if r["kind"] == "msg"]
        self.assertEqual(old[-1]["text"], "listo, nueva charla")
        self.assertNotIn(old_ref, self.sec._contexts)

    def test_midturn_resume_switches_now(self):
        self.sec.respond("primera")
        ref = self.sec._session.ref
        self.sec.new_session()
        busy = self.sec._ctx
        busy.active += 1
        out = self.sec.resume(ref)
        self.assertNotIn("deferred", out)
        self.assertEqual(self.sec._session.ref, ref)
        texts = [m["text"] for m in self.sec.conversation.history()]
        self.assertIn("primera", texts)
        # The busy conversation stays open in the background.
        self.assertIn(busy.ref, self.sec._contexts)
        busy.active -= 1
        self.sec._release(busy)
        self.assertNotIn(busy.ref, self.sec._contexts)

    def test_midturn_resume_unknown_ref_errors_now(self):
        self.sec._in_turn = True
        bad = self.sec._tool_resume_conversation("999")
        self.assertIn("error", bad)
        self.sec._in_turn = False

    def _events(self, q):
        out = []
        while True:
            try:
                out.append(q.get(timeout=0.2))
            except queue.Empty:
                return out

    def test_delete_active_switches_to_next_mru(self):
        first = self.sec._session.ref
        self.sec.new_session("segunda")
        doomed = self.sec._session.ref
        q = self.sec.bus.subscribe()
        out = self.sec.delete_conversation(doomed)
        self.assertEqual(out["ref"], doomed)
        self.assertEqual(out["current"]["ref"], first)
        self.assertEqual(self.sec.session_info().get("ref"), first)
        changed = [e for e in self._events(q) if e.type == "conversation_changed"]
        self.assertEqual([e.payload["ref"] for e in changed], [first])
        self.assertIsNone(self.store.resolve(doomed))
        self.assertNotIn(doomed, self.sec._contexts)

    def test_delete_only_conversation_opens_untitled(self):
        only = self.sec._session.ref
        out = self.sec.delete_conversation(only)
        new_ref = out["current"]["ref"]
        self.assertNotEqual(new_ref, only)
        self.assertEqual(self.sec.session_info().get("ref"), new_ref)
        self.assertEqual(self.sec._session.title_source, "auto")
        self.assertIsNone(self.store.resolve(only))

    def test_delete_active_refused_while_busy(self):
        ref = self.sec._session.ref
        self.sec.new_session()
        self.sec.resume(ref)
        self.sec._ctx.active += 1  # a turn in flight here
        try:
            with self.assertRaises(ActiveConversationError):
                self.sec.delete_conversation(ref)
        finally:
            self.sec._ctx.active -= 1
        self.assertEqual(self.sec.session_info().get("ref"), ref)
        self.sec._ctx.queue.append({"turn_id": "q1", "text": "x"})
        try:
            with self.assertRaises(ActiveConversationError):
                self.sec.delete_conversation(ref)
        finally:
            self.sec._ctx.queue.clear()
        self.assertEqual(self.sec.session_info().get("ref"), ref)
        self.assertIsNotNone(self.store.resolve(ref))

    def test_rename_emits_conversation_titled(self):
        ref = self.sec._session.ref
        q = self.sec.bus.subscribe()
        self.sec._tool_rename_conversation(ref, "Por voz")
        self.store.rename(ref, "Por HTTP")  # the REST endpoint's path
        titled = [e.payload for e in self._events(q) if e.type == "conversation_titled"]
        self.assertEqual(
            [(t["ref"], t["title"]) for t in titled],
            [(ref, "Por voz"), (ref, "Por HTTP")],
        )
        self.assertEqual(
            titled[0]["conversation_version"],
            self.sec.conversation_version,
        )

    def test_rename_closed_conversation_emits_titled(self):
        old = self.sec._session.ref
        self.sec.new_session()
        q = self.sec.bus.subscribe()
        self.store.rename(old, "Vieja")
        titled = [e.payload for e in self._events(q) if e.type == "conversation_titled"]
        self.assertEqual([(t["ref"], t["title"]) for t in titled], [(old, "Vieja")])

    def test_archive_emits_conversation_archived(self):
        ref = self.sec._session.ref
        q = self.sec.bus.subscribe()
        self.sec._tool_archive_conversation(ref)
        self.store.archive(ref, False)  # the REST endpoint's path
        events = [
            e.payload
            for e in self._events(q)
            if e.type == "conversation_archived"
        ]
        self.assertEqual(
            [(e["ref"], e["archived"]) for e in events],
            [(ref, True), (ref, False)],
        )
        self.assertEqual(
            events[0]["conversation_version"],
            self.sec.conversation_version,
        )

    def test_archived_conversation_hidden_from_listing(self):
        self.sec.respond("algo")
        ref = self.sec._session.ref
        self.sec.new_session()
        both = [c["ref"] for c in self.sec._tool_list_conversations()["conversations"]]
        self.assertIn(ref, both)
        self.sec._tool_archive_conversation(ref)
        out = self.sec._tool_list_conversations()
        self.assertNotIn(
            ref, [c["ref"] for c in out["conversations"]]
        )
        only = self.sec._tool_list_conversations(archived="only")
        self.assertEqual(
            [c["ref"] for c in only["conversations"]], [ref]
        )
        all_ = self.sec._tool_list_conversations(archived="all")
        self.assertIn(ref, [c["ref"] for c in all_["conversations"]])

    def test_archived_conversation_still_resumes(self):
        self.sec.respond("primera")
        ref = self.sec._session.ref
        self.sec.new_session()
        self.store.archive(ref, True)
        out = self.sec.resume(ref)
        self.assertEqual(out["ref"], ref)
        texts = [m["text"] for m in self.conversation.history()]
        self.assertIn("primera", texts)

    def test_archive_unknown_ref_errors(self):
        bad = self.sec._tool_archive_conversation("999")
        self.assertIn("error", bad)

    def test_organize_emits_conversation_organized(self):
        ref = self.sec._session.ref
        q = self.sec.bus.subscribe()
        self.sec._tool_organize_conversation(
            ref, projects="proj", tags="x"
        )
        self.store.organize(ref, tags=["y"])  # the REST endpoint's path
        events = [
            e.payload
            for e in self._events(q)
            if e.type == "conversation_organized"
        ]
        self.assertEqual(
            [(e["ref"], e["projects"], e["tags"]) for e in events],
            [(ref, ["proj"], ["x"]), (ref, ["proj"], ["y"])],
        )
        self.assertEqual(
            events[0]["conversation_version"],
            self.sec.conversation_version,
        )

    def test_organize_tool_defaults_to_current(self):
        ref = self.sec._session.ref
        out = self.sec._tool_organize_conversation(
            None, projects="proj", tags="alpha,beta"
        )
        self.assertEqual(out["ref"], ref)
        self.assertEqual(out["projects"], ["proj"])
        self.assertEqual(out["tags"], ["alpha", "beta"])
        # The listing's entries carry the filing for the drawers.
        entry = next(
            c
            for c in self.sec._tool_list_conversations()["conversations"]
            if c["ref"] == ref
        )
        self.assertEqual(entry["projects"], ["proj"])
        # Clearing one field keeps the other.
        out = self.sec._tool_organize_conversation(ref, tags="")
        self.assertEqual(out["projects"], ["proj"])
        self.assertEqual(out["tags"], [])

    def test_organize_rejects_unknown_projects(self):
        ref = self.sec._session.ref
        with self.assertRaises(ConversationChoiceError) as cm:
            self.sec.organize_conversation(ref, projects=["nope"])
        self.assertEqual(cm.exception.detail["code"], "unknown_project")
        out = self.sec._tool_organize_conversation(ref, projects="nope")
        self.assertEqual(out["code"], "unknown_project")
        self.assertEqual(out["projects"], ["nope"])
        # Tags stay unchecked — no registry to validate against.
        ok = self.sec._tool_organize_conversation(ref, tags="anything")
        self.assertNotIn("error", ok)

    def test_organize_unknown_ref_errors(self):
        out = self.sec._tool_organize_conversation(
            "does-not-exist", tags="x"
        )
        self.assertIn("error", out)
        with self.assertRaises(KeyError):
            self.sec.organize_conversation("does-not-exist", tags=["x"])

    def test_list_conversations_project_and_tag_filters(self):
        first = self.sec._session.ref
        self.sec.new_session()
        second = self.sec._session.ref
        self.sec.organize_conversation(first, projects=["proj"])
        self.sec.organize_conversation(second, tags=["x"])
        out = self.sec._tool_list_conversations(project="proj")
        self.assertEqual(
            [c["ref"] for c in out["conversations"]], [first]
        )
        out = self.sec._tool_list_conversations(tag="x")
        self.assertEqual(
            [c["ref"] for c in out["conversations"]], [second]
        )

    def test_new_conversation_with_projects(self):
        out = self.sec.new_session(projects=["proj"])
        self.assertEqual(out["projects"], ["proj"])
        self.assertEqual(self.sec._session.projects, ["proj"])
        info = self.sec.conversation_identity(out["ref"])
        self.assertEqual(info["projects"], ["proj"])
        with self.assertRaises(ConversationChoiceError):
            self.sec.new_session(projects=["nope"])

    def test_identity_surfaces_filing(self):
        ref = self.sec._session.ref
        self.sec.organize_conversation(ref, projects=["proj"], tags=["t"])
        info = self.sec.conversation_identity(ref)
        self.assertEqual(info["projects"], ["proj"])
        self.assertEqual(info["tags"], ["t"])

    def test_delete_conversation_archives_pending_plans(self):
        """Undispatched drafts move into Archive General — the
        conversation's plans dir disappears once emptied."""
        self.sec.respond("algo")
        old_ref = self.sec._session.ref
        meta_id = self.sec._session.meta_id
        plans_dir = self.sec._plans_subdir()
        plans_dir.mkdir(parents=True, exist_ok=True)
        (plans_dir / "draft.md").write_text("# draft\n")
        self.assertTrue(plans_dir.name.endswith(f"-{meta_id}"))
        self.sec.new_session()
        out = self.sec.delete_conversation(old_ref)
        self.assertEqual(out["ref"], old_ref)
        self.assertEqual(out["plans_archived"], 1)
        self.assertEqual(out["plans_removed"], 0)
        slug = plans_dir.name.rsplit("-", 1)[0]
        archived = (
            self.root / "plans" / "archive-general" / slug / "draft.md"
        )
        self.assertTrue(archived.exists())
        self.assertFalse(plans_dir.exists())
        with self.assertRaises(KeyError):
            self.sec.resume(old_ref)
        with self.assertRaises(KeyError):
            self.sec.delete_conversation(old_ref)

    def test_new_conversation_creates_plans_dir_eagerly(self):
        """The plans dir exists before any draft — a hand-dropped .md
        shows up in list_plans and the drawer, no front-matter needed."""
        self.sec.new_session()
        d = self.sec._plans_subdir()
        self.assertTrue(d.is_dir())
        self.assertTrue(d.name.endswith(f"-{self.sec._session.meta_id}"))
        self.assertEqual(list(d.iterdir()), [])
        (d / "old-plan.md").write_text("just text\n")
        names = [p["name"] for p in self.sec._tool_list_plans()["plans"]]
        self.assertEqual(names, [f"{d.name}/old-plan.md"])
        groups = self.sec.list_plan_groups()["groups"]
        cur = [g for g in groups if g["current"]]
        self.assertEqual(len(cur), 1)
        self.assertEqual(
            [p["name"] for p in cur[0]["plans"]], [f"{d.name}/old-plan.md"]
        )

    def test_empty_plan_dirs_hidden_from_drawer(self):
        """Eagerly created but empty dirs of other conversations stay
        out of the drawer listing."""
        first = self.sec._plans_subdir()
        self.sec.new_session()
        self.assertTrue(first.is_dir())
        keys = [g["key"] for g in self.sec.list_plan_groups()["groups"]]
        self.assertNotIn(first.name, keys)
        self.assertIn(self.sec._plans_subdir().name, keys)

    def test_rename_moves_eager_plans_dir(self):
        self.sec.new_session()
        ref = self.sec._session.ref
        meta_id = self.sec._session.meta_id
        self.store.rename(ref, "Mi Plan Nuevo")
        dirs = [
            p.name
            for p in (self.root / "plans").iterdir()
            if p.name.endswith(f"-{meta_id}")
        ]
        self.assertEqual(dirs, [f"mi-plan-nuevo-{meta_id}"])

    def test_delete_mixed_plans_archives_pending_under_slug(self):
        """Dispatched plan dies with the conversation; the pending one
        lands in archive-general/<slug>/ (no id suffix)."""
        self.sec.new_session()
        old_ref = self.sec._session.ref
        self.store.rename(old_ref, "Proyecto X")
        plans_dir = self.sec._plans_subdir()
        self.assertEqual(plans_dir.name.rsplit("-", 1)[0], "proyecto-x")
        (plans_dir / "pending.md").write_text("# pending\n")
        done = plans_dir / "done.md"
        done.write_text("# done\n")
        d = self.runner.start(str(done), project="proj")
        d.done = True
        d.state = "idle"
        self.runner.client.sessions[d.blue_id]["state"] = "idle"
        self.sec.new_session()
        out = self.sec.delete_conversation(old_ref)
        self.assertEqual(out["plans_archived"], 1)
        self.assertEqual(out["plans_removed"], 1)
        self.assertEqual(out["sessions_purged"], [d.blue_id])
        archive = self.root / "plans" / "archive-general"
        self.assertTrue((archive / "proyecto-x" / "pending.md").exists())
        self.assertFalse(done.exists())
        self.assertFalse(plans_dir.exists())
        archive_group = next(
            g
            for g in self.sec.list_plan_groups()["groups"]
            if g["key"] == "archive-general"
        )
        self.assertEqual(
            [p["name"] for p in archive_group["plans"]],
            ["archive-general/proyecto-x/pending.md"],
        )

    def test_delete_conversation_dry_run_then_confirm(self):
        """confirm=False classifies without touching anything; the
        confirm executes the same plan."""
        old_ref = self.sec._session.ref
        plans_dir = self.sec._plans_subdir()
        plans_dir.mkdir(parents=True, exist_ok=True)
        (plans_dir / "draft.md").write_text("# draft\n")
        self.sec.new_session()
        out = self.sec.delete_conversation(old_ref, confirm=False)
        self.assertTrue(out["confirm_required"])
        self.assertEqual(out["ref"], old_ref)
        self.assertEqual(out["plans_archived"], ["draft.md"])
        self.assertEqual(out["plans_deleted"], [])
        self.assertEqual(out["sessions_purged"], [])
        # Nothing touched yet.
        self.assertTrue((plans_dir / "draft.md").exists())
        self.assertIsNotNone(self.store.resolve(old_ref))
        out = self.sec.delete_conversation(old_ref, confirm=True)
        self.assertEqual(out["plans_archived"], 1)
        self.assertIsNone(self.store.resolve(old_ref))

    def test_delete_conversation_purges_realized_plan(self):
        """A dispatched plan is deleted and its session purged."""
        old_ref = self.sec._session.ref
        plans_dir = self.sec._plans_subdir()
        plans_dir.mkdir(parents=True, exist_ok=True)
        plan = plans_dir / "realized.md"
        plan.write_text("# realized\n")
        d = self.runner.start(str(plan), project="proj")
        d.done = True
        d.state = "idle"
        self.runner.client.sessions[d.blue_id]["state"] = "idle"
        self.sec.new_session()
        out = self.sec.delete_conversation(old_ref)
        self.assertEqual(out["plans_removed"], 1)
        self.assertEqual(out["plans_archived"], 0)
        self.assertEqual(out["sessions_purged"], [d.blue_id])
        self.assertFalse(plan.exists())
        self.assertNotIn(d.blue_id, self.runner.client.sessions)
        self.assertIsNone(self.runner.registry.get(d.id))
        with self.assertRaises(KeyError):
            self.sec.resume(old_ref)

    def test_delete_conversation_refuses_running_session(self):
        """A linked session still working keeps everything intact."""
        old_ref = self.sec._session.ref
        plans_dir = self.sec._plans_subdir()
        plans_dir.mkdir(parents=True, exist_ok=True)
        plan = plans_dir / "running.md"
        plan.write_text("# running\n")
        d = self.runner.start(str(plan), project="proj")
        self.sec.new_session()
        with self.assertRaises(ActiveConversationError):
            self.sec.delete_conversation(old_ref)
        self.assertTrue(plan.exists())
        self.assertIsNotNone(self.store.resolve(old_ref))
        d.done = True
        d.state = "idle"

    def test_delete_conversation_purge_failure_keeps_state(self):
        """A sidecar busy refusal mid-purge aborts before local
        teardown — conversation, plans and the session all survive."""
        old_ref = self.sec._session.ref
        plans_dir = self.sec._plans_subdir()
        plans_dir.mkdir(parents=True, exist_ok=True)
        plan = plans_dir / "stuck.md"
        plan.write_text("# stuck\n")
        d = self.runner.start(str(plan), project="proj")
        # Dispatch closed out, but the sidecar still reports it busy —
        # the purge itself must refuse.
        d.done = True
        d.state = "idle"
        self.runner.client.sessions[d.blue_id]["state"] = "running"
        self.sec.new_session()
        with self.assertRaises(ActiveConversationError):
            self.sec.delete_conversation(old_ref)
        self.assertTrue(plan.exists())
        self.assertIsNotNone(self.store.resolve(old_ref))
        # Retry once the session frees up.
        self.runner.client.sessions[d.blue_id]["state"] = "idle"
        out = self.sec.delete_conversation(old_ref)
        self.assertEqual(out["sessions_purged"], [d.blue_id])

    def test_delete_conversation_skips_unreachable_session(self):
        """A purge_unavailable 409 (devin acp cannot start / remote
        delete failed) skips the session instead of aborting —
        journal + index survive for a later agent_delete retry, and
        the rest of the delete proceeds."""
        old_ref = self.sec._session.ref
        plans_dir = self.sec._plans_subdir()
        plans_dir.mkdir(parents=True, exist_ok=True)
        plan = plans_dir / "remote.md"
        plan.write_text("# remote\n")
        d = self.runner.start(str(plan), project="proj")
        d.done = True
        d.state = "idle"
        self.runner.client.sessions[d.blue_id]["state"] = "idle"
        self.runner.client.purge_errors[d.blue_id] = BlueApiError(
            409,
            {
                "code": "purge_unavailable",
                "message": "devin acp is not running",
            },
        )
        self.sec.new_session()
        out = self.sec.delete_conversation(old_ref)
        self.assertEqual(out["sessions_purged"], [])
        self.assertEqual(
            out["sessions_skipped"],
            {d.blue_id: "devin acp is not running"},
        )
        self.assertFalse(plan.exists())  # realized plan deleted anyway
        # Session + dispatch survive — retryable via agent_delete.
        self.assertIn(d.blue_id, self.runner.client.sessions)
        self.assertIsNotNone(self.runner.registry.get(d.blue_id))
        self.assertIsNone(self.store.resolve(old_ref))
        # And once the process is back the strict purge still works.
        del self.runner.client.purge_errors[d.blue_id]
        out = self.sec._tool_agent_delete(d.id)
        self.assertTrue(out["ok"])

    def test_delete_conversation_drops_queued_plan(self):
        """Pending queue entries bound to the deleted plans go away;
        dispatched/terminal queue records stay."""
        old_ref = self.sec._session.ref
        plans_dir = self.sec._plans_subdir()
        plans_dir.mkdir(parents=True, exist_ok=True)
        head = plans_dir / "head.md"
        head.write_text("# head\n")
        tail = plans_dir / "tail.md"
        tail.write_text("# tail\n")
        self.sec.plan_queue.enqueue(str(head), "proj")
        out = self.sec.plan_queue.enqueue(str(tail), "proj")
        self.assertFalse(out.get("dispatched"))  # lane busy at head
        self.sec.new_session()
        # The dispatched head still runs — deletion refuses outright.
        with self.assertRaises(ActiveConversationError):
            self.sec.delete_conversation(old_ref)
        # Free the head dispatch; the queued entry stays pending.
        d = self.runner.registry.all()[0]
        d.done = True
        d.state = "idle"
        self.runner.client.sessions[d.blue_id]["state"] = "idle"
        out = self.sec.delete_conversation(old_ref)
        self.assertEqual(out["queue_entries_dropped"], 1)
        # Realized head deleted; undispatched tail archived.
        self.assertEqual(out["plans_removed"], 1)
        self.assertFalse(head.exists())
        self.assertEqual(out["plans_archived"], 1)
        self.assertFalse(tail.exists())
        self.assertTrue(
            (
                self.root
                / "plans"
                / "archive-general"
                / plans_dir.name.rsplit("-", 1)[0]
                / "tail.md"
            ).exists()
        )

    def test_delete_conversation_missing_plans_dir_is_fine(self):
        old_ref = self.sec._session.ref
        self.sec.new_session()
        out = self.sec.delete_conversation(old_ref)
        self.assertEqual(out["plans_removed"], 0)
        self.assertEqual(out["plans_archived"], 0)

    def test_tool_delete_conversation_flow(self):
        """The tool's two-step contract: dry-run summary first."""
        old_ref = self.sec._session.ref
        self.sec.new_session()
        out = self.sec._tool_delete_conversation(old_ref)
        self.assertTrue(out["confirm_required"])
        out = self.sec._tool_delete_conversation(old_ref, confirm="true")
        self.assertEqual(out["ref"], old_ref)
        bad = self.sec._tool_delete_conversation("999")
        self.assertIn("error", bad)

    def test_tool_agent_delete_purges_session(self):
        plan = self.root / "plans" / "misc.md"
        plan.parent.mkdir(parents=True, exist_ok=True)
        plan.write_text("# misc\n")
        d = self.runner.start(str(plan), project="proj")
        d.done = True
        d.state = "idle"
        self.runner.client.sessions[d.blue_id]["state"] = "idle"
        out = self.sec._tool_agent_delete(d.id)
        self.assertTrue(out["ok"])
        self.assertTrue(out["plan_deleted"])  # cascade removed it
        self.assertFalse(plan.exists())
        self.assertNotIn(d.blue_id, self.runner.client.sessions)
        self.assertIsNone(self.runner.registry.get(d.id))

    def _dispatch_done(self, plan: Path, state: str = "idle"):
        """Dispatch a plan file and land the session in a terminal
        state — the state ``agent_delete`` requires (mid-turn purges
        refuse)."""
        d = self.runner.start(str(plan), project="proj")
        d.done = True
        d.state = state
        d.exit_kind = "turn_result" if state == "idle" else state
        self.runner.client.sessions[d.blue_id]["state"] = state
        return d

    def _plan_draft(self, name: str = "draft.md") -> Path:
        plans_dir = self.sec._plans_subdir()
        plans_dir.mkdir(parents=True, exist_ok=True)
        plan = plans_dir / name
        plan.write_text(f"# {name}\n")
        return plan

    def test_agent_delete_removes_plan_draft(self):
        """Agent→plan cascade: purging a finished session deletes its
        plan draft — the work lives on the session's branch."""
        plan = self._plan_draft("done.md")
        d = self._dispatch_done(plan)
        out = self.sec._tool_agent_delete(d.id)
        self.assertTrue(out["ok"])
        self.assertTrue(out["plan_deleted"])
        self.assertFalse(plan.exists())
        self.assertNotIn(d.blue_id, self.runner.client.sessions)
        self.assertIsNone(self.runner.registry.get(d.id))

    def test_agent_delete_removes_draft_of_failed_session(self):
        """A session whose turn ended in error cascades the same way."""
        plan = self._plan_draft("failed.md")
        d = self._dispatch_done(plan, state="error")
        out = self.sec._tool_agent_delete(d.id)
        self.assertTrue(out["ok"])
        self.assertTrue(out["plan_deleted"])
        self.assertFalse(plan.exists())

    def test_agent_delete_mid_turn_stays_blocked(self):
        """A running session refuses the purge — plan and session
        both survive."""
        plan = self._plan_draft("live.md")
        d = self.runner.start(str(plan), project="proj")
        out = self.sec._tool_agent_delete(d.id)
        self.assertIn("error", out)
        self.assertTrue(plan.exists())
        self.assertIn(d.blue_id, self.runner.client.sessions)
        d.done = True
        d.state = "idle"

    def test_agent_delete_keeps_shared_plan_draft(self):
        """A draft still bound to a second session survives the first
        purge; deleting the last session removes it."""
        plan = self._plan_draft("shared.md")
        d1 = self._dispatch_done(plan)
        d2 = self._dispatch_done(plan)
        out = self.sec._tool_agent_delete(d1.id)
        self.assertTrue(out["ok"])
        self.assertFalse(out["plan_deleted"])
        self.assertTrue(plan.exists())
        out = self.sec._tool_agent_delete(d2.id)
        self.assertTrue(out["plan_deleted"])
        self.assertFalse(plan.exists())

    def test_agent_delete_plan_outside_plans_dir_untouched(self):
        """A session dispatched on a foreign path — the file is not a
        plans-dir draft — survives its purge."""
        plan = self.root / "elsewhere.md"
        plan.write_text("# elsewhere\n")
        d = self._dispatch_done(plan)
        out = self.sec._tool_agent_delete(d.id)
        self.assertTrue(out["ok"])
        self.assertFalse(out["plan_deleted"])
        self.assertTrue(plan.exists())

    def test_agent_delete_missing_plan_draft_is_noop(self):
        """Draft already gone (or never inside plans_dir) — the purge
        succeeds and reports nothing deleted."""
        plan = self._plan_draft("gone.md")
        d = self._dispatch_done(plan)
        plan.unlink()
        out = self.sec._tool_agent_delete(d.id)
        self.assertTrue(out["ok"])
        self.assertFalse(out["plan_deleted"])

    def test_agent_delete_adopted_session_removes_plan_draft(self):
        """Post-restart regression: dropping the registry record
        forces adoption through ``status()`` — which does not carry
        ``plan_path`` — so adoption reads it back from the journal
        header and the draft still goes with the session."""
        plan = self._plan_draft("adopted.md")
        d = self._dispatch_done(plan)
        # A restart wipes the registry; the journal row keeps
        # plan_path (the sidecar survives the director).
        self.runner.registry.drop(d.blue_id)
        out = self.sec._tool_agent_delete(d.blue_id)
        self.assertTrue(out["ok"])
        self.assertTrue(out["plan_deleted"])
        self.assertFalse(plan.exists())
        self.assertNotIn(d.blue_id, self.runner.client.sessions)
        self.assertIsNone(self.runner.registry.get(d.blue_id))

    def test_agent_delete_adopted_planless_session_is_noop(self):
        """Adopted session, no plan anywhere — the purge succeeds
        and cascades nothing."""
        blue_id = self.runner.client._new(
            str((self.root / "projects" / "proj").resolve()),
            "devin",
            "old",
        )
        self.runner.client.sessions[blue_id]["state"] = "idle"
        out = self.sec._tool_agent_delete(blue_id)
        self.assertTrue(out["ok"])
        self.assertFalse(out["plan_deleted"])
        self.assertNotIn(blue_id, self.runner.client.sessions)

    def test_plan_delete_purges_linked_session(self):
        """Plan→agent cascade: DELETE /plans/{name} purges the
        session implementing the draft and removes the file."""
        plan = self._plan_draft("linked.md")
        d = self._dispatch_done(plan)
        api.state.secretary = self.sec
        res = TestClient(api).delete(f"/plans/{plan.parent.name}/linked.md")
        self.assertEqual(res.status_code, 200)
        out = res.json()
        self.assertTrue(out["ok"])
        self.assertEqual(out["sessions_purged"], [d.blue_id])
        self.assertFalse(plan.exists())
        self.assertNotIn(d.blue_id, self.runner.client.sessions)
        self.assertIsNone(self.runner.registry.get(d.id))

    def test_plan_delete_refuses_live_session(self):
        """A linked session still working refuses with plan_busy —
        draft and session both survive."""
        plan = self._plan_draft("busy.md")
        self.runner.start(str(plan), project="proj")
        api.state.secretary = self.sec
        res = TestClient(api).delete(f"/plans/{plan.parent.name}/busy.md")
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["detail"]["error"], "plan_busy")
        self.assertTrue(plan.exists())
        self.assertEqual(len(self.runner.client.sessions), 1)
        # Free the session — the same delete then goes through.
        d = self.runner.registry.all()[0]
        d.done = True
        d.state = "idle"
        self.runner.client.sessions[d.blue_id]["state"] = "idle"
        res = TestClient(api).delete(f"/plans/{plan.parent.name}/busy.md")
        self.assertEqual(res.status_code, 200)
        self.assertFalse(plan.exists())
        self.assertNotIn(d.blue_id, self.runner.client.sessions)

    def test_plan_delete_without_session_still_works(self):
        """A never-dispatched draft deletes plainly."""
        plan = self._plan_draft("plain.md")
        api.state.secretary = self.sec
        res = TestClient(api).delete(f"/plans/{plan.parent.name}/plain.md")
        self.assertEqual(res.status_code, 200)
        out = res.json()
        self.assertTrue(out["ok"])
        self.assertEqual(out["sessions_purged"], [])
        self.assertFalse(plan.exists())

    def test_plan_delete_drops_pending_queue_entry(self):
        """The cascade also drops pending queue entries bound to the
        deleted draft."""
        head = self._plan_draft("head.md")
        tail = self._plan_draft("tail.md")
        self.sec.plan_queue.enqueue(str(head), "proj")
        out = self.sec.plan_queue.enqueue(str(tail), "proj")
        self.assertFalse(out.get("dispatched"))  # lane busy at head
        api.state.secretary = self.sec
        res = TestClient(api).delete(f"/plans/{tail.parent.name}/tail.md")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["queue_entries_dropped"], 1)
        self.assertFalse(tail.exists())
        # The running head's session is untouched — and it keeps its
        # own draft protected while live.
        self.assertTrue(head.exists())
        self.assertEqual(len(self.runner.client.sessions), 1)
        d = self.runner.registry.all()[0]
        d.done = True
        d.state = "idle"

    def test_tool_rename_conversation(self):
        ref = self.sec._session.ref
        out = self.sec._tool_rename_conversation(ref, "Nueva charla")
        self.assertEqual(out["ref"], ref)
        self.assertEqual(self.sec._session.title, "Nueva charla")
        self.assertEqual(self.sec._session.title_source, "explicit")
        bad = self.sec._tool_rename_conversation("999", "x")
        self.assertIn("error", bad)

    def test_title_reminder_appended_once(self):
        """Once the threshold is reached, exactly one turn's backend
        prompt carries the [System note: …] title reminder — the
        stored user message keeps the user's text."""
        chat = _FakeChat()
        self.sec._ctx.agent_chat = chat
        for _ in range(4):
            self.sec.respond("hola")
        self.assertEqual(
            chat.sent,
            ["hola", "hola", f"hola\n\n{TITLE_REMINDER_NOTE}", "hola"],
        )
        user_msgs = [
            r["text"]
            for r in self.sec._session.lines
            if r.get("kind") == "msg" and r.get("role") == "user"
        ]
        self.assertEqual(user_msgs, ["hola"] * 4)

    def test_title_reminder_skips_non_auto_sources(self):
        session = self.sec._session
        session.title_source = "explicit"
        chat = _FakeChat()
        self.sec._ctx.agent_chat = chat
        for _ in range(4):
            self.sec.respond("hola")
        self.assertEqual(chat.sent, ["hola"] * 4)
        self.assertNotIn(session.ref, self.sec._title_reminded)

    def test_title_reminder_disabled_at_zero(self):
        self.sec._title_reminder_min = 0
        chat = _FakeChat()
        self.sec._ctx.agent_chat = chat
        for _ in range(4):
            self.sec.respond("hola")
        self.assertEqual(chat.sent, ["hola"] * 4)
        self.assertNotIn(self.sec._session.ref, self.sec._title_reminded)

    def _make_secretary(self, sessions_cfg, store_name):
        """An echo secretary on its own store/conversation, built with
        the given ``agent.sessions`` config — the setUp fixture pins
        ``title_reminder_user_msgs: 3``; these test other values."""
        cfg = {"agent": {"plans_dir": "plans", "sessions": sessions_cfg}}
        store = SessionStore(self.root / store_name)
        self.addCleanup(store.close)
        sec, _ = make_echo_secretary(
            cfg,
            EventBus(),
            Conversation(),
            self.runner,
            self.root,
            store,
        )
        self.addCleanup(sec.close)
        return sec

    def test_title_reminder_default_fires_first_turn(self):
        """Built without ``title_reminder_user_msgs``, the default is
        1 — the note rides the FIRST user turn's prompt, never again."""
        sec = self._make_secretary({}, "conversations-default")
        chat = _FakeChat()
        sec._ctx.agent_chat = chat
        sec.respond("hola")
        sec.respond("hola")
        self.assertEqual(
            chat.sent, [f"hola\n\n{TITLE_REMINDER_NOTE}", "hola"]
        )

    def test_title_reminder_configured_one_fires_first_turn(self):
        """``title_reminder_user_msgs: 1`` via config behaves the same
        as the shipped default."""
        sec = self._make_secretary(
            {"title_reminder_user_msgs": 1}, "conversations-one"
        )
        chat = _FakeChat()
        sec._ctx.agent_chat = chat
        sec.respond("hola")
        sec.respond("hola")
        self.assertEqual(
            chat.sent, [f"hola\n\n{TITLE_REMINDER_NOTE}", "hola"]
        )

    def test_agent_history_and_events_tools(self):
        d = self.runner.start("/tmp/plan.md", project="proj")
        c = self.runner.client
        c.add_event(d.blue_id, "user_message", {"text": "fix it"})
        c.add_event(d.blue_id, "message", {"text": "on it"})
        c.add_event(d.blue_id, "turn_result", {})

        out = self.sec._tool_agent_history(d.blue_id, view="turns", n="2")
        self.assertEqual(out["view"], "turns")
        self.assertEqual(out["total"], 1)
        self.assertEqual(out["items"][0]["prompt"], "fix it")

        # string params parse leniently; bad view errors cleanly
        out = self.sec._tool_agent_history(d.blue_id, view="bogus")
        self.assertIn("error", out)
        out = self.sec._tool_agent_history(
            d.blue_id, view="messages", kinds="all", n="abc"
        )
        self.assertEqual(out["total"], 3)  # n falls back to default 5

        out = self.sec._tool_agent_events(d.blue_id)
        self.assertIn("events", out)
        self.assertEqual(out["count"], 3)

    def test_dispatch_plan_sidecar_error_passthrough(self):
        """Structured sidecar errors reach the tool result under their
        own code with step/message/tails intact — the secretary can
        report what actually failed."""
        from bluedirector.sidecar_client import BlueApiError

        plan = self.root / "p.md"
        plan.write_text("# p")
        self.runner.client.fail_create = BlueApiError(
            500,
            {
                "code": "lifecycle_failed",
                "step": "setup_plan",
                "rc": 1,
                "message": "setup_plan failed rc=1: push failed",
                "stderr_tail": "push failed",
            },
        )
        out = self.sec._tool_dispatch_plan("p.md", project="proj")
        self.assertEqual(out["error"], "lifecycle_failed")
        self.assertEqual(out["status"], 500)
        self.assertEqual(out["step"], "setup_plan")
        self.assertEqual(out["rc"], 1)
        self.assertIn("push failed", out["message"])

    def test_dispatch_plan_dirty_alias_and_string_detail(self):
        """dirty_checkout keeps its project_dirty tool name; non-JSON
        bodies still land as a plain error string."""
        from bluedirector.sidecar_client import BlueApiError

        plan = self.root / "p.md"
        plan.write_text("# p")
        client = self.runner.client
        client.fail_create = BlueApiError(
            409,
            {
                "code": "dirty_checkout",
                "project": "proj",
                "options": ["wipe", "preserve"],
            },
        )
        out = self.sec._tool_dispatch_plan("p.md", project="proj")
        self.assertEqual(out["error"], "project_dirty")
        self.assertEqual(out["status"], 409)
        self.assertEqual(out["options"], ["wipe", "preserve"])

        client.fail_create = BlueApiError(500, "Internal Server Error")
        out = self.sec._tool_dispatch_plan("p.md", project="proj")
        self.assertIn("500", out["error"])

    def test_dispatch_endpoint_maps_sidecar_errors(self):
        """POST /dispatch: lifecycle/internal sidecar failures -> 502,
        project_busy stays 409."""
        import asyncio

        from httpx import ASGITransport, AsyncClient

        from bluedirector import server
        from bluedirector.sidecar_client import BlueApiError

        prev = getattr(server.api.state, "secretary", None)
        server.api.state.secretary = self.sec
        self.addCleanup(setattr, server.api.state, "secretary", prev)
        plan = self.root / "p.md"
        plan.write_text("# p")

        async def post():
            transport = ASGITransport(app=server.api)
            async with AsyncClient(
                transport=transport, base_url="http://test"
            ) as c:
                return await c.post(
                    "/dispatch",
                    json={"plan_path": "p.md", "project": "proj"},
                )

        client = self.runner.client
        client.fail_create = BlueApiError(
            500, {"code": "lifecycle_failed", "message": "push failed"}
        )
        r = asyncio.run(post())
        self.assertEqual(r.status_code, 502)
        body = r.json()["detail"]
        self.assertEqual(body["error"], "lifecycle_failed")
        self.assertEqual(body["message"], "push failed")

        client.fail_create = None
        self.runner.start(str(plan), project="proj")  # occupies proj
        r = asyncio.run(post())
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["detail"]["error"], "project_busy")

    def test_repo_tools_passthrough(self):
        """The four repo-admin tools forward args to the sidecar
        client and return its payload verbatim."""
        client = self.runner.client
        self.runner._capabilities = {id(client): {"repo_admin"}}
        client.repo_results["repo_status"] = {
            "project": "alpha",
            "comparison": {"source_ref": "main", "target_ref": "main"},
        }
        out = self.sec._tool_repo_status("alpha", checkout="all")
        self.assertEqual(out["comparison"]["source_ref"], "main")
        self.assertEqual(
            client.repo_calls[-1],
            ("repo_status", {"project": "alpha", "checkout": "all"}),
        )

        out = self.sec._tool_repo_sync(
            "alpha",
            "source_to_agent",
            source_ref="main",
            target_ref="side",
            checkout="alpha-2",
            switch_to_target="true",
            dirty="preserve",
            publish_origin="false",
        )
        name, kw = client.repo_calls[-1]
        self.assertEqual(name, "repo_sync")
        self.assertEqual(kw["direction"], "source_to_agent")
        self.assertEqual(kw["source_ref"], "main")
        self.assertEqual(kw["target_ref"], "side")
        self.assertEqual(kw["checkout"], "alpha-2")
        self.assertEqual(kw["switch_to_target"], True)
        self.assertEqual(kw["dirty"], "preserve")
        self.assertEqual(kw["publish_origin"], False)

        self.sec._tool_repo_branch("alpha", "create", branch="feat",
                                   start_ref="HEAD")
        self.assertEqual(
            client.repo_calls[-1][0], "repo_branch"
        )
        self.assertEqual(client.repo_calls[-1][1]["branch"], "feat")

        self.sec._tool_project_provision(
            "alpha", steps="setup_user,setup_project"
        )
        name, kw = client.repo_calls[-1]
        self.assertEqual(name, "project_provision")
        self.assertEqual(
            kw["steps"], ["setup_user", "setup_project"]
        )

    def test_repo_tools_capability_probe(self):
        """A sidecar answer carrying repo_admin unlocks the tools;
        without the capability they fail loudly — never a silent
        call into an old sidecar."""
        # Old sidecar: no capabilities anywhere -> loud refusal, the
        # client method is never reached.
        client = self.runner.client
        out = self.sec._tool_repo_status("alpha")
        self.assertEqual(out["error"], "capability_old_sidecar")
        self.assertEqual(client.repo_calls, [])

        # Capability answer travels with a config push.
        runner2, client2 = make_runner(
            self.root,
            bus=EventBus(),
            config_payload={"agent_users": {}},
        )
        self.addCleanup(runner2.close)
        client2.push_result = {
            "changed": True,
            "capabilities": ["repo_admin"],
        }
        self.sec.runner = runner2
        client2.repo_results["repo_status"] = {"project": "alpha"}
        out = self.sec._tool_repo_status("alpha")
        self.assertEqual(out["project"], "alpha")
        # The probe pushed the runner config once to learn them.
        self.assertEqual(client2.pushed_configs, [{"agent_users": {}}])

    def test_repo_tools_error_mapping(self):
        """Structured sidecar failures reach the tool result under
        their own code — same contract as dispatch errors."""
        from bluedirector.sidecar_client import BlueApiError

        client = self.runner.client
        self.runner._capabilities = {id(client): {"repo_admin"}}
        client.repo_fail = BlueApiError(
            409,
            {
                "code": "checkout_busy",
                "message": "checkout has an active agent session",
                "project": "alpha",
            },
        )
        out = self.sec._tool_repo_sync("alpha", "source_to_agent")
        self.assertEqual(out["error"], "checkout_busy")
        self.assertEqual(out["status"], 409)
        self.assertEqual(out["project"], "alpha")

        client.repo_fail = BlueApiError(500, "Internal Server Error")
        out = self.sec._tool_repo_branch("alpha", "list")
        self.assertIn("500", out["error"])

        # dirty_checkout keeps the tool-facing project_dirty name.
        client.repo_fail = BlueApiError(
            409, {"code": "dirty_checkout", "options": ["preserve"]}
        )
        out = self.sec._tool_repo_sync("alpha", "agent_to_source")
        self.assertEqual(out["error"], "project_dirty")


    def test_worker_exec_tool(self):
        """worker_exec forwards to the project's sidecar /exec,
        coerces the string timeout, and is gated on its own
        capability (repo_admin alone does not unlock it)."""
        from bluedirector.sidecar_client import BlueApiError

        client = self.runner.client
        self.runner._capabilities = {id(client): {"repo_admin"}}
        out = self.sec._tool_worker_exec("alpha", "git status")
        self.assertEqual(out["error"], "capability_old_sidecar")
        self.assertEqual(client.repo_calls, [])

        self.runner._capabilities = {id(client): {"worker_exec"}}
        client.repo_results["exec"] = {
            "exit_code": 0, "stdout": "clean\n", "stderr": "",
            "timed_out": False, "truncated": False, "duration_s": 0.1,
        }
        out = self.sec._tool_worker_exec(
            "alpha", "git status", checkout="alpha-2", cwd="sub",
            timeout_s="120",
        )
        self.assertEqual(out["stdout"], "clean\n")
        self.assertEqual(
            client.repo_calls[-1],
            ("exec", {"project": "alpha", "command": "git status",
                      "checkout": "alpha-2", "cwd": "sub",
                      "timeout_s": 120.0}),
        )

        out = self.sec._tool_worker_exec("alpha", "ls", timeout_s="soon")
        self.assertEqual(out["error"], "invalid_timeout")

        client.repo_fail = BlueApiError(
            400, {"code": "cwd_missing", "message": "no such dir"}
        )
        out = self.sec._tool_worker_exec("alpha", "ls")
        self.assertEqual(out["error"], "cwd_missing")
        self.assertEqual(out["status"], 400)


class SecretaryModeConflictTest(unittest.TestCase):
    """Store-era stamp vs configured backend family (fail-soft):
    a mismatch boots the secretary unbound — session_info reports
    the conflict and every store-touching call refuses."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = {
            "agent": {
                "plans_dir": "plans",
                "sessions": {"resume_latest": True},
            }
        }

    def _sec(self, store):
        runner, _ = make_runner(self.root)
        self.addCleanup(runner.close)
        sec, _ = make_echo_secretary(
            self.cfg,
            EventBus(),
            Conversation(),
            runner,
            self.root,
            store,
        )
        self.addCleanup(sec.close)
        return sec

    def test_mismatch_conflicts_and_refuses(self):
        store = SessionStore(self.root / "conversations")
        self.addCleanup(store.close)
        store.check_mode("records")  # stamped by a records-era boot
        sec = self._sec(store)
        self.assertIsNone(sec._session)
        info = sec.session_info()
        self.assertEqual(info["backend"], "blue-agent")
        self.assertEqual(info["mode_conflict"]["stored"], "records")
        self.assertEqual(
            info["mode_conflict"]["configured"], "journal"
        )
        with self.assertRaises(ModeConflictError):
            sec.respond("hola")
        with self.assertRaises(ModeConflictError):
            sec.new_session()
        with self.assertRaises(ModeConflictError):
            sec.resume("latest")
        # Nothing was created in the foreign-era store.
        self.assertEqual(store.list_days(), [])

    def test_same_mode_boots_normally(self):
        store = SessionStore(self.root / "conversations")
        self.addCleanup(store.close)
        store.check_mode("journal")
        sec = self._sec(store)
        self.assertIsNone(sec._mode_conflict)
        self.assertIsNotNone(sec._session)

    def test_missing_stamp_stamps_and_boots(self):
        store = SessionStore(self.root / "conversations")
        self.addCleanup(store.close)
        sec = self._sec(store)
        self.assertIsNone(sec._mode_conflict)
        self.assertIsNotNone(sec._session)
        self.assertEqual(store.mode(), "journal")


class SecretaryPlansTest(unittest.TestCase):
    """Conversation-scoped plan dirs (echo backend)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        cfg = {
            "agent": {
                "plans_dir": "plans",
                "sessions": {"resume_latest": True},
            }
        }
        self.store = SessionStore(self.root / "conversations")
        self.runner, _ = make_runner(self.root)
        self.addCleanup(self.runner.close)
        self.sec, _ = make_echo_secretary(
            cfg,
            EventBus(),
            Conversation(),
            self.runner,
            self.root,
            self.store,
        )
        self.addCleanup(self.sec.close)
        self.plans = self.root / "plans"

    def test_draft_lands_in_conversation_dir(self):
        out = self.sec._tool_create_plan_draft("Mi Plan", "body")
        session = self.sec._session
        d = self.sec._plans_subdir()
        self.assertTrue(d.name.endswith(f"-{session.meta_id}"))
        self.assertTrue((d / "mi-plan.md").is_file())
        self.assertEqual(out["path"], f"plans/{d.name}/mi-plan.md")

    def test_same_title_drafts_get_numeric_suffix(self):
        a = self.sec._tool_create_plan_draft("Plan", "uno")
        b = self.sec._tool_create_plan_draft("Plan", "dos")
        self.assertTrue(a["path"].endswith("plan.md"))
        self.assertTrue(b["path"].endswith("plan-2.md"))

    def test_list_plans_scoped_to_current(self):
        self.sec._session.set_title("Alpha")
        self.sec._tool_create_plan_draft("Plan A", "x")
        self.sec.new_session("Beta")
        self.sec._tool_create_plan_draft("Plan B", "y")
        out = self.sec._tool_list_plans()
        self.assertEqual(
            [p["path"] for p in out["plans"]],
            [f"plans/beta-{self.sec._session.meta_id}/plan-b.md"],
        )

    def test_resume_recovers_scoped_plans(self):
        self.sec._session.set_title("Alpha")
        self.sec._tool_create_plan_draft("Plan A", "x")
        ref = self.sec._session.ref
        meta_id = self.sec._session.meta_id
        self.sec.new_session("Beta")
        self.sec.resume(ref)
        out = self.sec._tool_list_plans()
        self.assertEqual(
            [p["path"] for p in out["plans"]],
            [f"plans/alpha-{meta_id}/plan-a.md"],
        )

    def test_retitle_renames_plan_dir(self):
        self.sec._tool_create_plan_draft("P", "x")
        old = self.sec._plans_subdir()
        self.sec._session.set_title("Nuevo Título")
        new = self.sec._plans_subdir()
        self.assertNotEqual(old, new)
        self.assertTrue(new.name.startswith("nuevo-titulo-"))
        self.assertTrue((new / "p.md").is_file())
        self.assertFalse(old.exists())

    def test_rename_closed_conversation_moves_dir(self):
        self.sec._session.set_title("Alpha")
        self.sec._tool_create_plan_draft("P", "x")
        ref = self.sec._session.ref
        meta_id = self.sec._session.meta_id
        self.sec.new_session("Beta")
        self.store.rename(ref, "Retitled")
        self.assertTrue(
            (self.plans / f"retitled-{meta_id}" / "p.md").is_file()
        )
        self.assertFalse((self.plans / f"alpha-{meta_id}").exists())

    def test_running_task_path_follows_dir_rename(self):
        out = self.sec._tool_create_plan_draft("P", "x")
        path = (self.root / out["path"]).resolve()
        task = self.sec.runner.start(path, project="proj")
        self.sec._session.set_title("Renamed")
        self.assertIn("renamed-", task.plan_path)
        self.assertTrue(Path(task.plan_path).is_file())

    def test_legacy_conversation_without_id_uses_ref_num(self):
        day_dir = self.root / "conversations" / "2026-10-20"
        day_dir.mkdir(parents=True)
        (day_dir / "007.jsonl").write_text(
            '{"kind":"meta","created_at":"t","title":"Vieja"}\n'
        )
        self.sec.resume("2026-10-20#007")
        out = self.sec._tool_create_plan_draft("P", "x")
        self.assertEqual(out["path"], "plans/vieja-007/p.md")

    def test_plan_groups_marks_current_and_owners(self):
        self.sec._session.set_title("Alpha")
        self.sec._tool_create_plan_draft("P", "x")
        (self.plans / "manual").mkdir(parents=True)
        (self.plans / "manual" / "m.md").write_text("# m\n")
        (self.plans / "loose.md").write_text("# l\n")
        out = self.sec.list_plan_groups()
        by_key = {g["key"]: g for g in out["groups"]}
        cur = next(g for g in out["groups"] if g["current"])
        self.assertEqual(cur["label"], "Alpha")
        self.assertEqual(cur["ref"], self.sec._session.ref)
        self.assertEqual(
            cur["plans"][0]["name"], f"{cur['key']}/p.md"
        )
        self.assertIn("manual", by_key)
        self.assertIsNone(by_key["manual"]["ref"])
        self.assertIn("unscoped", by_key)

    def test_annotate_plan_origins_by_dir_and_filename(self):
        self.sec._session.set_title("Alpha")
        out = self.sec._tool_create_plan_draft("P", "x")
        ref = self.sec._session.ref
        draft = str((self.root / out["path"]).resolve())
        sessions = [
            # Original draft path: resolved through its plan dir.
            {"blue_id": "b1", "plan_path": draft},
            # Checkout copy: resolved by filename across plan dirs.
            {"blue_id": "b2", "plan_path": "/elsewhere/proj/plans/p.md"},
            {"blue_id": "b3", "plan_path": "/elsewhere/unknown.md"},
            {"blue_id": "b4", "plan_path": None},
        ]
        got = self.sec.annotate_plan_origins(sessions)
        self.assertEqual(got[0]["conversation"], {"ref": ref, "title": "Alpha"})
        self.assertEqual(got[1]["conversation"], {"ref": ref, "title": "Alpha"})
        self.assertIsNone(got[2]["conversation"])
        self.assertIsNone(got[3]["conversation"])

    def test_plan_project_marker_roundtrip(self):
        out = self.sec._tool_create_plan_draft(
            "Tagged", "body", project="proj"
        )
        self.assertEqual(out["project"], "proj")
        path = self.root / out["path"]
        text = path.read_text()
        self.assertTrue(text.startswith("<!-- project: proj -->"))
        # The listing surfaces the association.
        info = self.sec._tool_list_plans()["plans"][0]
        self.assertEqual(info["project"], "proj")
        # Set, change and clear through the tool.
        out = self.sec._tool_create_plan_draft("Loose", "x")
        self.assertNotIn("project", out)
        out = self.sec._tool_set_plan_project(out["path"], "proj")
        self.assertEqual(out["project"], "proj")
        out = self.sec._tool_set_plan_project(out["path"], None)
        self.assertIsNone(out["project"])
        info = self.sec._tool_list_plans()["plans"]
        self.assertIsNone(
            next(p for p in info if p["name"].endswith("loose.md"))[
                "project"
            ]
        )
        # The body survives edits — only the marker line is touched.
        content = (self.root / out["path"]).read_text()
        self.assertNotIn("<!--", content)
        self.assertIn("# Loose", content)

    def test_set_plan_project_unknown_rejected(self):
        out = self.sec._tool_create_plan_draft("P", "x")
        bad = self.sec._tool_set_plan_project(out["path"], "nope")
        self.assertEqual(bad["code"], "unknown_project")
        self.assertEqual(bad["projects"], ["nope"])
        missing = self.sec._tool_set_plan_project(
            "plans/nope/never.md", "proj"
        )
        self.assertIn("not found", missing["error"])

    def test_create_plan_draft_rejects_unknown_project(self):
        out = self.sec._tool_create_plan_draft(
            "Bad", "x", project="nope"
        )
        self.assertEqual(out["code"], "unknown_project")
        self.assertEqual(self.sec._tool_list_plans()["plans"], [])

    def test_dispatch_defaults_to_associated_project(self):
        out = self.sec._tool_create_plan_draft(
            "Auto", "x", project="proj"
        )
        res = self.sec._tool_dispatch_plan(out["path"])
        self.assertEqual(res["project"], "proj")

    def test_enqueue_defaults_to_associated_project(self):
        out = self.sec._tool_create_plan_draft(
            "Queued", "x", project="proj"
        )
        res = self.sec._tool_plan_queue(
            "enqueue", plan_path=out["path"]
        )
        # proj has no running lane — an idle-head enqueue dispatches.
        self.assertNotIn("error", res)
        entry = res.get("entry") or {}
        self.assertEqual(entry.get("project") or res.get("project"), "proj")


class SentenceDeltasTest(unittest.TestCase):
    """_sentence_deltas must keep sentence/plugin separators attached to
    each chunk: every consumer joins deltas with "" (SSE reply,
    conversation record, SentenceChunker), so stripped separators glue
    words together ("Intendente" + "Absolutamente")."""

    def test_join_reconstructs_original(self):
        text = (
            "Primera frase. Segunda frase! Tercera?\n"
            "Nuevo parrafo sin puntuacion. Y\nsalto simple. Fin."
        )
        self.assertEqual("".join(_sentence_deltas(text)), text)

    def test_plugin_boundary_newline_preserved(self):
        # A reply line ending without punctuation must not glue to the
        # next line.
        text = "Vi lo que paso al Intendente\nAbsolutamente todo bien."
        deltas = list(_sentence_deltas(text))
        self.assertEqual("".join(deltas), text)
        self.assertTrue(deltas[0].endswith("\n"))

    def test_trailing_separator_kept(self):
        text = "Termina con punto. "
        self.assertEqual("".join(_sentence_deltas(text)), text)

    def test_empty_and_blank(self):
        self.assertEqual(list(_sentence_deltas("")), [])
        self.assertEqual(list(_sentence_deltas("   \n  ")), [])


class EchoStreamGlueTest(unittest.TestCase):
    """respond_stream must persist the scripted reply with separators
    intact (regression: deltas used to be stripped, gluing words at
    sentence boundaries)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = SessionStore(self.root / "conversations")
        self.conversation = Conversation()
        self.runner, _ = make_runner(self.root)
        self.addCleanup(self.runner.close)
        self.sec, self.client = make_echo_secretary(
            {"agent": {}},
            EventBus(),
            self.conversation,
            self.runner,
            self.root,
            self.store,
        )
        self.addCleanup(self.sec.close)

    def test_streamed_reply_is_not_glued(self):
        reply = (
            "Vi lo que paso en 3 de febrero al Intendente\n"
            "Absolutamente todo bien. Otra frase aqui."
        )
        self.client.script_map["hola"] = reply
        parts = list(self.sec.respond_stream("hola"))
        deltas = [d for d in parts if isinstance(d, str)]
        self.assertTrue(deltas)
        self.assertEqual("".join(deltas).strip(), reply)
        agent_msgs = [
            m
            for m in self.conversation.history()
            if m.get("role") == "agent"
        ]
        self.assertEqual(agent_msgs[-1]["text"], reply)


class SessionStoreEntryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "conversations"
        self.store = SessionStore(self.root, index_delay_s=30)
        self.addCleanup(self.store.close)

    def test_entry_resolves_ref_forms(self):
        s = self.store.create(title="Objetivo")
        s.close()
        entry = self.store.entry(s.ref)
        self.assertEqual(entry["ref"], s.ref)
        self.assertEqual(entry["title"], "Objetivo")
        self.assertEqual(self.store.entry("1")["ref"], s.ref)

    def test_entry_unknown_returns_none(self):
        self.assertIsNone(self.store.entry("999"))

    def test_entry_sees_buffered_rename_of_open_session(self):
        store = SessionStore(self.root, write_delay_s=30)
        self.addCleanup(store.close)
        s = store.create(title="Antes")
        store.rename(s.ref, "Después")
        self.assertEqual(store.entry(s.ref)["title"], "Después")


class SessionInfoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        cfg = {"agent": {"sessions": {"resume_latest": True}}}
        self.store = SessionStore(self.root / "conversations")
        self.runner, _ = make_runner(self.root)
        self.addCleanup(self.runner.close)
        self.sec, _ = make_echo_secretary(
            cfg,
            EventBus(),
            Conversation(),
            self.runner,
            self.root,
            self.store,
        )
        self.addCleanup(self.sec.close)

    def test_session_info_reports_bound_session(self):
        info = self.sec.session_info()
        self.assertEqual(info["ref"], f"{TODAY}#001")
        self.assertEqual(info["day"], TODAY)
        self.assertIsNotNone(info["title"])

    def test_session_info_follows_switches(self):
        self.sec.new_session("Segunda")
        self.assertEqual(self.sec.session_info()["title"], "Segunda")


class WithCurrentTest(unittest.TestCase):
    """_with_current annotates a listing with the active session."""

    def setUp(self):
        from bluedirector.server import _with_current

        self._with_current = _with_current
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "conversations"
        self.store = SessionStore(self.root, index_delay_s=30)
        self.addCleanup(self.store.close)

    def test_marks_active_in_listed_day(self):
        s = self.store.create()
        self.addCleanup(s.close)
        out = self._with_current(
            {"day": TODAY, "conversations": self.store.list_day(TODAY)[1]},
            s,
            self.store,
        )
        self.assertEqual(out["current_ref"], s.ref)
        self.assertTrue(out["conversations"][0]["active"])

    def test_merges_current_from_other_day(self):
        old_dir = self.root / "2026-10-20"
        old_dir.mkdir(parents=True)
        (old_dir / "001.jsonl").write_text(
            '{"kind":"meta","id":"x","created_at":"t","title":"Vieja"}\n'
        )
        s, _ = self.store.open("2026-10-20#001")
        self.addCleanup(s.close)
        self.store.create()  # today's entry is what list_day returns
        out = self._with_current(
            {"day": TODAY, "conversations": self.store.list_day(TODAY)[1]},
            s,
            self.store,
        )
        self.assertEqual(out["current_ref"], "2026-10-20#001")
        merged = out["conversations"][0]
        self.assertEqual(merged["ref"], "2026-10-20#001")
        self.assertTrue(merged["active"])
        self.assertEqual(merged["title"], "Vieja")

    def test_merges_current_into_empty_day(self):
        old_dir = self.root / "2026-10-20"
        old_dir.mkdir(parents=True)
        (old_dir / "001.jsonl").write_text(
            '{"kind":"meta","id":"x","created_at":"t","title":"Vieja"}\n'
        )
        s, _ = self.store.open("2026-10-20#001")
        self.addCleanup(s.close)
        out = self._with_current(
            {"day": "2026-10-21", "conversations": []}, s, self.store
        )
        self.assertEqual(len(out["conversations"]), 1)
        self.assertEqual(out["conversations"][0]["ref"], s.ref)
        self.assertTrue(out["conversations"][0]["active"])

    def test_recent_listing_enriches_mru(self):
        from bluedirector.server import _recent_listing

        a = self.store.create(title="Uno")
        b = self.store.create(title="Dos")
        a.append({"kind": "msg", "role": "user", "text": "x", "ts": "t"})
        out = _recent_listing(self.store)
        refs = [e["ref"] for e in out["conversations"]]
        self.assertEqual(refs[0], a.ref)  # most recently touched first
        entry = out["conversations"][0]
        self.assertEqual(entry["title"], "Uno")
        self.assertEqual(entry["msg_count"], 1)
        self.assertIn("last_used_at", entry)
        a.close()
        b.close()

    def test_recent_listing_filters_archived(self):
        from bluedirector.server import _recent_listing

        a = self.store.create(title="Uno")
        b = self.store.create(title="Dos")
        a.close()
        b.close()
        self.store.archive(a.ref, True)
        out = _recent_listing(self.store)
        self.assertEqual(
            [e["ref"] for e in out["conversations"]], [b.ref]
        )
        only = _recent_listing(self.store, "only")
        self.assertEqual(
            [e["ref"] for e in only["conversations"]], [a.ref]
        )

    def test_with_current_respects_archived_view(self):
        """An archived current session is not merged into the default
        view (and vice versa) — the view stays truthful, current_ref
        still names it."""
        s = self.store.create()
        self.addCleanup(s.close)
        self.store.archive(s.ref, True)
        entry = self.store.entry(s.ref)
        self.assertTrue(entry["archived"])
        out = self._with_current(
            {"conversations": archived_view([entry], "only")},
            s,
            self.store,
            archived="only",
        )
        self.assertTrue(out["conversations"][0]["active"])
        out = self._with_current(
            {"conversations": archived_view([entry], None)},
            s,
            self.store,
        )
        self.assertEqual(out["current_ref"], s.ref)
        self.assertEqual(out["conversations"], [])

    def test_no_session_leaves_listing_untouched(self):
        out = self._with_current(
            {"day": TODAY, "conversations": [{"ref": f"{TODAY}#001"}]},
            None,
            self.store,
        )
        self.assertIsNone(out["current_ref"])
        self.assertNotIn("active", out["conversations"][0])


if __name__ == "__main__":
    unittest.main()
