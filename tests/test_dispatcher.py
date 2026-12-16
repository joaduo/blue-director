"""BlueRunner — dispatch, cap, follow-ups, interrupt, watcher/reaper
finalization and boot adoption, all against FakeBlueClient."""

import queue
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from bluedirector.dispatcher import (
    CapError,
    DivergentBranchesError,
    RunnerError,
)
from bluedirector.events import EventBus
from tests.blue_fakes import make_runner


def _wait_for(pred, timeout=3.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return False


class BlueRunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bus = EventBus()
        self.runner, self.client = make_runner(
            self.root, bus=self.bus, poll_s=0.02
        )
        self.addCleanup(self.runner.close)
        self.addCleanup(self.client.close)

    def test_start_creates_session_and_emits(self):
        d = self.runner.start("/tmp/plan.md", project="proj")
        self.assertEqual(d.agent, "devin")
        self.assertEqual(d.project, "proj")
        self.assertTrue(d.blue_id.startswith("devin-"))
        self.assertEqual(len(self.client.created), 1)
        kw = self.client.created[0]
        self.assertEqual(kw["permission"], {"mode": "bypass"})
        self.assertEqual(
            kw["plan_path"], str(Path("/tmp/plan.md").resolve())
        )
        # cwd is the resolved project dir
        self.assertTrue(kw["cwd"].endswith("proj"))

    def test_start_requires_project(self):
        with self.assertRaises(RunnerError):
            self.runner.start("/tmp/plan.md")

    def test_start_rejects_unknown_project(self):
        with self.assertRaises(RunnerError):
            self.runner.start("/tmp/plan.md", project="nope")

    def test_start_rejects_disabled_agent(self):
        with self.assertRaises(RunnerError):
            self.runner.start("/tmp/plan.md", project="proj", agent="claude")

    def test_cap_counts_in_flight_only(self):
        runner, client = make_runner(
            self.root,
            projects=("p1", "p2", "p3"),
            max_sessions=2,
            poll_s=0.02,
        )
        self.addCleanup(runner.close)
        self.addCleanup(client.close)
        runner.start("/tmp/p1.md", project="p1")
        runner.start("/tmp/p2.md", project="p2")
        with self.assertRaises(CapError):
            runner.start("/tmp/p3.md", project="p3")
        # finishing one frees a slot — idle sessions stay messageable
        first = runner.registry.all()[0]
        client.sessions[first.blue_id].update({"state": "idle"})
        client.add_event(first.blue_id, "turn_result", {"usage": {}})
        self.assertTrue(
            _wait_for(lambda: first.done, timeout=2)
        )
        runner.start("/tmp/p3.md", project="p3")
        self.assertEqual(len(runner.registry.all()), 3)

    def test_busy_project_rejects_dispatch(self):
        # One running agent per project — a second plan dispatch must
        # not touch the checkout while the first turn is in flight.
        self.runner.start("/tmp/p1.md", project="proj")
        with self.assertRaises(RunnerError) as ctx:
            self.runner.start("/tmp/p2.md", project="proj")
        self.assertIn("project_busy", str(ctx.exception))
        # Finishing the turn frees the project.
        d = self.runner.registry.all()[0]
        self.client.sessions[d.blue_id].update({"state": "idle"})
        self.client.add_event(d.blue_id, "turn_result", {})
        self.assertTrue(_wait_for(lambda: d.done, timeout=2))
        d2 = self.runner.start("/tmp/p2.md", project="proj")
        self.assertTrue(d2.blue_id)

    def test_send_followup_resets_done(self):
        d = self.runner.start("/tmp/plan.md", project="proj")
        client = self.client
        client.sessions[d.blue_id]["state"] = "idle"
        client.add_event(d.blue_id, "turn_result", {})
        self.assertTrue(_wait_for(lambda: d.done, timeout=2))
        d2 = self.runner.send(d.id, "keep going")
        self.assertFalse(d2.done)
        self.assertEqual(client.sent, [(d.blue_id, "keep going")])

    def test_send_followup_emits_agent_resumed(self):
        # A message to a done session wakes it — the bus must carry
        # the transition or session lists keep the stale rest state.
        q = self.bus.subscribe(0)
        self.addCleanup(self.bus.unsubscribe, q)
        d = self.runner.start("/tmp/plan.md", project="proj")
        self.assertEqual(q.get(timeout=2).type, "agent_started")
        self.client.sessions[d.blue_id]["state"] = "idle"
        self.client.add_event(d.blue_id, "turn_result", {})
        self.assertTrue(_wait_for(lambda: d.done, timeout=2))
        self.assertEqual(q.get(timeout=2).type, "agent_finished")
        self.runner.send(d.id, "keep going")
        ev = q.get(timeout=2)
        self.assertEqual(ev.type, "agent_resumed")
        self.assertEqual(ev.payload["blue_id"], d.blue_id)
        self.assertEqual(ev.payload["state"], "running")
        # A follow-up to an already-running session is not a resume.
        self.runner.send(d.id, "still going")
        with self.assertRaises(queue.Empty):
            q.get(timeout=0.3)

    def test_send_followup_fires_on_resume_only_when_done(self):
        resumed = []
        self.runner.on_resume = resumed.append
        d = self.runner.start("/tmp/plan.md", project="proj")
        self.runner.send(d.id, "while running")
        self.assertEqual(resumed, [])
        self.client.sessions[d.blue_id]["state"] = "idle"
        self.client.add_event(d.blue_id, "turn_result", {})
        self.assertTrue(_wait_for(lambda: d.done, timeout=2))
        self.runner.send(d.id, "keep going")
        self.assertEqual([x.blue_id for x in resumed], [d.blue_id])

    def test_interrupt_delegates(self):
        d = self.runner.start("/tmp/plan.md", project="proj")
        out = self.runner.interrupt(d.blue_id)
        self.assertTrue(out["interrupted"])
        self.assertEqual(self.client.interrupted, [d.blue_id])

    def test_status_and_events(self):
        d = self.runner.start("/tmp/plan.md", project="proj")
        self.client.add_event(d.blue_id, "message", {"text": "hi"})
        st = self.runner.status(d.blue_id)
        self.assertEqual(st["blue_id"], d.blue_id)
        evs = self.runner.events(d.blue_id)
        self.assertEqual(evs[-1]["kind"], "message")

    def test_events_window_params_forwarded(self):
        d = self.runner.start("/tmp/plan.md", project="proj")
        self.client.add_event(d.blue_id, "message", {"text": "hi"})
        evs = self.runner.events(d.blue_id, limit=1)
        self.assertEqual(evs[-1]["kind"], "message")
        evs = self.runner.events(d.blue_id, kinds="message")
        self.assertTrue(all(e["kind"] == "message" for e in evs))
        evs = self.runner.events(d.blue_id, before_seq=2, limit=1)
        self.assertEqual([e["seq"] for e in evs], [1])

    def test_history_delegates_and_records_params(self):
        d = self.runner.start("/tmp/plan.md", project="proj")
        c = self.client
        c.add_event(d.blue_id, "user_message", {"text": "do it"})
        c.add_event(d.blue_id, "message", {"text": "working"})
        c.add_event(d.blue_id, "turn_result", {})

        out = self.runner.history(d.blue_id, view="turns", n=3)
        self.assertEqual(out["view"], "turns")
        self.assertEqual(out["total"], 1)
        self.assertEqual(out["items"][0]["prompt"], "do it")
        self.assertEqual(out["items"][0]["outcome"], "finished")

        # dispatch id ref resolves too; default kinds = user-facing
        msgs = self.runner.history(d.id, view="messages")
        self.assertEqual(msgs["view"], "messages")
        self.assertEqual(msgs["total"], 2)
        msgs = self.runner.history(
            d.blue_id, view="messages", kinds="all", n=10
        )
        self.assertEqual(msgs["total"], 3)

        call = self.client.history_calls[-1]
        self.assertEqual(call["kinds"], "all")
        self.assertEqual(call["max_chars"], 1600)

    def test_reaper_finalizes_on_idle(self):
        finished = []
        runner, client = make_runner(
            self.root, poll_s=0.02, on_finish=finished.append
        )
        self.addCleanup(runner.close)
        self.addCleanup(client.close)
        d = runner.start("/tmp/plan.md", project="proj")
        client.sessions[d.blue_id]["state"] = "idle"
        self.assertTrue(_wait_for(lambda: d.done, timeout=2))
        self.assertEqual(d.exit_kind, "turn_result")
        self.assertEqual(d.state, "idle")
        self.assertEqual(len(finished), 1)

    def _wait_finish(self):
        """Wait through a finalize: the ``agent_finished``/
        ``agent_interrupted`` bus event fires AFTER ``d.finish`` is
        parsed — ``d.done`` alone races the marker scan. Caller
        subscribes BEFORE the terminal lands (live-only bus)."""
        q = self._finish_q
        while True:
            ev = q.get(timeout=2)
            if ev.type in ("agent_finished", "agent_interrupted"):
                return ev

    def test_finalize_parses_the_finish_marker(self):
        # A turn_result finish scans the journal's message frames —
        # the LAST __FINISH_PLAN__ marker lands on d.finish for the
        # secretary's publish+tag step.
        self._finish_q = self.bus.subscribe()
        self.addCleanup(self.bus.unsubscribe, self._finish_q)
        d = self.runner.start("/tmp/plan.md", project="proj")
        client = self.client
        client.add_event(d.blue_id, "message", {"text": "early"})
        client.add_event(d.blue_id, "message", {"text":
            "done\n__FINISH_PLAN__\n```yaml\n"
            "branch: feat-one\nstatus: done\nhead: abc123\n```"})
        client.sessions[d.blue_id]["state"] = "idle"
        client.add_event(d.blue_id, "turn_result", {})
        self._wait_finish()
        self.assertEqual(d.finish, {
            "branch": "feat-one", "status": "done", "head": "abc123"
        })

    def test_finalize_without_marker_leaves_finish_none(self):
        self._finish_q = self.bus.subscribe()
        self.addCleanup(self.bus.unsubscribe, self._finish_q)
        d = self.runner.start("/tmp/plan.md", project="proj")
        client = self.client
        client.add_event(d.blue_id, "message", {"text": "no marker"})
        client.sessions[d.blue_id]["state"] = "idle"
        client.add_event(d.blue_id, "turn_result", {})
        self._wait_finish()
        self.assertIsNone(d.finish)

    def test_non_success_finalize_skips_the_marker(self):
        # error/interrupted turns never publish — no marker parse.
        self._finish_q = self.bus.subscribe()
        self.addCleanup(self.bus.unsubscribe, self._finish_q)
        d = self.runner.start("/tmp/plan.md", project="proj")
        client = self.client
        client.add_event(d.blue_id, "message", {"text":
            "__FINISH_PLAN__\n```yaml\nbranch: x\n```"})
        client.sessions[d.blue_id]["state"] = "interrupted"
        client.add_event(d.blue_id, "interrupted", {})
        self._wait_finish()
        self.assertIsNone(d.finish)

    def test_send_resets_the_finish_marker(self):
        self._finish_q = self.bus.subscribe()
        self.addCleanup(self.bus.unsubscribe, self._finish_q)
        d = self.runner.start("/tmp/plan.md", project="proj")
        client = self.client
        client.add_event(d.blue_id, "message", {"text":
            "__FINISH_PLAN__\n```yaml\nbranch: feat\nstatus: done\n```"})
        client.sessions[d.blue_id]["state"] = "idle"
        client.add_event(d.blue_id, "turn_result", {})
        self._wait_finish()
        self.assertIsNotNone(d.finish)
        self.runner.send(d.id, "keep going")
        self.assertIsNone(d.finish)
        # Keep the fake turn running — otherwise the reaper sees the
        # still-idle session and re-finalizes (re-parsing the marker).
        client.sessions[d.blue_id]["state"] = "running"

    def test_watcher_finalizes_on_terminal_frame(self):
        # push a terminal frame through the live stream — the watcher
        # must finalize even if status polling hasn't run yet
        d = self.runner.start("/tmp/plan.md", project="proj")
        # wait for the watcher to attach its stream queue
        self.assertTrue(
            _wait_for(
                lambda: bool(
                    self.client._stream_queues.get(d.blue_id)
                ),
                timeout=2,
            )
        )
        # The real sidecar reports idle once the turn ends — keep the
        # fake in step so the reaper doesn't revive the dispatch
        # (d.done flipping back to False races this assert).
        self.client.sessions[d.blue_id]["state"] = "idle"
        self.client.push_frame(
            d.blue_id,
            {"seq": 1, "kind": "turn_result", "data": {}, "ts": time.time()},
        )
        self.assertTrue(_wait_for(lambda: d.done, timeout=2))
        self.assertEqual(d.exit_kind, "turn_result")

    def test_agent_event_frames_reach_bus(self):
        q = self.bus.subscribe(0)
        self.addCleanup(self.bus.unsubscribe, q)
        d = self.runner.start("/tmp/plan.md", project="proj")
        self.assertTrue(
            _wait_for(
                lambda: bool(
                    self.client._stream_queues.get(d.blue_id)
                ),
                timeout=2,
            )
        )
        self.client.push_frame(
            d.blue_id,
            {
                "seq": 7,
                "kind": "tool_call",
                "data": {"name": "read_file"},
                "ts": time.time(),
            },
        )
        # agent_started arrives first, then the streamed agent_event
        ev = q.get(timeout=2)
        self.assertEqual(ev.type, "agent_started")
        ev = q.get(timeout=2)
        self.assertEqual(ev.type, "agent_event")
        self.assertEqual(ev.payload["blue_id"], d.blue_id)
        self.assertEqual(ev.payload["kind"], "tool_call")
        self.assertEqual(ev.payload["data"]["name"], "read_file")

    def test_loop_guard_frame_emits_agent_loop_guard(self):
        # A sidecar `loop_guard` journal frame surfaces on the bus as
        # `agent_loop_guard` — client notification only; the dispatch
        # keeps running until the interrupt's terminal frame lands.
        q = self.bus.subscribe(0)
        self.addCleanup(self.bus.unsubscribe, q)
        d = self.runner.start("/tmp/plan.md", project="proj")
        self.assertTrue(
            _wait_for(
                lambda: bool(
                    self.client._stream_queues.get(d.blue_id)
                ),
                timeout=2,
            )
        )
        self.client.push_frame(
            d.blue_id,
            {
                "seq": 9,
                "kind": "loop_guard",
                "data": {
                    "command": "true",
                    "count": 5,
                    "window_s": 60,
                    "action": "interrupt",
                },
                "ts": time.time(),
            },
        )
        self.assertEqual(q.get(timeout=2).type, "agent_started")
        ev = q.get(timeout=2)
        self.assertEqual(ev.type, "agent_event")
        self.assertEqual(ev.payload["kind"], "loop_guard")
        ev = q.get(timeout=2)
        self.assertEqual(ev.type, "agent_loop_guard")
        self.assertEqual(ev.payload["blue_id"], d.blue_id)
        self.assertEqual(ev.payload["dispatch_id"], d.id)
        self.assertEqual(ev.payload["command"], "true")
        self.assertEqual(ev.payload["count"], 5)
        self.assertFalse(d.done)

    def test_leftover_frame_emits_agent_leftover_processes(self):
        # A `leftover_processes` journal frame on the live stream is
        # forwarded as agent_event AND mapped to
        # `agent_leftover_processes`, deduped by journal seq.
        q = self.bus.subscribe(0)
        self.addCleanup(self.bus.unsubscribe, q)
        d = self.runner.start("/tmp/plan.md", project="proj")
        self.assertTrue(
            _wait_for(
                lambda: bool(
                    self.client._stream_queues.get(d.blue_id)
                ),
                timeout=2,
            )
        )
        data = {
            "scope": "agent",
            "agent_user": "agent-x",
            "processes": [
                {
                    "pid": 4321,
                    "kind": "vite",
                    "ports": [5173],
                    "cmd": "vite --port 5173",
                    "start": "Mon Dec 14 10:00:00 2026",
                }
            ],
        }
        frame = {
            "seq": 9,
            "kind": "leftover_processes",
            "data": data,
            "ts": time.time(),
        }
        self.client.push_frame(d.blue_id, frame)
        ev = q.get(timeout=2)
        self.assertEqual(ev.type, "agent_started")
        ev = q.get(timeout=2)
        self.assertEqual(ev.type, "agent_event")
        self.assertEqual(ev.payload["kind"], "leftover_processes")
        ev = q.get(timeout=2)
        self.assertEqual(ev.type, "agent_leftover_processes")
        self.assertEqual(ev.payload["blue_id"], d.blue_id)
        self.assertEqual(ev.payload["scope"], "agent")
        self.assertEqual(ev.payload["agent_user"], "agent-x")
        self.assertEqual(ev.payload["processes"][0]["pid"], 4321)
        self.assertEqual(d.leftover_seqs, {9})
        # Same seq replayed (stream + REST pull overlap) — the generic
        # agent_event forward still fires, but the mapped
        # agent_leftover_processes is deduped.
        self.client.push_frame(d.blue_id, frame)
        self.client.push_frame(
            d.blue_id,
            {"seq": 10, "kind": "tool_call", "data": {"name": "ls"},
             "ts": time.time()},
        )
        ev = q.get(timeout=2)
        self.assertEqual(ev.type, "agent_event")
        self.assertEqual(ev.payload["kind"], "leftover_processes")
        ev = q.get(timeout=2)
        self.assertEqual(ev.type, "agent_event")
        self.assertEqual(ev.payload["kind"], "tool_call")
        self.assertEqual(d.leftover_seqs, {9})

    def test_post_finalize_leftover_pull(self):
        # The real path: the sweep writes the frame seconds AFTER the
        # terminal closed the stream — the reaper's deferred REST pull
        # delivers it, deduped against stream-delivered seqs.
        q = self.bus.subscribe(0)
        self.addCleanup(self.bus.unsubscribe, q)
        d = self.runner.start("/tmp/plan.md", project="proj")
        self.assertTrue(
            _wait_for(
                lambda: bool(
                    self.client._stream_queues.get(d.blue_id)
                ),
                timeout=2,
            )
        )
        self.client.sessions[d.blue_id]["state"] = "idle"
        self.client.push_frame(
            d.blue_id,
            {"seq": 3, "kind": "turn_result", "data": {},
             "ts": time.time()},
        )
        self.assertTrue(_wait_for(lambda: d.done, timeout=2))
        # The stream is closed — the sweep's frame only exists in the
        # journal now.
        self.client.add_event(
            d.blue_id,
            "leftover_processes",
            {
                "scope": "user",
                "agent_user": "agent-x",
                "processes": [{"pid": 555, "kind": "npm",
                               "ports": [3000], "cmd": "npm run dev"}],
            },
        )
        self.runner._reaper._pull_leftovers(d)
        ev = q.get(timeout=2)
        while ev.type != "agent_leftover_processes":
            ev = q.get(timeout=2)
        self.assertEqual(ev.payload["scope"], "user")
        self.assertEqual(ev.payload["processes"][0]["pid"], 555)
        seqs = set(d.leftover_seqs)
        # A second pull (the user-delay one) doesn't re-notify.
        self.runner._reaper._pull_leftovers(d)
        self.assertEqual(d.leftover_seqs, seqs)
        with self.assertRaises(queue.Empty):
            q.get(timeout=0.3)

    # -- end-of-turn notices (on_agent_notice) ---------------------------

    def _notice_runner(self):
        """Runner whose reaper effectively never polls (poll_s 999):
        finalization is watcher-driven only, so pushed frame
        sequences stay deterministic. Returns
        (runner, client, notices) — notices collects (dispatch, text).
        """
        notices = []
        runner, client = make_runner(self.root, bus=self.bus, poll_s=999)
        runner.on_agent_notice = lambda d, text: notices.append((d, text))
        self.addCleanup(runner.close)
        self.addCleanup(client.close)
        return runner, client, notices

    def _start_watched(self, runner, client):
        """Start a dispatch and wait for its watcher's stream queue —
        pushed frames are live-only, so pushing before attach drops
        them."""
        d = runner.start("/tmp/plan.md", project="proj")
        self.assertTrue(
            _wait_for(
                lambda: bool(client._stream_queues.get(d.blue_id)),
                timeout=2,
            )
        )
        return d

    def _frame(self, client, d, kind, data=None):
        client.push_frame(
            d.blue_id,
            {"seq": 1, "kind": kind, "data": data or {}, "ts": time.time()},
        )

    def test_silent_turn_result_fires_notice(self):
        # A turn_result with zero message frames = an agent that went
        # quiet — the notice says so.
        runner, client, notices = self._notice_runner()
        d = self._start_watched(runner, client)
        self._frame(client, d, "turn_result")
        self.assertTrue(_wait_for(lambda: notices, timeout=2))
        self.assertEqual(
            notices[0],
            (d, "The devin agent on proj finished its turn "
                "without sending a message."),
        )

    def test_turn_result_with_messages_fires_no_notice(self):
        runner, client, notices = self._notice_runner()
        d = self._start_watched(runner, client)
        self._frame(client, d, "message", {"text": "all done"})
        self.assertTrue(_wait_for(lambda: d.turn_messages == 1, timeout=2))
        self._frame(client, d, "turn_result")
        self.assertTrue(_wait_for(lambda: d.done, timeout=2))
        self.assertEqual(notices, [])

    def test_loop_guard_interrupt_notice_names_the_streak(self):
        runner, client, notices = self._notice_runner()
        d = self._start_watched(runner, client)
        self._frame(client, d, "loop_guard", {
            "command": "true",
            "count": 5,
            "window_s": 60,
            "action": "interrupt",
        })
        self.assertTrue(_wait_for(lambda: d.loop_guard_hit, timeout=2))
        self._frame(client, d, "interrupted")
        self.assertTrue(_wait_for(lambda: notices, timeout=2))
        self.assertEqual(
            notices[0][1],
            "The devin agent on proj was interrupted after repeating "
            "the same no-op command 5 times in 60 seconds.",
        )

    def test_plain_interrupt_fires_generic_notice(self):
        # User-initiated stops included — cheap and consistent.
        runner, client, notices = self._notice_runner()
        d = self._start_watched(runner, client)
        self._frame(client, d, "interrupted")
        self.assertTrue(_wait_for(lambda: notices, timeout=2))
        self.assertEqual(
            notices[0][1], "The devin agent on proj was interrupted."
        )

    def test_error_notice_carries_the_reason(self):
        runner, client, notices = self._notice_runner()
        d = self._start_watched(runner, client)
        self._frame(client, d, "error",
                    {"message": "stream ended without result"})
        self.assertTrue(_wait_for(lambda: notices, timeout=2))
        self.assertEqual(
            notices[0][1],
            "The devin agent on proj failed: "
            "stream ended without result.",
        )

    def test_error_notice_maps_known_reasons(self):
        runner, client, notices = self._notice_runner()
        d = self._start_watched(runner, client)
        self._frame(client, d, "error",
                    {"message": "Claude API quota exceeded (429)"})
        self.assertTrue(_wait_for(lambda: notices, timeout=2))
        self.assertEqual(
            notices[0][1],
            "The devin agent on proj failed: "
            "API quota or rate limit reached.",
        )

    def test_error_notice_without_reason(self):
        runner, client, notices = self._notice_runner()
        d = self._start_watched(runner, client)
        self._frame(client, d, "error")
        self.assertTrue(_wait_for(lambda: notices, timeout=2))
        self.assertEqual(
            notices[0][1], "The devin agent on proj failed."
        )

    def test_followup_turn_resets_notice_tracking(self):
        # Turn 1 trips the loop guard; turn 2's plain interrupt must
        # not inherit the stale streak payload.
        runner, client, notices = self._notice_runner()
        d = self._start_watched(runner, client)
        self._frame(client, d, "loop_guard", {
            "command": "true",
            "count": 5,
            "window_s": 60,
            "action": "interrupt",
        })
        self._frame(client, d, "interrupted")
        self.assertTrue(_wait_for(lambda: notices, timeout=2))
        runner.send(d.id, "keep going")
        self.assertTrue(
            _wait_for(
                lambda: bool(client._stream_queues.get(d.blue_id)),
                timeout=2,
            )
        )
        self._frame(client, d, "interrupted")
        self.assertTrue(
            _wait_for(lambda: len(notices) == 2, timeout=2)
        )
        self.assertEqual(
            notices[1][1], "The devin agent on proj was interrupted."
        )

    def test_set_notify_flag(self):
        q = self.bus.subscribe(0)
        self.addCleanup(self.bus.unsubscribe, q)
        d = self.runner.start("/tmp/plan.md", project="proj")
        self.assertTrue(d.notify_secretary)
        self.assertEqual(q.get(timeout=2).type, "agent_started")
        self.runner.set_notify(d.blue_id, False)
        ev = q.get(timeout=2)
        self.assertEqual(ev.type, "agent_notify_changed")
        self.assertEqual(ev.payload["blue_id"], d.blue_id)
        self.assertEqual(ev.payload["dispatch_id"], d.id)
        self.assertFalse(ev.payload["notify"])
        self.assertFalse(d.notify_secretary)
        # dispatch id resolves too; to_dict carries the wire name
        self.runner.set_notify(d.id, True)
        self.assertTrue(d.notify_secretary)
        self.assertTrue(d.to_dict()["notify"])

    def test_set_notify_unknown_ref_raises(self):
        with self.assertRaises(RunnerError):
            self.runner.set_notify("nope", False)

    def test_reaper_revives_done_dispatch_on_external_turn(self):
        # A turn started outside runner.send (direct sidecar call,
        # agent CLI in the checkout): the done dispatch's status
        # flips back to an active state, the reaper re-arms it like
        # a send follow-up, and its next terminal notifies again.
        finished = []
        resumed = []
        runner, client = make_runner(
            self.root,
            bus=self.bus,
            poll_s=0.02,
            on_finish=finished.append,
        )
        self.addCleanup(runner.close)
        self.addCleanup(client.close)
        runner.on_resume = resumed.append
        q = self.bus.subscribe(0)
        self.addCleanup(self.bus.unsubscribe, q)
        d = runner.start("/tmp/plan.md", project="proj")
        self.assertEqual(q.get(timeout=2).type, "agent_started")
        client.sessions[d.blue_id]["state"] = "idle"
        client.add_event(d.blue_id, "turn_result", {})
        self.assertTrue(_wait_for(lambda: d.done, timeout=2))
        self.assertEqual(q.get(timeout=2).type, "agent_finished")
        self.assertEqual(len(finished), 1)

        # The external turn — no send call anywhere.
        client.sessions[d.blue_id]["state"] = "running"
        self.assertTrue(_wait_for(lambda: not d.done, timeout=2))
        self.assertEqual(d.state, "running")
        self.assertIsNone(d.exit_kind)
        ev = q.get(timeout=2)
        self.assertEqual(ev.type, "agent_resumed")
        self.assertEqual(ev.payload["blue_id"], d.blue_id)
        self.assertEqual([x.blue_id for x in resumed], [d.blue_id])

        # Its terminal notifies again (reaper-driven this time).
        client.sessions[d.blue_id]["state"] = "idle"
        self.assertTrue(_wait_for(lambda: d.done, timeout=2))
        self.assertEqual(len(finished), 2)
        self.assertEqual(d.exit_kind, "turn_result")

    def test_reaper_drops_done_dispatch_when_session_gone(self):
        d = self.runner.start("/tmp/plan.md", project="proj")
        self.client.sessions[d.blue_id]["state"] = "idle"
        self.assertTrue(_wait_for(lambda: d.done, timeout=2))
        self.client.sessions.pop(d.blue_id)
        self.assertTrue(
            _wait_for(
                lambda: self.runner.registry.get(d.blue_id) is None,
                timeout=2,
            )
        )

    def test_unknown_ref_adopted_from_status(self):
        # a blue_id the registry doesn't know but the sidecar does
        blue_id = self.client._new(
            str((self.root / "projects" / "proj").resolve()),
            "devin",
            "old",
        )
        d = self.runner._resolve(blue_id)
        self.assertEqual(d.blue_id, blue_id)
        self.assertEqual(d.project, "proj")
        self.assertTrue(d.done is False)  # state running -> not done

    def test_unknown_ref_adopted_recovers_plan_path(self):
        """``status()`` carries no ``plan_path`` — adoption reads it
        back from the journal header so the rebuilt dispatch record
        is complete (the purge cascade reads it)."""
        blue_id = self.client._new(
            str((self.root / "projects" / "proj").resolve()),
            "devin",
            "old",
            plan_path="/tmp/plan.md",
        )
        self.client.sessions[blue_id]["state"] = "idle"
        d = self.runner._resolve(blue_id)
        self.assertEqual(d.plan_path, "/tmp/plan.md")
        # No plan in the journal -> stays empty.
        plain_id = self.client._new(
            str((self.root / "projects" / "proj").resolve()),
            "devin",
            "plain",
        )
        self.client.sessions[plain_id]["state"] = "idle"
        self.assertEqual(self.runner._resolve(plain_id).plan_path, "")

    def test_adopt_running_attaches_live_sessions(self):
        blue_id = self.client._new(
            str((self.root / "projects" / "proj").resolve()),
            "devin",
            "live",
        )
        self.client.sessions[blue_id]["state"] = "running"
        # an idle one must NOT be adopted
        idle_id = self.client._new(
            str((self.root / "projects" / "proj").resolve()),
            "devin",
            "idle",
        )
        self.client.sessions[idle_id]["state"] = "idle"
        self.runner.adopt_running()
        self.assertIsNotNone(self.runner.registry.get(blue_id))
        self.assertIsNone(self.runner.registry.get(idle_id))

    def test_sessions_lists_across_projects(self):
        d = self.runner.start("/tmp/plan.md", project="proj")
        self.client.sessions[d.blue_id]["state"] = "idle"
        out = self.runner.sessions()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["blue_id"], d.blue_id)
        self.assertEqual(out[0]["project"], "proj")
        # project filter validates names
        with self.assertRaises(RunnerError):
            self.runner.sessions(project="nope")
        self.assertEqual(self.runner.sessions(project="proj"), out)

    def test_sidecar_failure_surfaces(self):
        self.client.fail_create = RuntimeError("connection refused")
        with self.assertRaises(RuntimeError):
            self.runner.start("/tmp/plan.md", project="proj")
        # nothing registered — cap not consumed
        self.assertEqual(self.runner.registry.in_flight(), 0)


