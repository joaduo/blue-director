"""Conversation synchronization contract (docs/reference/event-bus.md):
``GET /session`` revalidation, ``conversation_version`` ordering,
``conversation_changed`` fields, stamped ``speech_assign`` payloads,
and a two-client scenario where one client resumes while another
converges.

Run: uv run python -m unittest tests.test_session_sync -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import tempfile
import time
import unittest
from collections import OrderedDict
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient

from bluedirector.conversation import Conversation
from bluedirector.events import EventBus
from bluedirector.secretary import Secretary
from bluedirector.server import _announce_turn, api
from bluedirector.sessions import SessionStore
from tests.blue_fakes import make_echo_secretary, make_runner
from tests.test_bus_assign import _drain

TODAY = date.today().isoformat()


def _make_secretary(root: Path, bus: EventBus | None = None):
    """A real echo-agent secretary on a throwaway store."""
    cfg = {"agent": {"plans_dir": "plans", "sessions": {"resume_latest": True}}}
    store = SessionStore(root / "conversations")
    conversation = Conversation()
    runner, _ = make_runner(root)
    bus = bus or EventBus()
    sec, client = make_echo_secretary(cfg, bus, conversation, runner, root, store)
    return sec, runner, client


def _bind_state(sec: Secretary) -> None:
    api.state.bus = sec.bus
    api.state.secretary = sec
    api.state.sessions = sec.store
    api.state.assignments = {}
    api.state.speak_muted = False
    api.state.last_active = None
    api.state.speech_cfg = {}
    api.state.client_focus = OrderedDict()
    api.state.client_activity = OrderedDict()
    api.state.conversation_activity = OrderedDict()


class _FakeSecretary:
    """Minimal session_info surface for the /session payload test."""

    last_turn_interrupted = False
    conversation_version = 7

    def session_info(self):
        return {
            "ref": "2026-11-17#001",
            "title": "T",
            "day": "2026-11-17",
            "backend": "echo",
            "blue_id": None,
            "agent": None,
            "conversation_version": 7,
            "memory": {"facts": 1},
        }

    def interrupt(self):
        return False


class SessionEndpointTest(unittest.TestCase):
    """GET /session — the lightweight revalidation endpoint."""

    def setUp(self):
        api.state.bus = EventBus()
        api.state.assignments = {}
        api.state.speak_muted = False
        api.state.last_active = None
        api.state.speech_cfg = {}
        api.state.secretary = _FakeSecretary()
        self.client = TestClient(api)

    def test_payload_matches_hello_ack_identity(self):
        resp = self.client.get("/session")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["ref"], "2026-11-17#001")
        self.assertEqual(body["title"], "T")
        self.assertEqual(body["day"], "2026-11-17")
        self.assertEqual(body["backend"], "echo")
        self.assertIn("blue_id", body)
        self.assertIn("agent", body)
        self.assertEqual(body["conversation_version"], 7)
        self.assertAlmostEqual(body["server_time"] / 1000, time.time(), delta=5)
        self.assertNotIn("memory", body)


class ConversationVersionTest(unittest.TestCase):
    """The epoch bumps on every successful new/resume."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sec, self.runner, self.client = _make_secretary(Path(self.tmp.name))
        self.addCleanup(self.runner.close)
        self.addCleanup(self.sec.close)

    def test_boot_session_is_version_one(self):
        self.assertEqual(self.sec.session_info()["conversation_version"], 1)

    def test_new_and_resume_increment(self):
        first = self.sec._session.ref
        self.sec.new_session()
        self.assertEqual(self.sec.session_info()["conversation_version"], 2)
        self.sec.resume(first)
        self.assertEqual(self.sec.session_info()["conversation_version"], 3)
        self.assertEqual(self.sec.session_info()["ref"], first)

    def test_conversation_changed_carries_ref_title_and_version(self):
        watcher = self.sec.bus.subscribe()
        self.sec.new_session(title="segunda")
        ev = [e for e in _drain(watcher) if e["type"] == "conversation_changed"][0]
        self.assertEqual(ev["ref"], f"{TODAY}#002")
        self.assertEqual(ev["title"], "segunda")
        self.assertEqual(ev["conversation_version"], 2)
        self.assertIn("backend", ev)


