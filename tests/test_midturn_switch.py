"""Mid-turn conversation switching + per-conversation prompt queues
(the echo-agent client replies through a gate instead of an LLM).

Run: uv run python -m unittest tests.test_midturn_switch -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path

from bluedirector.conversation import Conversation
from bluedirector.events import EventBus
from bluedirector.secretary import ActiveConversationError
from bluedirector.sessions import SessionStore
from tests.blue_fakes import make_echo_secretary, make_runner


def _wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.01)
    return cond()


def _drain(q):
    out = []
    while True:
        try:
            out.append(q.get_nowait().to_dict())
        except queue.Empty:
            return out


def _unwrap(text):
    """The agent backend wraps a resumed conversation's prompt in a
    `[System note: ...]` transcript prefix — strip it so keys/replies
    see the user's text like the records-era echo did."""
    return text.split("Reply only to what follows.]\n", 1)[-1]


class _Gate:
    """Echo-reply replacement that blocks each turn until released."""

    def __init__(self):
        self.started = []
        self._events = {}
        self._lock = threading.Lock()

    def __call__(self, text):
        text = _unwrap(text)
        ev = threading.Event()
        with self._lock:
            self._events[text] = ev
            self.started.append(text)
        ev.wait(5)
        return f"re: {text}"

    def release(self, text):
        assert _wait(lambda: text in self._events), f"{text} never started"
        self._events[text].set()