class RunnerConfigPushTest(unittest.TestCase):
    """BlueRunner pushes the agent-user config block to the sidecar
    before every dispatch (PUT /config) — keeps routing/isolation in
    sync and self-heals after a blue-agent restart."""

    PAYLOAD = {
        "agent_users": {
            "work": {
                "path": "~/projects",
                "projects": {"p": {"repo": "x"}},
            }
        },
        "agent_user_setup_scripts": {},
        "devin_path": None,
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bus = EventBus()
        self.runner, self.client = make_runner(
            self.root,
            bus=self.bus,
            poll_s=0.02,
            config_payload=self.PAYLOAD,
        )
        self.addCleanup(self.runner.close)
        self.addCleanup(self.client.close)

    def test_start_pushes_config_before_create(self):
        self.runner.start("/tmp/plan.md", project="proj")
        self.assertEqual(self.client.pushed_configs, [self.PAYLOAD])
        self.assertEqual(self.client.order[:2], ["push", "create"])

    def test_no_payload_means_no_push(self):
        runner, client = make_runner(self.root, bus=self.bus, poll_s=0.02)
        self.addCleanup(runner.close)
        self.addCleanup(client.close)
        runner.start("/tmp/plan.md", project="proj")
        self.assertEqual(client.pushed_configs, [])
        self.assertNotIn("push", client.order)

    def test_push_failure_blocks_dispatch(self):
        self.client.config_push_error = RuntimeError("boom")
        with self.assertRaises(RunnerError):
            self.runner.start("/tmp/plan.md", project="proj")
        self.assertEqual(self.client.created, [])

    def test_unsupported_endpoint_still_dispatches(self):
        # Sidecar predates PUT /config -> returns None; dispatch
        # proceeds in legacy mode (warned once).
        self.client.push_result = None
        d = self.runner.start("/tmp/plan.md", project="proj")
        self.assertTrue(d.blue_id)
        # Free the project before the second dispatch (busy guard).
        self.client.sessions[d.blue_id].update({"state": "idle"})
        self.runner.start("/tmp/p2.md", project="proj")
        self.assertEqual(len(self.client.pushed_configs), 2)


class BlueRunnerWorktreeTest(unittest.TestCase):
    """`worktree="auto"` dispatches: busy -> parallel checkout, the
    per-checkout busy guard, capability probing, and adoption."""

    PAYLOAD = {"agent_users": {}, "agent_user_setup_scripts": {}}

    def _make(self, *, worktree_auto=False, capabilities=True):
        runner, client = make_runner(
            self.root,
            bus=self.bus,
            poll_s=0.02,
            config_payload=self.PAYLOAD,
            worktree_auto=worktree_auto,
        )
        self.addCleanup(runner.close)
        self.addCleanup(client.close)
        client.push_result = {
            "changed": True,
            "capabilities": ["worktree"] if capabilities else [],
        }
        return runner, client

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bus = EventBus()

    def _proj_dir(self, runner) -> Path:
        return Path(runner.projects.resolve("proj"))

    def test_busy_falls_back_to_worktree_when_auto(self):
        runner, client = self._make(worktree_auto=True)
        runner.start("/tmp/p1.md", project="proj")
        # Sidecar resolves the auto dispatch onto `proj-1`.
        wt = self._proj_dir(runner).parent / "proj-1"
        client.next_cwd = str(wt)
        d = runner.start("/tmp/p2.md", project="proj")
        self.assertEqual(client.created[-1]["worktree"], "auto")
        self.assertTrue(d.worktree)
        self.assertEqual(d.cwd, str(wt.resolve()))
        self.assertEqual(d.checkout, str(wt.resolve()))
        self.assertEqual(d.to_dict()["worktree"], True)

    def test_explicit_worktree_passes_through(self):
        runner, client = self._make()
        runner.start("/tmp/p1.md", project="proj", worktree="auto")
        self.assertEqual(client.created[0]["worktree"], "auto")

    def test_worktree_refused_without_capability(self):
        runner, client = self._make(capabilities=False)
        with self.assertRaises(RunnerError) as ctx:
            runner.start("/tmp/p.md", project="proj", worktree="auto")
        self.assertIn("worktree", str(ctx.exception))
        self.assertEqual(client.created, [])
        # worktree_auto + busy + unsupported sidecar -> loud failure,
        # never a silent main-checkout dispatch.
        runner2, client2 = self._make(
            worktree_auto=True, capabilities=False
        )
        runner2.start("/tmp/p1.md", project="proj")
        with self.assertRaises(RunnerError) as ctx:
            runner2.start("/tmp/p2.md", project="proj")
        self.assertIn("worktree", str(ctx.exception))

    def test_worktree_session_does_not_busy_main(self):
        """Busy is per-checkout: a running session on `proj-1` leaves
        the main checkout dispatchable — that's the whole point."""
        runner, client = self._make()
        wt = self._proj_dir(runner).parent / "proj-1"
        client._new(str(wt), "devin", "w")  # running by default
        d = runner.start("/tmp/p.md", project="proj")
        self.assertTrue(d.blue_id)
        # sessions() surfaces it tagged by checkout, same project.
        entries = runner.sessions("proj")
        tagged = [e for e in entries if e.get("checkout") == str(wt.resolve())]
        self.assertEqual(len(tagged), 1)
        self.assertEqual(tagged[0]["project"], "proj")

    def test_project_for_cwd_maps_worktree(self):
        runner, _ = self._make()
        proj = self._proj_dir(runner)
        wt = proj.parent / "proj-1"
        self.assertEqual(
            runner._project_for_cwd(str(wt)), "proj"
        )
        self.assertEqual(runner._project_for_cwd(str(proj)), "proj")
        # Unrelated `-N` dir -> basename fallback.
        self.assertEqual(
            runner._project_for_cwd(str(proj.parent / "else-9")),
            "else-9",
        )

    def test_adopt_running_covers_worktrees(self):
        runner, client = self._make()
        wt = self._proj_dir(runner).parent / "proj-1"
        blue_id = client._new(str(wt), "devin", "w")
        runner.adopt_running()
        d = runner.registry.get(blue_id)
        self.assertIsNotNone(d)
        self.assertEqual(d.project, "proj")
        self.assertTrue(d.worktree)
        self.assertEqual(d.checkout, str(wt.resolve()))


class BlueRunnerManagedGitTest(unittest.TestCase):
    """docker_git: secagent — the director's repo manager owns remote
    git in-process: prepare before create_session, publish/pull
    routed away from the worker."""

    USERS = {
        "w1": {
            "runtime": "docker",
            "path": "projects",
            "sidecar_url": "http://w1:8767",
            "projects": {
                "proj": {"repo": "ssh://git@gitserver/proj.git"}
            },
        }
    }
    PAYLOAD = {
        "agent_users": {
            "w1": {
                "runtime": "docker",
                "sidecar_url": "http://w1:8767",
                "path": "projects",
                "projects": {
                    "proj": {"repo": "ssh://git@gitserver/proj.git"}
                },
            }
        },
        "agent_user_setup_scripts": {},
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.plan = self.root / "plan.md"
        self.plan.write_text("do it\n")
        self.bus = EventBus()

    def _make(self, docker_git="secagent"):
        from bluedirector.dispatcher import BlueRunner
        from bluedirector.projects import AgentProjectsRegistry
        from tests.blue_fakes import FakeBlueClient, FakeRepoManager

        registry = AgentProjectsRegistry(self.USERS)
        self.worker = FakeBlueClient()
        self.mgr = FakeRepoManager()
        fakes = {
            "http://w1:8767": self.worker,
        }
        runner = BlueRunner(
            self.worker,
            registry,
            bus=self.bus,
            poll_s=0.02,
            config_payload=self.PAYLOAD,
            client_factory=lambda url, token=None: fakes[url],
            peer_token_fn=lambda env, role: None,
            docker_git=docker_git,
            repo_manager=self.mgr,
        )
        self.addCleanup(runner.close)
        self.addCleanup(self.worker.close)
        self.mgr.results["repo_prepare"] = {
            "cwd": "/home/w1/projects/proj",
            "checkout": "main",
            "worktree": False,
            "source": {"default_ref": "origin/main"},
        }
        return runner

    def test_start_prepares_on_secagent_before_create(self):
        runner = self._make()
        d = runner.start(str(self.plan), project="proj")
        # The repo manager is called BEFORE the worker's
        # create_session — and the create lands on the prepared
        # checkout path.
        self.assertIn(
            "repo_prepare", [n for n, _ in self.mgr.calls]
        )
        self.assertEqual(self.worker.created[0]["cwd"],
                         "/home/w1/projects/proj")
        # The worker never hears worktree="auto" — the secagent
        # allocated the checkout already.
        self.assertIsNone(self.worker.created[0]["worktree"])
        # The managed user/project resolution went along.
        name, kw = self.mgr.calls[0]
        self.assertEqual(name, "repo_prepare")
        self.assertEqual(kw["user"], "w1")
        self.assertEqual(kw["project"], "proj")
        # docker_git stays out of the worker sidecar's pushed config:
        # the managed setup_project (no-clone variant) is pushed.
        pushed = self.worker.pushed_configs[-1]
        scripts = pushed["agent_users"]["w1"]["setup_scripts"]
        self.assertEqual(
            scripts["setup_project"], "scripts/setup_project_managed.sh"
        )
        # plan_content rides in-band for docker projects.
        self.assertEqual(
            self.worker.created[0]["plan_content"], "do it\n"
        )
        self.assertEqual(d.project, "proj")

    def test_start_auto_worktree_uses_prepared_checkout(self):
        runner = self._make()
        self.mgr.results["repo_prepare"] = {
            "cwd": "/home/w1/projects/proj-1",
            "checkout": "proj-1",
            "worktree": True,
        }
        d = runner.start(str(self.plan), project="proj",
                         worktree="auto")
        self.assertEqual(self.mgr.calls[0][1]["worktree"],
                         "auto")
        self.assertEqual(self.worker.created[0]["cwd"],
                         "/home/w1/projects/proj-1")
        self.assertTrue(d.worktree)

    def test_start_pinned_checkout_passes_name_to_prepare(self):
        runner = self._make()
        self.mgr.results["repo_prepare"] = {
            "cwd": "/home/w1/projects/proj-2",
            "checkout": "proj-2",
            "worktree": True,
        }
        runner.start(str(self.plan), project="proj",
                     checkout="proj-2")
        self.assertEqual(self.mgr.calls[0][1]["checkout"],
                         "proj-2")

    def test_publish_and_pull_route_to_repo_manager(self):
        runner = self._make()
        runner.repo_publish("proj", source_ref="feat")
        name, kw = self.mgr.calls[-1]
        self.assertEqual(name, "repo_publish")
        self.assertEqual(
            (kw["user"], kw["project"], kw["ref"]),
            ("w1", "proj", "feat"),
        )
        runner.repo_pull("proj", source_ref="main", checkout="proj-1")
        name, kw = self.mgr.calls[-1]
        self.assertEqual(name, "repo_prepare")
        self.assertTrue(kw["pull"])
        self.assertEqual(kw["checkout"], "proj-1")
        # Nothing reached the worker sidecar.
        self.assertEqual(self.worker.repo_calls, [])

    def test_default_ref_from_prepare(self):
        runner = self._make()
        self.assertEqual(runner.repo_default_ref("proj"), "main")
        name, kw = self.mgr.calls[-1]
        self.assertEqual(name, "repo_prepare")
        self.assertFalse(kw["fetch"])

    def test_worker_exec_targets_worker_not_repo_manager(self):
        """worker_exec executes INSIDE the worker — secagent mode
        routes repo ops to the director's manager, never exec."""
        runner = self._make()
        self.worker.push_result = {
            "changed": True, "capabilities": ["worker_exec"],
        }
        runner.require_worker_exec("proj")
        runner.client_for("proj").exec("proj", "git status")
        name, kw = self.worker.repo_calls[-1]
        self.assertEqual(name, "exec")
        self.assertEqual(kw["command"], "git status")
        self.assertEqual(self.mgr.calls, [])

    def test_worker_mode_keeps_repo_sync_path(self):
        runner = self._make(docker_git="worker")
        self.worker.push_result = {
            "changed": True, "capabilities": ["repo_admin"],
        }
        runner.repo_publish("proj", source_ref="feat")
        name, kw = self.worker.repo_calls[-1]
        self.assertEqual(name, "repo_sync")
        self.assertEqual(kw["direction"], "agent_to_source")
        self.assertEqual(self.mgr.calls, [])
        # And the pushed setup_project is the cloning variant.
        pushed = self.worker.pushed_configs[-1]
        scripts = pushed["agent_users"]["w1"]["setup_scripts"]
        self.assertEqual(
            scripts["setup_project"], "scripts/setup_project_docker.sh"
        )


def _git(d: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(d), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class DivergenceGuardTest(unittest.TestCase):
    """The fresh-dispatch divergence guard: a branch request meaning
    "fresh off the default" refuses when the checkout's repo holds
    local branches ahead of the main line; explicit bases/modes and
    ``divergence="allow"`` opt out, unverifiable repos fail open."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bus = EventBus()
        self.runner, self.client = make_runner(
            self.root, bus=self.bus, poll_s=0.02
        )
        self.addCleanup(self.runner.close)
        self.addCleanup(self.client.close)
        self.repo = self.root / "projects" / "proj"
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "agent@test")
        _git(self.repo, "config", "user.name", "agent")
        _git(self.repo, "commit", "--allow-empty", "-m", "base")

    def _unmerged(self, name="feat") -> str:
        _git(self.repo, "checkout", "-b", name)
        _git(self.repo, "commit", "--allow-empty", "-m", "feat work")
        head = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", "main")
        return head

    def test_fresh_dispatch_blocked_by_unmerged_branch(self):
        self._unmerged("feat")
        with self.assertRaises(DivergentBranchesError) as ctx:
            self.runner.start("/tmp/p.md", project="proj")
        msg = str(ctx.exception)
        self.assertIn("divergent_branches:", msg)
        self.assertIn("feat", msg)
        self.assertEqual(ctx.exception.branches, ["feat"])
        self.assertEqual(self.client.created, [])

    def test_merged_branch_does_not_block(self):
        self._unmerged("feat")
        _git(self.repo, "merge", "--ff-only", "feat")
        d = self.runner.start("/tmp/p.md", project="proj")
        self.assertTrue(d.blue_id)
        self.assertEqual(len(self.client.created), 1)

    def test_explicit_branch_options_bypass_guard(self):
        self._unmerged("feat")
        # from+base continues on the tip — never a fresh diverge.
        d = self.runner.start(
            "/tmp/p.md",
            project="proj",
            branch_mode="from",
            branch_base="feat",
        )
        self.assertTrue(d.blue_id)
        self.client.sessions[d.blue_id]["state"] = "idle"
        # mode=current stays on whatever the checkout has — exempt.
        d2 = self.runner.start(
            "/tmp/p2.md", project="proj", branch_mode="current"
        )
        self.assertTrue(d2.blue_id)

    def test_divergence_allow_bypasses_guard(self):
        self._unmerged("feat")
        d = self.runner.start(
            "/tmp/p.md", project="proj", divergence="allow"
        )
        self.assertTrue(d.blue_id)
        # The consent flag never reaches the sidecar.
        self.assertNotIn("divergence", self.client.created[0])

    def test_archived_refs_ignored(self):
        self._unmerged("feat")
        _git(self.repo, "branch", "-m", "feat", "archive/feat")
        d = self.runner.start("/tmp/p.md", project="proj")
        self.assertTrue(d.blue_id)
        d.done = True
        self.client.sessions[d.blue_id]["state"] = "idle"
        self._unmerged("DELETEME--stale")
        d2 = self.runner.start("/tmp/p2.md", project="proj")
        self.assertTrue(d2.blue_id)

    def test_probe_failure_allows_dispatch(self):
        # Not a git repo at all — unverifiable never hard-blocks.
        import shutil

        shutil.rmtree(self.repo / ".git")
        d = self.runner.start("/tmp/p.md", project="proj")
        self.assertTrue(d.blue_id)


if __name__ == "__main__":
    unittest.main()
