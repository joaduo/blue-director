"""Batch drain of per-conversation prompt queues (docs/reference/event-bus.md
§10): prompts waiting behind a running turn fold into a single turn
whose user message is the queued texts joined in FIFO order; each
folded turn_id closes ``merged`` into the winning turn.

Run: uv run python -m unittest tests.test_queue_batch -v
"""

import os

os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
import tempfile
import unittest
from pathlib import Path

from bluedirector.server import _handle_client_msg, api, run_queued_turn
from tests.test_bus_assign import _client, _drain
from tests.test_midturn_switch import (
    MidTurnSwitchTest,
    _Gate,
    _wait,
)
from tests.test_session_sync import _bind_state, _make_secretary


class QueueBatchTest(MidTurnSwitchTest):
    """Secretary level (echo backend, no server runner): the drainer
    joins a waiting batch into one turn."""

    def test_queued_prompts_drain_as_one_turn(self):
        a = self.sec.session_info().get("ref")
        self.sec.submit("uno", "web", turn_id="q1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self.sec.submit("dos", "web", turn_id="q2")
        self.sec.submit("tres", "web", turn_id="q3")
        self.gate.release("uno")
        joined = "dos\n\n----------\n\ntres"
        self.assertTrue(_wait(lambda: joined in self.gate.started))
        # One turn for both prompts — no separate "dos"/"tres" turns.
        self.assertEqual(self.gate.started, ["uno", joined])
        self.gate.release(joined)
        self.assertTrue(_wait(lambda: len(self._msgs(a)) == 4))
        self.assertEqual(
            self._msgs(a),
            [
                ("user", "uno"),
                ("agent", "re: uno"),
                ("user", joined),
                ("agent", f"re: {joined}"),
            ],
        )

    def test_lone_queued_prompt_runs_unmerged(self):
        a = self.sec.session_info().get("ref")
        self.sec.submit("uno", "web", turn_id="q1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self.sec.submit("dos", "web", turn_id="q2")
        self.gate.release("uno")
        self.assertTrue(_wait(lambda: "dos" in self.gate.started))
        self.gate.release("dos")
        self.assertTrue(_wait(lambda: len(self._msgs(a)) == 4))
        self.assertEqual(
            [t for _, t in self._msgs(a)],
            ["uno", "re: uno", "dos", "re: dos"],
        )

    def test_prompt_arriving_mid_batch_forms_next_batch(self):
        a = self.sec.session_info().get("ref")
        self.sec.submit("uno", "web", turn_id="q1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self.sec.submit("dos", "web", turn_id="q2")
        self.sec.submit("tres", "web", turn_id="q3")
        self.gate.release("uno")
        joined = "dos\n\n----------\n\ntres"
        self.assertTrue(_wait(lambda: joined in self.gate.started))
        # Late while the batch turn runs: it waits for the next drain.
        self.sec.submit("cuatro", "web", turn_id="q4")
        self.assertEqual(
            [i["turn_id"] for i in self.sec.queued_snapshot()[a]], ["q4"]
        )
        self.gate.release(joined)
        self.assertTrue(_wait(lambda: "cuatro" in self.gate.started))
        self.gate.release("cuatro")
        self.assertTrue(_wait(lambda: len(self._msgs(a)) == 6))
        self.assertEqual(
            [t for _, t in self._msgs(a)],
            [
                "uno",
                "re: uno",
                joined,
                f"re: {joined}",
                "cuatro",
                "re: cuatro",
            ],
        )

    def test_queue_persistence_reflects_the_drain(self):
        a = self.sec.session_info().get("ref")
        self.sec.submit("uno", "web", turn_id="q1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self.sec.submit("dos", "web", turn_id="q2")
        self.sec.submit("tres", "web", turn_id="q3")
        self.assertEqual(len(self.store.queued()[a]), 2)
        self.gate.release("uno")
        joined = "dos\n\n----------\n\ntres"
        self.assertTrue(_wait(lambda: joined in self.gate.started))
        # The batch popped the whole queue even though its turn still
        # runs: nothing left waiting, in memory or on disk.
        self.assertNotIn(a, self.sec.queued_snapshot())
        self.assertEqual(self.store.queued(), {})
        self.gate.release(joined)
        self.assertTrue(_wait(lambda: len(self._msgs(a)) == 4))


class QueueBatchServerTest(unittest.TestCase):
    """Server level (bus prompts through ``run_queued_turn``): folded
    turn_ids close ``merged`` the moment the batch turn is announced."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sec, self.runner, self.client = _make_secretary(Path(self.tmp.name))
        self.addCleanup(self.runner.close)
        self.addCleanup(self.sec.close)
        _bind_state(self.sec)
        api.state.sessions = self.sec.store
        self.sec.on_queued_turn = run_queued_turn
        self.gate = _Gate()
        self.client.echo_fn = self.gate
        self.bus = self.sec.bus
        self.q, self.meta = _client(self.bus, "webclient-a")

    def _prompt(self, text, turn_id):
        _handle_client_msg(
            self.q,
            self.meta,
            {"type": "prompt", "text": text, "turn_id": turn_id},
        )

    def _events(self):
        return _drain(self.q)

    def test_folded_turn_ids_close_merged(self):
        a = self.sec.session_info().get("ref")
        self._prompt("uno", "t1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self._prompt("dos", "t2")
        self._prompt("tres", "t3")
        self._events()
        self.gate.release("uno")
        joined = "dos\n\n----------\n\ntres"
        self.assertTrue(_wait(lambda: joined in self.gate.started))
        evs = self._events()
        # The batch turn runs under the first queued turn_id; the
        # folded one closes merged — before the merged turn ends.
        merged = [
            e
            for e in evs
            if e["type"] == "turn_end" and e.get("merged")
        ]
        self.assertEqual(len(merged), 1)
        self.assertEqual(
            (merged[0]["turn_id"], merged[0]["merged_into"],
             merged[0]["interrupted"], merged[0]["ref"]),
            ("t3", "t2", False, a),
        )
        assigns = [
            e for e in evs
            if e["type"] == "speech_assign" and e["turn_id"] == "t2"
        ]
        self.assertEqual(len(assigns), 1)
        # No folded id ever announces a turn of its own.
        self.assertNotIn("t3", api.state.assignments)
        user = [e for e in evs if e["type"] == "user_message"]
        self.assertEqual(
            [(e["turn_id"], e["text"]) for e in user], [("t2", joined)]
        )
        self.gate.release(joined)
        self.assertTrue(_wait(lambda: not api.state.assignments))
        ends = [e for e in self._events() if e["type"] == "turn_end"]
        self.assertEqual([e["turn_id"] for e in ends], ["t2"])
        # The merged close is stored in the conversation too.
        stored = [
            e
            for e in self.sec.events(a)["events"]
            if e["type"] == "turn_end"
        ]
        self.assertIn(
            ("t3", True, "t2"),
            [(e["turn_id"], e.get("merged"), e.get("merged_into")) for e in stored],
        )

    def test_folded_take_keeps_its_stt_on_the_merged_close(self):
        """Forwarded takes carry their engine identity as ``stt`` in
        the prompt's ``extra``: the batch leader's rides its
        ``speech_assign``/``turn_end``, and each folded take keeps its
        own on the merged close."""
        self._prompt("uno", "t1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self.sec.submit(
            "dos", "web", turn_id="t2",
            extra={"stt": {"engine": "groq"}},
        )
        self.sec.submit(
            "tres", "web", turn_id="t3",
            extra={"stt": {"engine": "stt-service"}},
        )
        self._events()
        self.gate.release("uno")
        joined = "dos\n\n----------\n\ntres"
        self.assertTrue(_wait(lambda: joined in self.gate.started))
        evs = self._events()
        assign = [
            e for e in evs
            if e["type"] == "speech_assign" and e["turn_id"] == "t2"
        ][0]
        self.assertEqual(assign["stt"], {"engine": "groq"})
        merged = [
            e for e in evs
            if e["type"] == "turn_end" and e.get("merged")
        ]
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["turn_id"], "t3")
        self.assertEqual(merged[0]["stt"], {"engine": "stt-service"})
        self.gate.release(joined)
        self.assertTrue(_wait(lambda: not api.state.assignments))
        ends = [e for e in self._events() if e["type"] == "turn_end"]
        self.assertEqual([e["turn_id"] for e in ends], ["t2"])
        self.assertEqual(ends[0]["stt"], {"engine": "groq"})

    def test_single_queued_prompt_has_no_merged_close(self):
        self._prompt("uno", "t1")
        self.assertTrue(_wait(lambda: "uno" in self.gate.started))
        self._prompt("dos", "t2")
        self._events()
        self.gate.release("uno")
        self.assertTrue(_wait(lambda: "dos" in self.gate.started))
        self.gate.release("dos")
        self.assertTrue(_wait(lambda: not api.state.assignments))
        ends = [e for e in self._events() if e["type"] == "turn_end"]
        self.assertEqual([e["turn_id"] for e in ends], ["t1", "t2"])
        self.assertFalse([e for e in ends if e.get("merged")])


if __name__ == "__main__":
    unittest.main()