class StampedAssignTest(unittest.TestCase):
    """speech_assign carries the active ref + version so clients can
    spot turns bound to stale state."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sec, self.runner, self.client = _make_secretary(Path(self.tmp.name))
        self.addCleanup(self.runner.close)
        self.addCleanup(self.sec.close)
        _bind_state(self.sec)

    def test_announce_stamps_ref_and_version(self):
        watcher = api.state.bus.subscribe()
        _announce_turn("t1", "blue-smart-1", "blue-smart-1")
        ev = [e for e in _drain(watcher) if e["type"] == "speech_assign"][0]
        self.assertEqual(ev["ref"], self.sec._session.ref)
        self.assertEqual(ev["conversation_version"], 1)


class TwoClientConvergeTest(unittest.TestCase):
    """Client A on the socket, client B switching over REST: A sees the
    live change; a client that missed it revalidates on /session."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sec, self.runner, self.client = _make_secretary(Path(self.tmp.name))
        self.addCleanup(self.runner.close)
        self.addCleanup(self.sec.close)
        _bind_state(self.sec)
        self.client = TestClient(api)

    def test_new_conversation_reaches_clients_and_session(self):
        ref1 = self.sec._session.ref
        with self.client.websocket_connect("/events") as ws:
            ack = ws.receive_json()
            self.assertEqual(ack["ref"], ref1)
            self.assertEqual(ack["conversation_version"], 1)
            resp = self.client.post("/conversations/new", json={"title": "otro"})
            self.assertEqual(resp.status_code, 200)
            ref2 = resp.json()["ref"]
            self.assertNotEqual(ref2, ref1)
            # The live switch reaches connected clients…
            ev = ws.receive_json()
            self.assertEqual(ev["type"], "conversation_changed")
            self.assertEqual(ev["ref"], ref2)
            self.assertEqual(ev["conversation_version"], 2)
        # …and a client that missed it converges via GET /session.
        body = self.client.get("/session").json()
        self.assertEqual(body["ref"], ref2)
        self.assertEqual(body["title"], "otro")
        self.assertEqual(body["conversation_version"], 2)

    def test_resume_bumps_version_for_everyone(self):
        ref1 = self.sec._session.ref
        self.client.post("/conversations/new", json={})
        resp = self.client.post("/conversations/resume", json={"ref": ref1})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = self.client.get("/session").json()
        self.assertEqual(body["ref"], ref1)
        self.assertEqual(body["conversation_version"], 3)

    def test_delete_current_over_rest_switches_and_answers_current(self):
        ref1 = self.sec._session.ref
        ref2 = self.client.post("/conversations/new", json={}).json()["ref"]
        with self.client.websocket_connect("/events") as ws:
            ws.receive_json()  # hello_ack
            resp = self.client.delete(
                f"/conversations/{ref2.replace('#', '%23')}"
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.json()["current"]["ref"], ref1)
            ev = ws.receive_json()
            self.assertEqual(ev["type"], "conversation_changed")
            self.assertEqual(ev["ref"], ref1)
        self.assertEqual(self.client.get("/session").json()["ref"], ref1)

    def test_rename_over_rest_reaches_clients(self):
        ref = self.sec._session.ref
        with self.client.websocket_connect("/events") as ws:
            ws.receive_json()  # hello_ack
            resp = self.client.post(
                "/conversations/rename", json={"ref": ref, "title": "Nuevo"}
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            ev = ws.receive_json()
            self.assertEqual(ev["type"], "conversation_titled")
            self.assertEqual((ev["ref"], ev["title"]), (ref, "Nuevo"))
        self.assertEqual(self.client.get("/session").json()["title"], "Nuevo")

    def test_open_turns_carry_the_ref(self):
        _announce_turn("t-open", "task", None, "automation")
        self.assertIn("t-open", api.state.assignments)
        with self.client.websocket_connect("/events") as ws:
            ack = ws.receive_json()
            turn = [t for t in ack["open_turns"] if t["turn_id"] == "t-open"][0]
            self.assertEqual(turn["ref"], self.sec._session.ref)


if __name__ == "__main__":
    unittest.main()
