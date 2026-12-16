"""`__QUIET__` / `__WAIT_ON__` message directives: classification,
quiet echoes over the agent-sidecar stream, wait registration and the
plan-queue / dispatch wake-ups.

Run: .venv/bin/python -m unittest tests.test_directives -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bluedirector import directives
from bluedirector.conversation import Conversation
from bluedirector.events import EventBus
from bluedirector.secretary import Secretary
from bluedirector.sessions import SessionStore
from tests.blue_fakes import make_echo_secretary, make_runner
from tests.test_agent_chat import FakeBlueClient
from tests.test_plan_queue import CAPS, _finish


def _events(q):
    out = []
    while True:
        try:
            out.append(q.get(timeout=0.2))
        except queue.Empty:
            return out


class ClassifyTest(unittest.TestCase):
    def test_plain_text(self):
        d = directives.classify("hola")
        self.assertEqual((d.kind, d.text, d.quiet), ("text", "hola", False))

    def test_bare_quiet_drops(self):
        self.assertEqual(directives.classify("  __QUIET__ \n").kind, "drop")

    def test_quiet_body(self):
        d = directives.classify("__QUIET__ waiting on the queue")
        self.assertEqual((d.kind, d.text, d.quiet), ("quiet", "waiting on the queue", True))

    def test_token_mid_text_is_plain(self):
        self.assertEqual(directives.classify("say __QUIET__ later").kind, "text")

    def test_wait_valid(self):
        d = directives.classify(
            "__WAIT_ON__\ncondition: plan_queue_empty\nproject: p\n"
            "checkout: main\ndescription: drained"
        )
        self.assertEqual(d.kind, "wait")
        self.assertTrue(d.quiet)
        self.assertIsNone(d.error)
        self.assertEqual(
            d.wait,
            {"condition": "plan_queue_empty", "project": "p", "checkout": "main", "description": "drained"},
        )
        self.assertTrue(d.text.startswith("__WAIT_ON__"))  # kept verbatim

    def test_wait_errors(self):
        for body, why in [
            ("condition: [unclosed", "malformed YAML"),
            ("- a list", "mapping"),
            ("project: p", "missing required key"),
            ("condition: tea_ready", "unknown condition"),
            ("condition: plan_queue_empty", "needs `project`"),
        ]:
            d = directives.classify(f"__WAIT_ON__\n{body}")
            self.assertEqual(d.kind, "wait", body)
            self.assertIsNone(d.wait, body)
            self.assertIn(why, d.error, body)


class AgentStreamQuietTest(unittest.TestCase):
    """blue-agent backend: journal messages classified as they land."""

    def _secretary(self, tmp, replies):
        store = SessionStore(Path(tmp) / "conversations")
        cfg = {
            "agent": {
                "secretary": {
                    "backend": "blue-agent",
                    "url": "http://127.0.0.1:8771",
                    "permission": {"mode": "bypass"},
                }
            }
        }
        with mock.patch.dict("os.environ", {}, clear=True):
            sec = Secretary(
                cfg,
                EventBus(),
                Conversation(),
                runner=mock.MagicMock(),
                base_dir=Path(tmp),
                store=store,
            )
        fake = FakeBlueClient(replies=[("message", {"text": t}) for t in replies])
        sec._agent_chat._client = fake
        return sec

    def _stored_agent_texts(self, sec):
        return [
            r["text"]
            for r in sec._session.lines
            if r.get("kind") == "msg" and r.get("role") == "agent"
        ]

    def test_normal_quiet_sentinel(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp, ["normal", "__QUIET__ note", "__QUIET__"])
            q = sec.bus.subscribe()
            out = list(sec.respond_stream("hi", source="web", turn_id="t1"))
            evs = _events(q)
            msgs = [e.payload for e in evs if e.type == "agent_message"]
            self.assertEqual([m["text"] for m in msgs], ["normal", "note"])
            self.assertNotIn("quiet", msgs[0])
            self.assertTrue(msgs[1]["quiet"])
            self.assertEqual([m["n"] for m in msgs], [0, 1])
            chunks = "".join(e.payload["text"] for e in evs if e.type == "agent_chunk")
            self.assertEqual(chunks, "normal")
            ends = [e.payload["text"] for e in evs if e.type == "message_end"]
            self.assertEqual(ends, ["normal"])
            self.assertNotIn("__QUIET__", "".join(o for o in out if isinstance(o, str)))
            self.assertEqual(self._stored_agent_texts(sec), ["normal", "note"])
            sec.close()

    def test_quiet_then_normal_orders_echoes(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp, ["__QUIET__ thinking", "done"])
            q = sec.bus.subscribe()
            list(sec.respond_stream("hi", turn_id="t2"))
            msgs = [e.payload for e in _events(q) if e.type == "agent_message"]
            self.assertEqual([(m["text"], m.get("quiet", False), m["n"]) for m in msgs],
                             [("thinking", True, 0), ("done", False, 1)])
            sec.close()

    def test_all_silent_turn_stores_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp, ["__QUIET__"])
            q = sec.bus.subscribe()
            self.assertEqual(sec.respond("hi"), "")
            self.assertFalse([e for e in _events(q) if e.type == "agent_message"])
            self.assertEqual(self._stored_agent_texts(sec), [])
            sec.close()

    def test_respond_returns_only_spoken(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp, ["__QUIET__ a note"])
            self.assertEqual(sec.respond("hi"), "")
            self.assertEqual(self._stored_agent_texts(sec), ["a note"])
            sec.close()


class WaitOnTest(unittest.TestCase):
    """Echo backend (replies verbatim) over a fake-sidecar runner with
    a real plan queue."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.bus = EventBus()
        self.runner, self.client = make_runner(self.tmp, config_payload={})
        self.client.push_result = dict(CAPS)
        self.client.repo_results["repo_commit"] = {
            "committed": True, "branch": "feat-one", "head": "sha1",
        }
        self.sec, _ = make_echo_secretary(
            {"agent": {"plans_dir": "plans"}},
            self.bus,
            Conversation(),
            self.runner,
            self.tmp,
            SessionStore(self.tmp / "conversations"),
        )
        (self.tmp / "one.md").write_text("plan one")
        (self.tmp / "two.md").write_text("plan two")
        self.notes = []  # injected (submit) turns: wait-fired / failure notes
        self.turns = []  # always-on dispatch notes run as automated turns
        self.sec.on_automated_turn = lambda text, src: self.turns.append(text)
        self.submit = mock.patch.object(
            self.sec, "submit",
            side_effect=lambda text, *a, **kw: self.notes.append(text),
        )
        self.submit.start()
        self.addCleanup(self.submit.stop)

    def _wait(self, **spec):
        body = "\n".join(f"{k}: {v}" for k, v in spec.items())
        return self.sec.respond(f"__WAIT_ON__\n{body}")

    def _pending(self):
        """Live wait registrations — the store of `__WAIT_ON__` holds."""
        return [w for ws in self.sec._waits.values() for w in ws]

    def _enqueue(self, plan):
        return self.sec._tool_plan_queue("enqueue", plan_path=plan, project="proj")

    def test_registers_quietly(self):
        e1 = self._enqueue("one.md")
        q = self.bus.subscribe()
        reply = self._wait(condition="plan_queue_empty", project="proj", description="queue drained")
        self.assertEqual(reply, "")
        evs = _events(q)
        reg = [e.payload for e in evs if e.type == "wait_registered"]
        self.assertEqual(reg[0]["condition"], "plan_queue_empty")
        self.assertEqual(reg[0]["project"], "proj")
        msg = [e.payload for e in evs if e.type == "agent_message"][0]
        self.assertTrue(msg["quiet"])
        self.assertTrue(msg["text"].startswith("__WAIT_ON__"))
        self.assertEqual(len(self._pending()), 1)
        self.assertEqual(self.notes, [])
        self.assertTrue(e1["dispatched"])

    def test_malformed_injects_failure_note(self):
        self.sec.respond("__WAIT_ON__\ncondition: [oops")
        self.assertEqual(len(self.notes), 1)
        self.assertIn("__WAIT_ON__ registration failed", self.notes[0])
        self.assertIn("malformed YAML", self.notes[0])
        self.assertEqual(self._pending(), [])

    def test_unknown_queue_injects_failure_note(self):
        self._wait(condition="plan_queue_empty", project="nope")
        self.assertIn("no plan queue 'nope:main'", self.notes[0])

    def test_plan_queue_empty_fires_once_after_last_plan(self):
        e1 = self._enqueue("one.md")
        self._enqueue("two.md")
        self._wait(condition="plan_queue_empty", project="proj", description="report to the user")
        d1 = _finish(self.runner, self.client, e1["entry"]["dispatch_id"])
        self.sec.notify_dispatch(d1)
        self.assertEqual(len(self._pending()), 1)  # one still pending
        self.assertNotIn("Also resolved wait", self.turns[-1])
        out = self.sec._tool_plan_queue("advance", project="proj")
        d2 = _finish(self.runner, self.client, out["dispatch"]["dispatch_id"])
        q = self.bus.subscribe()
        self.sec.notify_dispatch(d2)
        # Resolved silently inside the always-on note: no second turn.
        self.assertEqual(self.notes, [])
        self.assertEqual(len(self.turns), 2)
        self.assertIn(
            'Also resolved wait(s): plan_queue_empty proj:main '
            '("report to the user").',
            self.turns[-1],
        )
        self.assertEqual(self._pending(), [])
        fired = [e.payload for e in _events(q) if e.type == "wait_fired"]
        self.assertEqual([f["condition"] for f in fired], ["plan_queue_empty"])
        self.sec.notify_dispatch(d2)
        self.assertNotIn("Also resolved wait", self.turns[-1])

    def test_already_drained_fires_now(self):
        e1 = self._enqueue("one.md")
        d1 = _finish(self.runner, self.client, e1["entry"]["dispatch_id"])
        self.sec.notify_dispatch(d1)
        self._wait(condition="plan_queue_empty", project="proj")
        self.assertEqual(self.notes, ["[System note: wait fired — plan_queue_empty proj:main]"])
        self.assertEqual(self._pending(), [])

    def test_dispatch_finished_by_blue_id(self):
        e1 = self._enqueue("one.md")
        d1 = self.runner.registry.get(e1["entry"]["dispatch_id"])
        self._wait(condition="dispatch_finished", blue_id=d1.blue_id, description="d1 done")
        self.assertEqual(self.notes, [])
        _finish(self.runner, self.client, d1.id)
        q = self.bus.subscribe()
        self.sec.notify_dispatch(d1)
        # Exactly one turn — the always-on note, naming the wait.
        self.assertEqual(self.notes, [])
        self.assertEqual(len(self.turns), 1)
        self.assertIn("finished its turn", self.turns[0])
        self.assertIn(
            f'Also resolved wait(s): dispatch_finished {d1.blue_id} ("d1 done").',
            self.turns[0],
        )
        self.assertEqual(self._pending(), [])
        fired = [e.payload for e in _events(q) if e.type == "wait_fired"]
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0]["condition"], "dispatch_finished")

    def test_dispatch_finished_any(self):
        e1 = self._enqueue("one.md")
        self._wait(condition="dispatch_finished")
        d1 = _finish(self.runner, self.client, e1["entry"]["dispatch_id"])
        self.sec.notify_dispatch(d1)
        self.assertEqual(self.notes, [])
        self.assertEqual(len(self.turns), 1)
        self.assertIn("Also resolved wait(s): dispatch_finished.", self.turns[0])
        self.assertEqual(self._pending(), [])

    def test_dispatch_finished_muted_still_fires_turn(self):
        # A muted session keeps the note out of the turn stream, so
        # the wait needs its own wake-up turn.
        e1 = self._enqueue("one.md")
        self._wait(condition="dispatch_finished", description="d1 done")
        d1 = _finish(self.runner, self.client, e1["entry"]["dispatch_id"])
        d1.notify_secretary = False
        self.sec.notify_dispatch(d1)
        self.assertEqual(self.turns, [])
        self.assertEqual(self.notes, ["[System note: wait fired — d1 done]"])
        self.assertEqual(self._pending(), [])

    def test_wait_in_other_conversation_still_fires_turn(self):
        e1 = self._enqueue("one.md")
        self._wait(condition="dispatch_finished", description="d1 done")
        with self.sec._waits_lock:
            for w in self.sec._waits.pop(next(iter(self.sec._waits))):
                w["ref"] = "other-conv"
                self.sec._waits.setdefault("other-conv", []).append(w)
        d1 = _finish(self.runner, self.client, e1["entry"]["dispatch_id"])
        self.sec.notify_dispatch(d1)
        self.assertEqual(len(self.turns), 1)
        self.assertNotIn("Also resolved wait", self.turns[0])
        self.assertEqual(self.notes, ["[System note: wait fired — d1 done]"])

    def test_quiet_echo_reply(self):
        q = self.bus.subscribe()
        self.assertEqual(self.sec.respond("__QUIET__ shh"), "")
        msgs = [e.payload for e in _events(q) if e.type == "agent_message"]
        self.assertEqual([(m["text"], m.get("quiet")) for m in msgs], [("shh", True)])


if __name__ == "__main__":
    unittest.main()
