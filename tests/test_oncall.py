"""On-call secretary — the lazily-minted ``oncall``-tagged conversation
that takes dispatch-finish notes as turns when no conversation can,
judges the outcome, and holds pending verdicts for the next client
hello.

Run: .venv/bin/python -m unittest tests.test_oncall -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import queue
import tempfile
import time
import unittest
from collections import OrderedDict
from pathlib import Path

from bluedirector.conversation import Conversation
from bluedirector.events import EventBus
from bluedirector.secretary import ONCALL_TAG, ONCALL_TITLE
from bluedirector.server import _handle_client_msg, api
from bluedirector.sessions import SessionStore
from tests.blue_fakes import make_echo_secretary, make_runner
from tests.test_plan_queue import CAPS, _finish


def _drain(q):
    out = []
    while True:
        try:
            out.append(q.get(timeout=0.2))
        except queue.Empty:
            return out


def _wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.01)


class OncallTest(unittest.TestCase):
    """Echo secretary (verbatim replies) with every conversation
    context dropped — the ``ctx is None`` finish path."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.bus = EventBus()
        self.runner, self.rclient = make_runner(
            self.tmp, config_payload={}
        )
        self.sec, self.client = make_echo_secretary(
            {"agent": {"plans_dir": "plans"}},
            self.bus,
            Conversation(),
            self.runner,
            self.tmp,
            SessionStore(self.tmp / "conversations"),
        )
        self.rclient.push_result = dict(CAPS)
        self.rclient.repo_results["repo_commit"] = {
            "committed": True,
            "branch": "feat-one",
            "head": "sha1",
        }
        (self.tmp / "one.md").write_text("plan one")
        # Nobody to notify in a conversation.
        self.sec._ctx = None
        self.sec._contexts.clear()

    def tearDown(self):
        self.sec.close()

    def _enqueue(self, plan="one.md"):
        return self.sec._tool_plan_queue(
            "enqueue", plan_path=plan, project="proj"
        )

    def _notify(self, kind="turn_result"):
        e = self._enqueue()
        d = _finish(
            self.runner, self.rclient, e["entry"]["dispatch_id"], kind
        )
        self.sec.notify_dispatch(d)
        return d

    def _wait_turns(self):
        """Wait until every open context is idle — the drain threads
        finished (each released ctx drops out of ``_contexts``)."""
        _wait(
            lambda: not self.sec._contexts
            or all(
                not c.draining and c.active == 0
                for c in self.sec._contexts.values()
            )
        )

    def _oncall_entries(self):
        out = []
        for day in self.sec.store.list_days():
            _, entries = self.sec.store.list_day(day)
            out += [
                e for e in entries if ONCALL_TAG in (e.get("tags") or [])
            ]
        return out

    # -- context resolution + the turn --------------------------------

    def test_mints_oncall_conversation_and_runs_turn(self):
        self._notify()
        self._wait_turns()
        entries = self._oncall_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["title"], ONCALL_TITLE)
        # The turn ran in it: a first turn doubles as the sidecar
        # session's create prompt — the backend sees the note plus
        # the decision prompt; the stored note stays clean.
        self.assertEqual(len(self.client.created), 1)
        sent = self.client.created[0]["prompt"]
        self.assertIn("plan queue", sent)
        self.assertIn("On-call secretary", sent)
        ref = entries[0]["ref"]
        stored = [
            r
            for r in self.sec.events(ref)["events"]
            if r["type"] == "event_message"
        ]
        self.assertEqual(len(stored), 1)
        self.assertNotIn("On-call secretary", stored[0]["text"])

    def test_created_event_announced_inactive(self):
        q = self.bus.subscribe()
        self._notify()
        self._wait_turns()
        created = [
            e.payload
            for e in _drain(q)
            if e.type == "conversation_created"
        ]
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0]["activate"])

    def test_reuses_same_conversation_across_finishes(self):
        self._notify()
        self._wait_turns()
        self.sec._tool_plan_queue("advance", project="proj")
        self._notify()
        self._wait_turns()
        # Released between turns: the resolver found it again on disk.
        self.assertEqual(len(self._oncall_entries()), 1)

    def test_archived_oncall_remints(self):
        self._notify()
        self._wait_turns()
        ref = self._oncall_entries()[0]["ref"]
        self.sec._ctx_for(ref).session.set_archived(True)
        self.sec._tool_plan_queue("advance", project="proj")
        self._notify()
        self._wait_turns()
        refs = [e["ref"] for e in self._oncall_entries()]
        self.assertEqual(len(refs), 2)
        self.assertNotEqual(refs[0], refs[1])

    def test_muted_session_keeps_silent_path(self):
        e = self._enqueue()
        d = _finish(
            self.runner, self.rclient, e["entry"]["dispatch_id"]
        )
        d.notify_secretary = False
        q = self.bus.subscribe()
        self.sec.notify_dispatch(d)
        self.assertEqual(self._oncall_entries(), [])
        notices = [
            e.payload for e in _drain(q) if e.type == "notice"
        ]
        self.assertEqual(len(notices), 1)
        self.assertEqual(self.sec.store.pending_verdicts(), [])

    # -- the verdict ---------------------------------------------------

    def test_ambiguous_finish_holds_unresolved_verdict(self):
        # The verbatim echo never advances the lane.
        self._notify()
        self._wait_turns()
        verdicts = self.sec.store.pending_verdicts()
        self.assertEqual(len(verdicts), 1)
        self.assertEqual(verdicts[0]["verdict"], "unresolved")
        self.assertEqual(verdicts[0]["key"], "proj:main")
        self.assertTrue(verdicts[0]["verdict_id"])
        evs = [
            e.payload
            for e in _drain(self.bus.subscribe())
            if e.type == "pending_verdict"
        ]
        self.assertEqual(evs, [])  # emitted before we subscribed

    def test_clean_advance_holds_no_verdict(self):
        def judge(text):
            self.sec._tool_plan_queue("advance", project="proj")
            return "advanced"

        self.client.echo_fn = judge
        self._notify()
        self._wait_turns()
        self.assertEqual(self.sec.store.pending_verdicts(), [])

    def test_error_finish_holds_failed_verdict(self):
        self._notify(kind="error")
        self._wait_turns()
        verdicts = self.sec.store.pending_verdicts()
        self.assertEqual(len(verdicts), 1)
        self.assertEqual(verdicts[0]["verdict"], "failed")

    def test_verdict_emitted_live(self):
        q = self.bus.subscribe()
        self._notify()
        self._wait_turns()
        evs = [
            e.payload for e in _drain(q) if e.type == "pending_verdict"
        ]
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["verdict"], "unresolved")
        self.assertTrue(evs[0]["ref"])

    # -- hello replay ---------------------------------------------------

    def _fresh_state(self):
        api.state.bus = EventBus()
        api.state.assignments = {}
        api.state.speak_muted = False
        api.state.last_active = None
        api.state.speech_cfg = {}
        api.state.client_focus = OrderedDict()
        api.state.client_activity = OrderedDict()
        api.state.conversation_activity = OrderedDict()
        api.state.secretary = self.sec

    def test_hello_replays_verdicts_deliver_once(self):
        self._notify()
        self._wait_turns()
        self._fresh_state()
        q = api.state.bus.subscribe()
        meta = {"client": None, "client_id": None}
        _handle_client_msg(
            q, meta, {"type": "hello", "client": "web", "client_id": "w1"}
        )
        evs = [
            e.payload for e in _drain(q) if e.type == "pending_verdict"
        ]
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["verdict"], "unresolved")
        # Drained — a second hello sees nothing.
        q2 = api.state.bus.subscribe()
        _handle_client_msg(
            q2,
            {"client": None, "client_id": None},
            {"type": "hello", "client": "web", "client_id": "w2"},
        )
        self.assertEqual(
            [e for e in _drain(q2) if e.type == "pending_verdict"], []
        )

    def test_voice_hello_does_not_take_verdicts(self):
        self._notify()
        self._wait_turns()
        self._fresh_state()
        q = api.state.bus.subscribe()
        _handle_client_msg(
            q,
            {"client": None, "client_id": None},
            {"type": "hello", "client": "voice", "client_id": "v1"},
        )
        self.assertEqual(
            [e for e in _drain(q) if e.type == "pending_verdict"], []
        )
        self.assertEqual(len(self.sec.store.pending_verdicts()), 1)


if __name__ == "__main__":
    unittest.main()
