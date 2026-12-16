"""Server side of mid-turn conversation switching (docs/reference/event-bus.md
§10): bus prompts go through per-conversation queues, background turns
are never spoken, their events/turn_end carry their own ref, and the
snapshot/listing expose busy + queued conversations. A client's own
turn keeps its submitter as speaker in any conversation (§11).

Run: uv run python -m unittest tests.test_background_turns -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from bluedirector.server import (
    _announce_turn,
    _end_turn,
    _handle_client_msg,
    api,
    run_queued_turn,
    retarget_after_switch,
)
from tests.test_bus_assign import _client, _drain
from tests.test_midturn_switch import _Gate, _wait
from tests.test_session_sync import _bind_state, _make_secretary


class BackgroundTurnsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sec, self.runner, self.client = _make_secretary(Path(self.tmp.name))
        self.addCleanup(self.runner.close)
        self.addCleanup(self.sec.close)
        _bind_state(self.sec)
        api.state.sessions = self.sec.store
        self.sec.on_queued_turn = run_queued_turn
        self.sec.on_switch = retarget_after_switch
        self.gate = _Gate()
        self.client.echo_fn = self.gate
        self.bus = self.sec.bus
        self.q, self.meta = _client(self.bus, "webclient-a")

    def _prompt(self, text, turn_id, conversation=None):
        msg = {"type": "prompt", "text": text, "turn_id": turn_id}
        if conversation:
            msg["conversation"] = conversation
        _handle_client_msg(self.q, self.meta, msg)

    def _events(self):
        return _drain(self.q)

    def test_prompt_while_busy_is_queued_then_runs(self):
        a = self.sec.session_info().get("ref")
        self._prompt("uno", "t1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self._prompt("dos", "t2")
        evs = self._events()
        queued = [e for e in evs if e["type"] == "turn_queued"]
        self.assertEqual([e["turn_id"] for e in queued], ["t2"])
        self.assertEqual(queued[0]["ref"], a)
        # Not announced yet — it hasn't started.
        self.assertNotIn("t2", api.state.assignments)
        self.gate.release("uno")
        self.gate.release("dos")
        self.assertTrue(_wait(lambda: not api.state.assignments))
        ends = [e for e in self._events() if e["type"] == "turn_end"]
        self.assertEqual([e["turn_id"] for e in ends], ["t1", "t2"])

    def test_unqueue_drops_prompt_and_ends_its_turn(self):
        a = self.sec.session_info().get("ref")
        self._prompt("uno", "t1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self._prompt("dos", "t2")
        self._prompt("tres", "t3")
        self._events()
        _handle_client_msg(
            self.q, self.meta, {"type": "unqueue", "turn_id": "t2"}
        )
        evs = self._events()
        un = [e for e in evs if e["type"] == "turn_unqueued"]
        self.assertEqual([(e["turn_id"], e["ref"]) for e in un], [("t2", a)])
        end = [e for e in evs if e["type"] == "turn_end"]
        self.assertEqual(len(end), 1)
        self.assertEqual(
            (end[0]["turn_id"], end[0]["ref"], end[0]["interrupted"],
             end[0]["unqueued"]),
            ("t2", a, True, True),
        )
        # Already dropped / running → no-op, nothing emitted.
        _handle_client_msg(
            self.q, self.meta, {"type": "unqueue", "turn_id": "t2"}
        )
        _handle_client_msg(
            self.q, self.meta, {"type": "unqueue", "turn_id": "t1"}
        )
        self.assertFalse(
            [e for e in self._events()
             if e["type"] in ("turn_unqueued", "turn_end")]
        )
        self.gate.release("uno")
        self.gate.release("tres")
        self.assertTrue(_wait(lambda: not api.state.assignments))
        self.assertNotIn("dos", self.gate.started)

    def test_rest_unqueue_endpoint(self):
        a = self.sec.session_info().get("ref")
        self._prompt("uno", "t1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self._prompt("dos", "t2")
        client = TestClient(api)
        path = f"/conversations/{a.replace('#', '%23')}/queued/t2"
        resp = client.delete(path)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["ref"], a)
        self.assertNotIn(a, self.sec.queued_snapshot())
        self.assertEqual(client.delete(path).status_code, 404)
        self.gate.release("uno")
        self.assertTrue(_wait(lambda: not api.state.assignments))

    def test_switch_mid_turn_keeps_user_turn_and_tags_old_turn(self):
        a = self.sec.session_info().get("ref")
        self._prompt("largo", "t1")
        self.assertTrue(_wait(lambda: "largo" in self.gate.started))
        self.assertEqual(api.state.assignments["t1"]["target"], "webclient-a")
        self._events()
        b = self.sec.new_session()["ref"]
        evs = self._events()
        # A client's own turn keeps its speaker across a switch: the
        # client itself stays silent while it looks elsewhere.
        reassigned = [
            e for e in evs
            if e["type"] == "speech_assign" and e["turn_id"] == "t1"
        ]
        self.assertEqual(reassigned, [])
        self.assertEqual(api.state.assignments["t1"]["target"], "webclient-a")
        self.gate.release("largo")
        self.assertTrue(_wait(lambda: "t1" not in api.state.assignments))
        evs = self._events()
        reply = [e for e in evs if e["type"] == "agent_message"][0]
        end = [e for e in evs if e["type"] == "turn_end"][0]
        self.assertEqual((reply["ref"], end["ref"]), (a, a))
        stored = [e["type"] for e in self.sec.events(a)["events"]]
        self.assertIn("turn_end", stored)
        self.assertNotIn(
            "turn_end", [e["type"] for e in self.sec.events(b)["events"]]
        )

    def test_prompt_to_background_conversation_targets_its_submitter(self):
        a = self.sec.session_info().get("ref")
        self.sec.new_session()
        self._prompt("para a", "t9", conversation=a)
        self.gate.release("para a")
        self.assertTrue(_wait(lambda: "t9" not in api.state.assignments))
        evs = self._events()
        assign = [e for e in evs if e["type"] == "speech_assign"][0]
        self.assertEqual((assign["target"], assign["ref"]), ("webclient-a", a))
        msgs = [e for e in evs if e["type"] == "user_message"]
        self.assertEqual(msgs[0]["ref"], a)

    def test_prompt_unknown_conversation_ends_turn_with_error(self):
        self._prompt("x", "t0", conversation="1999-01-01#001")
        end = [e for e in self._events() if e["type"] == "turn_end"][0]
        self.assertEqual(end["turn_id"], "t0")
        self.assertIn("unknown conversation", end["error"])

    def test_snapshot_and_listing_expose_busy_and_queued(self):
        a = self.sec.session_info().get("ref")
        self._prompt("uno", "t1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self._prompt("dos", "t2")
        client = TestClient(api)
        with client.websocket_connect("/events") as ws:
            ack = ws.receive_json()
        self.assertEqual([i["turn_id"] for i in ack["queued"][a]], ["t2"])
        self.assertEqual(
            {t["turn_id"]: t["ref"] for t in ack["open_turns"]}, {"t1": a}
        )
        listing = client.get("/conversations?recent=true").json()
        row = next(e for e in listing["conversations"] if e["ref"] == a)
        self.assertTrue(row["busy"])
        self.assertEqual(row["queued"], 1)
        self.gate.release("uno")
        self.gate.release("dos")
        self.assertTrue(_wait(lambda: not api.state.assignments))

    def test_rest_prompt_endpoint_targets_conversation(self):
        a = self.sec.session_info().get("ref")
        b = self.sec.new_session()["ref"]
        client = TestClient(api)
        resp = client.post(
            f"/conversations/{a.replace('#', '%23')}/prompt",
            json={"text": "hola a", "source": "cli"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["ref"], a)
        self.gate.release("hola a")
        self.assertTrue(_wait(lambda: not api.state.assignments))
        self.assertEqual(self.sec.session_info().get("ref"), b)
        texts = [
            e.get("text") for e in self.sec.events(a)["events"]
            if e["type"] == "agent_message"
        ]
        self.assertEqual(texts, ["re: hola a"])
        bad = client.post(
            "/conversations/1999-01-01%23001/prompt", json={"text": "x"}
        )
        self.assertEqual(bad.status_code, 404)

    def test_delete_busy_background_conversation_conflicts(self):
        a = self.sec.session_info().get("ref")
        self._prompt("largo", "t1")
        self.assertTrue(_wait(lambda: "largo" in self.gate.started))
        self.sec.new_session()
        client = TestClient(api)
        resp = client.delete(f"/conversations/{a.replace('#', '%23')}")
        self.assertEqual(resp.status_code, 409)
        self.gate.release("largo")
        self.assertTrue(_wait(lambda: not api.state.assignments))

    def test_announce_background_ref_targets_submitter(self):
        a = self.sec.session_info().get("ref")
        self.sec.new_session()
        target = _announce_turn("tx", "webclient-a", "webclient-a", ref=a)
        self.assertEqual(target, "webclient-a")
        _end_turn("tx")

    def test_switch_silences_coupled_automated_turn(self):
        a = self.sec.session_info().get("ref")
        target = _announce_turn("ta", "task", None, "automation", ref=a)
        self.assertEqual(target, "webclient-a")
        self._events()
        self.sec.new_session()
        evs = [
            e for e in self._events()
            if e["type"] == "speech_assign" and e["turn_id"] == "ta"
        ]
        self.assertEqual([(e["target"], e["ref"]) for e in evs], [("none", a)])
        _end_turn("ta")


if __name__ == "__main__":
    unittest.main()