class MidTurnSwitchTest(unittest.TestCase):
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
        self.store = SessionStore(self.root / "conversations")
        self.runner, _ = make_runner(self.root)
        self.addCleanup(self.runner.close)
        self.sec = self._secretary(self.store)
        self.gate = _Gate()
        self.client.echo_fn = self.gate
        self.q = self.sec.bus.subscribe()

    def _secretary(self, store):
        sec, self.client = make_echo_secretary(
            self.cfg,
            EventBus(),
            Conversation(),
            self.runner,
            self.root,
            store,
        )
        self.addCleanup(sec.close)
        return sec

    def _thread(self, fn, *args, **kwargs):
        t = threading.Thread(target=fn, args=args, kwargs=kwargs, daemon=True)
        t.start()
        return t

    def _msgs(self, ref):
        return [
            (r["role"], r["text"])
            for r in self.store.read(ref)
            if r.get("kind") == "msg"
        ]

    def test_switch_during_turn_reply_stays_in_original(self):
        a = self.sec.session_info().get("ref")
        t = self._thread(self.sec.respond, "largo", "web", turn_id="t1")
        self.assertTrue(_wait(lambda: "largo" in self.gate.started))
        b = self.sec.new_session()["ref"]
        self.assertEqual(self.sec.session_info().get("ref"), b)
        # The old conversation stays open while its turn runs.
        self.assertIn(a, self.sec._contexts)
        self.gate.release("largo")
        t.join(5)
        self.assertEqual(
            self._msgs(a), [("user", "largo"), ("agent", "re: largo")]
        )
        self.assertEqual(self._msgs(b), [])
        # Released once the turn is done.
        self.assertNotIn(a, self.sec._contexts)
        evs = [e for e in _drain(self.q) if e.get("turn_id") == "t1"]
        self.assertTrue(evs)
        self.assertEqual({e["ref"] for e in evs}, {a})
        stored = self.sec.events(a)["events"]
        self.assertIn("agent_message", [e["type"] for e in stored])

    def test_switch_back_reuses_running_conversation(self):
        a = self.sec.session_info().get("ref")
        t = self._thread(self.sec.respond, "largo", "web")
        self.assertTrue(_wait(lambda: "largo" in self.gate.started))
        busy = self.sec._contexts[a]
        self.sec.new_session()
        self.sec.resume(a)
        self.assertIs(self.sec._ctx, busy)  # same open context
        self.gate.release("largo")
        t.join(5)
        texts = [m["text"] for m in self.sec.conversation.history()]
        self.assertEqual(texts, ["largo", "re: largo"])

    def test_new_turn_in_new_conversation_runs_alongside(self):
        a = self.sec.session_info().get("ref")
        t1 = self._thread(self.sec.respond, "uno", "web")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        b = self.sec.new_session()["ref"]
        t2 = self._thread(self.sec.respond, "dos", "web")
        self.assertTrue(_wait(lambda: "dos" in self.gate.started))
        self.gate.release("dos")
        t2.join(5)
        self.assertFalse(t2.is_alive())
        self.assertTrue(t1.is_alive())  # the old turn is still running
        self.gate.release("uno")
        t1.join(5)
        self.assertEqual(self._msgs(a), [("user", "uno"), ("agent", "re: uno")])
        self.assertEqual(self._msgs(b), [("user", "dos"), ("agent", "re: dos")])

    def test_respond_to_other_conversation_keeps_current(self):
        a = self.sec.session_info().get("ref")
        b = self.sec.new_session()["ref"]
        self.client.echo_fn = lambda text: f"re: {_unwrap(text)}"
        out = self.sec.respond("para a", "web", conversation=a)
        self.assertEqual(out, "re: para a")
        self.assertEqual(self.sec.session_info().get("ref"), b)
        self.assertEqual(self._msgs(a)[-1], ("agent", "re: para a"))
        self.assertEqual(self._msgs(b), [])
        self.assertNotIn(a, self.sec._contexts)  # opened and released

    def test_respond_unknown_conversation_raises(self):
        with self.assertRaises(KeyError):
            self.sec.respond("x", conversation="1999-01-01#001")

    def test_submit_queues_behind_running_turn_in_order(self):
        a = self.sec.session_info().get("ref")
        first = self.sec.submit("uno", "web", turn_id="q1")
        self.assertFalse(first["queued"])
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        second = self.sec.submit("dos", "web", turn_id="q2")
        third = self.sec.submit("tres", "web", turn_id="q3")
        self.assertTrue(second["queued"])
        self.assertEqual((second["position"], third["position"]), (1, 2))
        queued = [e for e in _drain(self.q) if e["type"] == "turn_queued"]
        self.assertEqual([e["turn_id"] for e in queued], ["q2", "q3"])
        self.assertEqual({e["ref"] for e in queued}, {a})
        self.assertEqual(
            [i["turn_id"] for i in self.sec.queued_snapshot()[a]],
            ["q2", "q3"],
        )
        self.assertEqual(self.sec.conversation_status()[a]["queued"], 2)
        # Persisted until started.
        self.assertEqual(len(self.store.queued()[a]), 2)
        time.sleep(0.1)
        self.assertEqual(self.gate.started, ["uno"])  # still waiting
        self.gate.release("uno")
        # The waiting batch drains as one turn, texts joined in order.
        joined = "dos\n\n----------\n\ntres"
        self.assertTrue(_wait(lambda: joined in self.gate.started))
        self.gate.release(joined)
        self.assertTrue(_wait(lambda: len(self._msgs(a)) == 4))
        self.assertEqual(
            [t for _, t in self._msgs(a)],
            ["uno", "re: uno", joined, f"re: {joined}"],
        )
        self.assertTrue(_wait(lambda: not self.sec.queued_snapshot()))
        self.assertEqual(self.store.queued(), {})

    def test_drop_queued_removes_prompt_and_persists(self):
        a = self.sec.session_info().get("ref")
        self.sec.submit("uno", "web", turn_id="d1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self.sec.submit("dos", "web", turn_id="d2")
        self.sec.submit("tres", "web", turn_id="d3")
        _drain(self.q)
        self.assertEqual(self.sec.drop_queued("d2"), a)
        evs = [e for e in _drain(self.q) if e["type"] == "turn_unqueued"]
        self.assertEqual(len(evs), 1)
        self.assertEqual((evs[0]["ref"], evs[0]["turn_id"]), (a, "d2"))
        self.assertEqual(
            [i["turn_id"] for i in self.sec.queued_snapshot()[a]], ["d3"]
        )
        self.assertEqual(
            [i["turn_id"] for i in self.store.queued()[a]], ["d3"]
        )
        # Unknown / already-dropped: no-op.
        self.assertIsNone(self.sec.drop_queued("d2"))
        self.assertIsNone(self.sec.drop_queued("nope", conversation=a))
        self.gate.release("uno")
        self.gate.release("tres")
        self.assertTrue(_wait(lambda: len(self._msgs(a)) == 4))
        self.assertEqual(
            [t for _, t in self._msgs(a)],
            ["uno", "re: uno", "tres", "re: tres"],
        )
        self.assertNotIn("dos", self.gate.started)

    def test_drop_queued_after_dispatch_is_noop(self):
        a = self.sec.session_info().get("ref")
        self.sec.submit("uno", "web", turn_id="e1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self.sec.submit("dos", "web", turn_id="e2")
        self.gate.release("uno")
        self.assertTrue(_wait(lambda: "dos" in self.gate.started))
        _drain(self.q)
        self.assertIsNone(self.sec.drop_queued("e2", conversation=a))
        self.assertFalse(
            [e for e in _drain(self.q) if e["type"] == "turn_unqueued"]
        )
        self.gate.release("dos")
        self.assertTrue(_wait(lambda: len(self._msgs(a)) == 4))

    def test_drop_queued_in_background_conversation(self):
        a = self.sec.session_info().get("ref")
        self.sec.submit("uno", "web", turn_id="b1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self.sec.submit("dos", "web", turn_id="b2")
        self.sec.new_session()
        self.assertEqual(self.sec.drop_queued("b2", conversation=a), a)
        self.assertNotIn(a, self.sec.queued_snapshot())
        self.assertEqual(self.store.queued(), {})
        self.gate.release("uno")
        self.assertTrue(_wait(lambda: a not in self.sec._contexts))

    def test_restore_skips_dropped_prompt(self):
        a = self.sec.session_info().get("ref")
        self.sec.submit("uno", "web", turn_id="s1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self.sec.submit("dos", "web", turn_id="s2")
        self.sec.submit("tres", "web", turn_id="s3")
        self.sec.drop_queued("s2")
        self.store._index.flush_now()
        store2 = SessionStore(self.root / "conversations")
        self.assertEqual(
            [i["turn_id"] for i in store2.queued()[a]], ["s3"]
        )
        self.gate.release("uno")
        self.gate.release("tres")

    def test_submit_to_background_conversation_does_not_switch(self):
        a = self.sec.session_info().get("ref")
        b = self.sec.new_session()["ref"]
        out = self.sec.submit("para a", "web", conversation=a)
        self.assertEqual(out["ref"], a)
        self.gate.release("para a")
        self.assertTrue(_wait(lambda: len(self._msgs(a)) == 2))
        self.assertEqual(self.sec.session_info().get("ref"), b)
        self.assertTrue(_wait(lambda: a not in self.sec._contexts))

    def test_queue_follows_conversation_across_switches(self):
        a = self.sec.session_info().get("ref")
        self.sec.submit("uno", "web")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self.assertTrue(self.sec.submit("dos", "web")["queued"])
        self.sec.new_session()
        self.assertIn(a, self.sec.queued_snapshot())
        self.gate.release("uno")
        self.gate.release("dos")
        self.assertTrue(_wait(lambda: len(self._msgs(a)) == 4))

    def test_queue_survives_restart(self):
        a = self.sec.session_info().get("ref")
        self.sec.submit("uno", "web", turn_id="r1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self.sec.submit("dos", "web", turn_id="r2", extra={"submitter": "w"})
        self.store._index.flush_now()
        # A new process: fresh store + secretary over the same dir.
        store2 = SessionStore(self.root / "conversations")
        self.assertEqual(
            [i["turn_id"] for i in store2.queued()[a]], ["r2"]
        )
        sec2, _ = make_echo_secretary(
            self.cfg, EventBus(), Conversation(), self.runner,
            self.root, store2,
        )
        self.addCleanup(sec2.close)
        ran = []
        sec2.on_queued_turn = lambda *args: ran.append(args)
        self.assertEqual(sec2.restore_queues(), 1)
        self.assertTrue(_wait(lambda: ran))
        text, source, turn_id, kind, ref, extra = ran[0]
        self.assertEqual((text, turn_id, ref), ("dos", "r2", a))
        self.assertEqual(extra, {"submitter": "w"})
        self.gate.release("uno")

    def test_delete_refuses_busy_background_conversation(self):
        a = self.sec.session_info().get("ref")
        t = self._thread(self.sec.respond, "largo", "web")
        self.assertTrue(_wait(lambda: "largo" in self.gate.started))
        self.sec.new_session()
        with self.assertRaises(ActiveConversationError):
            self.sec.delete_conversation(a)
        self.gate.release("largo")
        t.join(5)
        self.assertEqual(self.sec.delete_conversation(a)["ref"], a)

    def test_internal_context_is_not_a_public_tool(self):
        from unittest import mock
        from bluedirector import server

        with mock.patch.object(server.api.state, "secretary", self.sec, create=True):
            names = {tool["name"] for tool in server.list_tools()["tools"]}
        self.assertNotIn("ctx", names)
        self.assertIn("error", self.sec.run_tool("ctx", {}))

    def test_tool_from_rest_binds_to_running_turn(self):
        """A REST tool call (agent CLI) during a background turn acts on
        that turn's conversation, not on the current one."""
        a = self.sec.session_info().get("ref")
        busy = self.sec._contexts[a]
        busy.in_turn = True
        busy.active += 1
        b = self.sec.new_session()["ref"]
        self.sec.run_tool("memory_write", {"section": "goals", "content": "x"})
        busy.in_turn = False
        busy.active -= 1
        self.assertEqual(busy.conversation.memory("goals")["goals"]["content"], "x")
        self.assertEqual(self.sec.conversation.memory(), {})
        self.assertEqual(self.sec.session_info().get("ref"), b)

    def test_run_tool_conv_scope_binds_and_releases(self):
        """``conv`` (the X-Blue-Conversation header a bound session
        forwards via BLUE_CONVERSATION_ID) makes the call act on that
        conversation — not the current one. A conversation that isn't
        open opens in the background just for the call, then closes."""
        a = self.sec.session_info().get("ref")
        b = self.sec.new_session()["ref"]
        self.assertNotIn(a, self.sec._contexts)  # released on switch
        out = self.sec.run_tool(
            "memory_write",
            {"section": "goals", "content": "x"},
            conv=a,
        )
        self.assertNotIn("error", out)
        self.assertEqual(self.sec.session_info().get("ref"), b)
        self.assertNotIn(a, self.sec._contexts)  # opened + released
        # The write and the tool-call journal landed in a; b is clean.
        a_tools = [
            r for r in self.store.read(a) if r.get("kind") == "tool"
        ]
        self.assertEqual(a_tools[-1]["name"], "memory_write")
        a_mem = [
            r
            for r in self.store.read(a)
            if r.get("kind") == "memory" and r.get("section") == "goals"
        ]
        self.assertEqual(a_mem[-1]["content"], "x")
        self.assertFalse(
            [r for r in self.store.read(b) if r.get("kind") in ("tool", "memory")]
        )

    def test_run_tool_conv_scope_unknown_conversation_errors(self):
        """A bogus scope is an error, never a silent re-scope."""
        out = self.sec.run_tool(
            "memory_write",
            {"section": "goals", "content": "x"},
            conv="1999-01-01#001",
        )
        self.assertIn("unknown conversation", out["error"])
        self.assertFalse(
            [
                r
                for r in self.store.read(self.sec.session_info().get("ref"))
                if r.get("kind") == "memory"
            ]
        )

    def test_run_tool_conv_arg_in_args_wins_over_header(self):
        """``conv`` inside the args payload is a supported scope form —
        it beats the header param and is stripped before dispatch."""
        a = self.sec.session_info().get("ref")
        self.sec.new_session()
        out = self.sec.run_tool(
            "memory_write",
            {"section": "goals", "content": "x", "conv": a},
            conv="1999-01-01#001",  # bogus header — the args form wins
        )
        self.assertNotIn("error", out)
        a_mem = [
            r
            for r in self.store.read(a)
            if r.get("kind") == "memory" and r.get("section") == "goals"
        ]
        self.assertEqual(a_mem[-1]["content"], "x")

    def test_run_tool_scope_resolves_plans_subdir(self):
        """A scoped call's plan dir resolves against the scoped
        conversation's session, independent of the current one."""
        a = self.sec.session_info().get("ref")
        self.sec.run_tool(
            "rename_conversation", {"ref": a, "title": "Alpha"}
        )
        b = self.sec.new_session("Beta")["ref"]
        out = self.sec.run_tool(
            "create_plan_draft",
            {"title": "Plan One", "body": "x"},
            conv=a,
        )
        self.assertNotIn("error", out)
        # The draft landed in a's dir (title slug) — never beta-*.
        self.assertTrue(out["path"].startswith("plans/alpha-"), out)
        self.assertTrue((self.root / out["path"]).is_file())
        self.assertFalse(
            [
                p
                for p in (self.root / "plans").glob("beta-*/plan-one.md")
            ]
        )
        self.assertEqual(self.sec.session_info().get("ref"), b)


if __name__ == "__main__":
    unittest.main()
