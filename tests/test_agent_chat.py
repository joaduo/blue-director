"""blue-agent secretary backend: AgentChat turn semantics over a fake
BlueClient, resume binding, and Secretary wiring."""

import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from bluedirector.conversation import Conversation
from bluedirector.agent_chat import (
    AgentChatError,
    AgentChat,
    chat_blue_id,
)
from bluedirector.events import EventBus, STORED_KINDS
from bluedirector.secretary import Secretary
from bluedirector.sessions import SessionStore


class FakeBlueClient:
    """BlueClient stand-in: create_session/send/events, scripted
    replies — each send appends user_message + scripted frames."""

    def __init__(self, replies=None):
        self.replies = list(replies or [])
        self.sessions = {}
        self.created = []
        self.sent = []
        self.interrupted_calls = []
        self.interrupt_result = {"ok": True, "interrupted": True}
        self.step_list = []
        self.fork_calls = []
        self._seq = {}

    def _emit(self, blue_id, kind, data=None):
        self._seq[blue_id] = self._seq.get(blue_id, 0) + 1
        self.sessions[blue_id].append(
            {"seq": self._seq[blue_id], "kind": kind, "data": data or {}}
        )

    def create_session(self, **kw):
        blue_id = f"{kw['agent']}-{len(self.created) + 1:03d}"
        self.created.append(kw)
        self.sessions[blue_id] = []
        # A creation prompt counts as the first turn — same scripted
        # reply path as a later send().
        if kw.get("prompt"):
            self.send(blue_id, kw["prompt"])
        return {"blue_id": blue_id, "cwd": kw["cwd"]}

    def send(self, blue_id, text):
        self.sent.append((blue_id, text))
        self._emit(blue_id, "user_message", {"text": text})
        scripted = self.replies or [("message", {"text": "ok"})]
        for kind, data in scripted:
            self._emit(blue_id, kind, data)
        self.replies = None
        if scripted[-1][0] not in ("turn_result", "interrupted", "error"):
            self._emit(
                blue_id, "turn_result", {"stop_reason": "end_turn"}
            )

    def events(self, blue_id, since=0, **_kw):
        return [e for e in self.sessions[blue_id] if e["seq"] > since]

    def interrupt(self, blue_id):
        self.interrupted_calls.append(blue_id)
        return self.interrupt_result

    def steps(self, blue_id):
        return list(self.step_list)

    def fork(self, blue_id, target_node_id):
        new_id = f"{blue_id}-fork"
        self.fork_calls.append((blue_id, target_node_id))
        self.sessions[new_id] = []
        return {
            "blue_id": new_id,
            "forked_session_id": "cli-forked",
            "forked_from": blue_id,
        }

    def close(self):
        pass


class DripClient(FakeBlueClient):
    """Reveals journal frames one extra per ``events()`` poll, so
    tests can observe mid-turn state (send_stream yields, live
    ``agent_message`` echoes) before the terminal frame lands."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._reveal = {}

    def events(self, blue_id, since=0, **_kw):
        frames = self.sessions[blue_id]
        n = self._reveal.get(blue_id, 0)
        self._reveal[blue_id] = n + 1
        return [e for e in frames[: n + 1] if e["seq"] > since]


class WakeClient(FakeBlueClient):
    """Reveals journal frames only once the live-stream pump has
    delivered a frame — proves the passive wake drives the read loop
    instead of sleeping out ``poll_s``."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._woken = threading.Event()
        self.stream_calls = []
        self.closed_streams = []

    def stream(self, blue_id):
        self.stream_calls.append(blue_id)
        yield {"seq": 0, "kind": "status", "data": {}}
        self._woken.set()
        yield {"seq": 0, "kind": "status", "data": {}}

    def events(self, blue_id, since=0, **_kw):
        if not self._woken.is_set():
            return []
        return super().events(blue_id, since, **_kw)

    def close_stream(self, blue_id):
        self.closed_streams.append(blue_id)


def _chat(client, home="/tmp/home", **kw):
    kw.setdefault("poll_s", 0.01)
    return AgentChat(client, Path(home), **kw)


class AgentChatTest(unittest.TestCase):
    def test_ensure_creates_session_in_home(self):
        client = FakeBlueClient()
        chat = _chat(client, home="/tmp/sec-home",
                     permission={"mode": "bypass"})
        self.assertIsNone(chat.blue_id)
        turn = chat.send("hola")
        self.assertEqual(turn.parts, ["ok"])
        self.assertEqual(turn.reply, "ok")
        self.assertFalse(turn.interrupted)
        self.assertEqual(chat.blue_id, "devin-001")
        self.assertEqual(client.created[0]["cwd"], "/tmp/sec-home")
        self.assertEqual(
            client.created[0]["permission"], {"mode": "bypass"}
        )

    def test_send_returns_every_message_in_order(self):
        client = FakeBlueClient(
            replies=[
                ("message", {"text": "déjame ejecutar…"}),
                ("thought", {"text": "internal"}),
                ("message", {"text": "listo, el plan quedó"}),
            ]
        )
        turn = _chat(client).send("despacha eso")
        self.assertEqual(
            turn.parts, ["déjame ejecutar…", "listo, el plan quedó"]
        )
        self.assertEqual(turn.reply, "listo, el plan quedó")

    def test_terminal_error_raises(self):
        client = FakeBlueClient(
            replies=[("error", {"message": "agent exploded"})]
        )
        with self.assertRaises(AgentChatError) as ctx:
            _chat(client).send("hola")
        self.assertIn("agent exploded", str(ctx.exception))

    def test_bind_replays_journal_seq(self):
        client = FakeBlueClient()
        blue_id = client.create_session(cwd="/tmp/home", agent="devin")[
            "blue_id"
        ]
        client.send(blue_id, "old turn")  # consumes scripted reply
        chat = _chat(client)
        chat.bind(blue_id)
        self.assertEqual(chat.blue_id, blue_id)
        client.replies = [("message", {"text": "new reply"})]
        self.assertEqual(chat.send("next").parts, ["new reply"])

    def test_bind_none_lazily_creates(self):
        client = FakeBlueClient()
        chat = _chat(client)
        chat.bind(None)
        self.assertIsNone(chat.blue_id)
        chat.send("hi")
        self.assertIsNotNone(chat.blue_id)

    def test_interrupted_turn_returns_partial(self):
        client = FakeBlueClient(
            replies=[
                ("message", {"text": "déjame ver…"}),
                ("interrupted", {}),
            ]
        )
        turn = _chat(client).send("hola")
        self.assertTrue(turn.interrupted)
        self.assertEqual(turn.reply, "déjame ver…")

    def test_interrupted_no_messages_empty_reply(self):
        client = FakeBlueClient(replies=[("interrupted", {})])
        turn = _chat(client).send("hola")
        self.assertTrue(turn.interrupted)
        self.assertEqual(turn.reply, "")

    def test_interrupt_no_session_is_noop(self):
        self.assertFalse(_chat(FakeBlueClient()).interrupt())

    def test_steps_empty_until_bound_and_fork_rebinds(self):
        client = FakeBlueClient()
        chat = _chat(client)
        self.assertEqual(chat.steps(), [])
        chat.send("hola")
        client.step_list = [{"step_id": "s-1", "fork_target_node_id": 27}]
        self.assertEqual(chat.steps(), client.step_list)
        old_id = chat.blue_id
        new_id = chat.fork(27)
        self.assertEqual(client.fork_calls, [(old_id, 27)])
        self.assertNotEqual(new_id, old_id)
        self.assertEqual(chat.blue_id, new_id)
        # The fork keeps serving turns on its own journal.
        client.replies = [("message", {"text": "fork reply"})]
        self.assertEqual(chat.send("next").reply, "fork reply")
        self.assertEqual(client.sent[-1], (new_id, "next"))

    def test_fork_without_session_raises(self):
        with self.assertRaises(AgentChatError):
            _chat(FakeBlueClient()).fork(27)

    def test_interrupt_delegates_to_sidecar(self):
        client = FakeBlueClient()
        chat = _chat(client)
        chat.send("hola")
        self.assertTrue(chat.interrupt())
        self.assertEqual(client.interrupted_calls, ["devin-001"])

    def test_send_stream_yields_messages_and_returns_turn(self):
        client = FakeBlueClient(
            replies=[
                ("message", {"text": " uno "}),
                ("thought", {"text": "internal"}),
                ("message", {"text": "dos"}),
            ]
        )
        stream = _chat(client).send_stream("hola")
        got = []
        while True:
            try:
                got.append(next(stream))
            except StopIteration as done:
                turn = done.value
                break
        self.assertEqual(got, ["uno", "dos"])
        self.assertEqual(turn.parts, ["uno", "dos"])
        self.assertEqual(turn.reply, "dos")
        self.assertFalse(turn.interrupted)

    def test_send_stream_yields_mid_turn(self):
        """With a drip-fed journal the first message is yielded
        before the terminal frame is even visible."""
        client = DripClient(
            replies=[
                ("message", {"text": "early"}),
                ("message", {"text": "late"}),
            ]
        )
        stream = _chat(client).send_stream("hola")
        self.assertEqual(next(stream), "early")
        self.assertEqual(next(stream), "late")
        with self.assertRaises(StopIteration) as ctx:
            next(stream)
        self.assertFalse(ctx.exception.value.interrupted)

    def test_send_stream_wakes_on_stream_frames(self):
        """The live-stream pump wakes the journal read — a client
        that hides frames until a wake still completes the turn, and
        its stream is closed when the turn ends."""
        client = WakeClient(replies=[("message", {"text": "hi"})])
        stream = _chat(client, timeout_s=5).send_stream("hola")
        self.assertEqual(next(stream), "hi")
        with self.assertRaises(StopIteration):
            next(stream)
        self.assertEqual(client.stream_calls, ["devin-001"])
        self.assertEqual(client.closed_streams, ["devin-001"])


class ChatBlueIdMetaTest(unittest.TestCase):
    def test_latest_meta_wins(self):
        records = [
            {"kind": "meta", "id": "abc123"},
            {"kind": "msg", "role": "user", "text": "hi"},
            {"kind": "meta", "blue_id": "devin-001"},
            {"kind": "meta", "devin_blue_id": "devin-002"},
        ]
        self.assertEqual(chat_blue_id(records), "devin-002")

    def test_absent(self):
        self.assertIsNone(
            chat_blue_id([{"kind": "meta", "id": "abc123"}])
        )


class SecretaryAgentChatTest(unittest.TestCase):
    """backend='blue-agent' wires one AgentChat per conversation."""

    def _secretary(self, tmp):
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
            return Secretary(
                cfg,
                EventBus(),
                Conversation(),
                runner=mock.MagicMock(),
                base_dir=Path(tmp),
                store=store,
            )

    def test_backend_blue_agent_wires_agent_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            self.assertIsNotNone(sec._agent_chat)
            self.assertEqual(sec._agent_chat.agent, "devin")
            self.assertIsNone(sec._agent_chat.model)
            sec.close()

    def test_turn_records_meta_and_messages(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            fake = FakeBlueClient()
            sec._agent_chat._client = fake
            reply = sec.respond("hola")
            self.assertEqual(reply, "ok")
            records = list(sec._session.lines)
            kinds = [r.get("kind") for r in records]
            self.assertIn("meta", kinds)
            self.assertIn("msg", kinds)
            self.assertEqual(chat_blue_id(records), "devin-001")
            sec.close()

    def _journal_events(self, q):
        out = []
        while True:
            try:
                ev = q.get(timeout=0.2)
            except queue.Empty:
                return out
            if ev.type == "journal":
                out.append(ev)

    def test_journal_events_carry_reply_and_turn_end(self):
        """The detailed view is built from `journal` events only: the
        agent's message and the turn's terminal frame must be there."""
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            fake = FakeBlueClient(replies=[("message", {"text": "hola!"})])
            sec._agent_chat._client = fake
            q = sec.bus.subscribe()
            sec.respond("hola", source="web")
            evs = self._journal_events(q)
            kinds = [e.payload["frame"]["kind"] for e in evs]
            self.assertIn("message", kinds)
            self.assertEqual(kinds[-1], "turn_result")
            msg = next(e for e in evs if e.payload["frame"]["kind"] == "message")
            self.assertEqual(msg.payload["frame"]["data"]["text"], "hola!")
            self.assertEqual(msg.payload["source"], "web")
            sec.close()

    def test_frames_between_turns_are_tagged_as_the_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            fake = FakeBlueClient()
            sec._agent_chat._client = fake
            sec.respond("first", source="web")
            fake._emit(sec._agent_chat.blue_id, "message", {"text": "by the way"})
            q = sec.bus.subscribe()
            sec.respond("second", source="web")
            evs = self._journal_events(q)
            note = next(
                e
                for e in evs
                if e.payload["frame"]["data"].get("text") == "by the way"
            )
            self.assertEqual(note.payload["source"], "agent")
            self.assertEqual(note.payload["source_kind"], "automation")
            later = [e for e in evs if e.id > note.id]
            self.assertTrue(later)
            self.assertTrue(all(e.payload["source"] == "web" for e in later))
            sec.close()

    def test_resume_rebinds_stored_blue_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            fake = FakeBlueClient()
            sec._agent_chat._client = fake
            sec.respond("hi")
            ref = sec._session.ref
            blue_id = sec._agent_chat.blue_id
            sec.new_session()
            self.assertIsNone(sec._agent_chat.blue_id)
            sec.resume(ref)
            self.assertEqual(sec._agent_chat.blue_id, blue_id)
            sec.close()

    def test_multi_message_turn_records_each_message(self):
        """A turn with several message events stores one agent
        record per message and emits one agent_message each."""
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            fake = FakeBlueClient(
                replies=[
                    ("message", {"text": "déjame mirar…"}),
                    ("message", {"text": "listo"}),
                ]
            )
            sec._agent_chat._client = fake
            q = sec.bus.subscribe(0)
            reply = sec.respond("hola")
            self.assertEqual(reply, "déjame mirar…\n\nlisto")
            records = list(sec._session.lines)
            texts = [
                r["text"]
                for r in records
                if r.get("kind") == "msg" and r.get("role") == "agent"
            ]
            self.assertEqual(texts, ["déjame mirar…", "listo"])
            events = []
            while True:
                try:
                    events.append(q.get(timeout=0.5))
                except queue.Empty:
                    break
            agent_msgs = [
                e for e in events if e.type == "agent_message"
            ]
            self.assertEqual(
                [e.payload["text"] for e in agent_msgs],
                ["déjame mirar…", "listo"],
            )
            sec.close()

    def test_respond_stream_marks_message_boundaries(self):
        """respond_stream emits a message_end dict after each
        message's deltas — right away, not one message late — and
        persists each one."""
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            fake = FakeBlueClient(
                replies=[
                    ("message", {"text": "uno. dos."}),
                    ("message", {"text": "tres"}),
                ]
            )
            sec._agent_chat._client = fake
            events = list(sec.respond_stream("hola"))
            boundaries = [e for e in events if isinstance(e, dict)]
            self.assertEqual(
                boundaries,
                [{"message_end": True}, {"message_end": True}],
            )
            # Each boundary follows its own message's deltas — the
            # first message closes before the second's text starts.
            seqs = ["end" if isinstance(e, dict) else e for e in events]
            self.assertEqual(
                seqs, ["uno. ", "dos.", "end", "tres", "end"]
            )
            joined = "".join(e for e in events if isinstance(e, str))
            self.assertEqual(joined, "uno. dos.tres")
            texts = [
                m["text"]
                for m in sec.conversation.history()
                if m.get("kind") == "msg" and m.get("role") == "agent"
            ]
            self.assertEqual(texts, ["uno. dos.", "tres"])
            sec.close()

    def test_respond_stream_echoes_messages_live(self):
        """Each message's agent_message bus echo fires as the next
        journal message lands — mid-turn, not batched at _finalize.
        The last one still comes from _finalize so it can carry
        `interrupted`."""
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            fake = DripClient(
                replies=[
                    ("message", {"text": "uno"}),
                    ("message", {"text": "dos"}),
                    ("message", {"text": "tres"}),
                ]
            )
            sec._agent_chat._client = fake
            q = sec.bus.subscribe(0)
            inside, after = [], []

            def drain():
                out = []
                while True:
                    try:
                        ev = q.get_nowait()
                    except queue.Empty:
                        return out
                    if ev.type == "agent_message":
                        out.append(ev)

            for ev in sec.respond_stream("hola"):
                if isinstance(ev, dict) and ev.get("message_end"):
                    inside.extend(drain())
            after.extend(drain())
            # Two of three echoes already fired while the stream was
            # still producing — only the last waited for _finalize.
            self.assertEqual(
                [e.payload["text"] for e in inside], ["uno", "dos"]
            )
            self.assertEqual(
                [e.payload["text"] for e in after], ["tres"]
            )
            texts = [
                m["text"]
                for m in sec.conversation.history()
                if m.get("kind") == "msg" and m.get("role") == "agent"
            ]
            self.assertEqual(texts, ["uno", "dos", "tres"])
            sec.close()

    def test_respond_stream_emits_message_end_boundaries(self):
        """Each complete message gets a live `message_end` on the bus
        (docs/reference/event-bus.md) with its text and `n` ordinal; the stored
        `agent_message` echoes pair on the same `n`."""
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            fake = FakeBlueClient(
                replies=[
                    ("message", {"text": "uno"}),
                    ("message", {"text": "dos"}),
                    ("message", {"text": "tres"}),
                ]
            )
            sec._agent_chat._client = fake
            q = sec.bus.subscribe(0)
            list(sec.respond_stream("hola"))
            bounds, echoes = [], []
            while True:
                try:
                    ev = q.get(timeout=0.5)
                except queue.Empty:
                    break
                if ev.type == "message_end":
                    bounds.append(ev)
                elif ev.type == "agent_message":
                    echoes.append(ev)
            self.assertEqual(
                [(e.payload["n"], e.payload["text"]) for e in bounds],
                [(0, "uno"), (1, "dos"), (2, "tres")],
            )
            # Live-only: the boundary is never part of the history.
            self.assertNotIn("message_end", STORED_KINDS)
            self.assertEqual(
                [(e.payload["n"], e.payload["text"]) for e in echoes],
                [(0, "uno"), (1, "dos"), (2, "tres")],
            )
            sec.close()

    def test_respond_stream_interrupted_last_echo_flagged(self):
        """Interrupted multi-message turn: early echoes carry
        interrupted=False; the last (finalize) carries True."""
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            fake = DripClient(
                replies=[
                    ("message", {"text": "uno"}),
                    ("message", {"text": "dos"}),
                    ("interrupted", {}),
                ]
            )
            sec._agent_chat._client = fake
            q = sec.bus.subscribe(0)
            list(sec.respond_stream("hola"))
            flags = {}
            while True:
                try:
                    ev = q.get(timeout=0.5)
                except queue.Empty:
                    break
                if ev.type == "agent_message":
                    flags[ev.payload["text"]] = ev.payload.get(
                        "interrupted"
                    )
            self.assertEqual(flags, {"uno": False, "dos": True})
            self.assertTrue(sec.last_turn_interrupted)
            sec.close()

    def test_session_info_reports_backend_and_blue_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            info = sec.session_info()
            self.assertEqual(info["backend"], "blue-agent")
            self.assertEqual(info["agent"], "devin")
            self.assertIsNone(info["blue_id"])
            fake = FakeBlueClient()
            sec._agent_chat._client = fake
            sec.respond("hola")
            self.assertEqual(
                sec.session_info()["blue_id"], "devin-001"
            )
            sec.close()

    def test_interrupt_no_turn_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            self.assertFalse(sec.interrupt())
            sec.close()

    def test_interrupt_delegates_to_agent_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            fake = FakeBlueClient()
            sec._agent_chat._client = fake
            sec.respond("hola")
            self.assertTrue(sec.interrupt())
            self.assertEqual(fake.interrupted_calls, ["devin-001"])
            sec.close()

    def test_interrupted_turn_stores_marker_and_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            fake = FakeBlueClient(replies=[("interrupted", {})])
            sec._agent_chat._client = fake
            q = sec.bus.subscribe(0)
            reply = sec.respond("hola")
            self.assertEqual(reply, "(interrupted)")
            agent_msgs = [
                m
                for m in sec.conversation.history()
                if m.get("role") == "agent"
            ]
            self.assertEqual(agent_msgs[-1]["text"], "(interrupted)")
            self.assertTrue(sec.last_turn_interrupted)
            evs = []
            while True:
                try:
                    evs.append(q.get(timeout=0.5))
                except queue.Empty:
                    break
            am = next(e for e in evs if e.type == "agent_message")
            self.assertTrue(am.payload["interrupted"])
            sec.close()

    def test_respond_stream_interrupted_yields_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            fake = FakeBlueClient(
                replies=[
                    ("message", {"text": "partial. reply"}),
                    ("interrupted", {}),
                ]
            )
            sec._agent_chat._client = fake
            deltas = list(sec.respond_stream("hola"))
            text = "".join(e for e in deltas if isinstance(e, str))
            self.assertEqual(text.strip(), "partial. reply")
            self.assertTrue(sec.last_turn_interrupted)
            agent_msgs = [
                m
                for m in sec.conversation.history()
                if m.get("role") == "agent"
            ]
            self.assertEqual(
                agent_msgs[-1]["text"], "partial. reply"
            )
            sec.close()

    def test_normal_turn_clears_interrupted_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            fake = FakeBlueClient(replies=[("interrupted", {})])
            sec._agent_chat._client = fake
            sec.respond("hola")
            self.assertTrue(sec.last_turn_interrupted)
            self.assertEqual(sec.respond("otra"), "ok")
            self.assertFalse(sec.last_turn_interrupted)
            sec.close()

    def test_tool_run_emits_call_and_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = self._secretary(tmp)
            q = sec.bus.subscribe(0)
            sec._run_tool("list_projects", {})
            events = []
            while True:
                try:
                    events.append(q.get(timeout=0.5))
                except queue.Empty:
                    break
            types = [e.type for e in events]
            self.assertIn("tool_call", types)
            self.assertIn("tool_result", types)
            tc = next(e for e in events if e.type == "tool_call")
            tr = next(e for e in events if e.type == "tool_result")
            self.assertEqual(tr.payload["name"], "list_projects")
            self.assertIn("response", tr.payload)
            self.assertTrue(tc.payload["call_id"])
            self.assertEqual(
                tc.payload["call_id"], tr.payload["call_id"]
            )
            sec.close()


class EchoBackendEventsTest(unittest.TestCase):
    def test_conversation_events_fresh_secretary(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp) / "conversations")
            from tests.blue_fakes import make_echo_secretary

            sec, _ = make_echo_secretary(
                {"agent": {}},
                EventBus(),
                Conversation(),
                mock.MagicMock(),
                Path(tmp),
                store,
            )
            self.assertEqual(
                sec.session_info()["backend"], "blue-agent"
            )
            self.assertIsNone(sec.session_info()["blue_id"])
            self.assertFalse(sec.interrupt())
            sec.close()


if __name__ == "__main__":
    unittest.main()


class JournalCursorTest(unittest.TestCase):
    """Old journal messages are never published as a new turn's reply
    (docs/reference/event-bus.md: the cursor is never 0 for an existing session;
    messages written between turns are returned separately)."""

    def _session_with_history(self, client):
        chat = _chat(client)
        chat.send("first")  # creates the session; history: ok
        client.send(chat.blue_id, "older")  # more history the chat never read
        return chat

    def test_unreadable_journal_at_bind_skips_history(self):
        client = FakeBlueClient()
        old = self._session_with_history(client)
        chat = _chat(client)
        real_events = client.events
        client.events = mock.Mock(side_effect=RuntimeError("sidecar down"))
        chat.bind(old.blue_id)  # unreadable: cursor unknown, not 0
        client.events = real_events
        self.assertEqual(chat.pending_messages(), [])
        client.replies = [("message", {"text": "fresh"})]
        self.assertEqual(chat.send("new").parts, ["fresh"])

    def test_send_without_pending_check_still_skips_history(self):
        client = FakeBlueClient()
        old = self._session_with_history(client)
        chat = _chat(client)
        client.events, real = mock.Mock(side_effect=RuntimeError("down")), client.events
        chat.bind(old.blue_id)
        client.events = real
        client.replies = [("message", {"text": "fresh"})]
        self.assertEqual(chat.send("new").parts, ["fresh"])

    def test_messages_between_turns_are_pending_not_the_next_reply(self):
        client = FakeBlueClient()
        chat = _chat(client)
        chat.send("first")
        # The agent writes on its own after the turn ended.
        client._emit(chat.blue_id, "message", {"text": "by the way"})
        self.assertEqual(chat.pending_messages(), ["by the way"])
        self.assertEqual(chat.pending_messages(), [])
        client.replies = [("message", {"text": "answer"})]
        self.assertEqual(chat.send("second").parts, ["answer"])

    def test_every_turn_frame_reaches_on_frame(self):
        client = FakeBlueClient(
            replies=[("tool_call", {"name": "grep"}), ("message", {"text": "done"})]
        )
        chat = _chat(client)
        frames = []
        chat.on_frame = frames.append
        turn = chat.send("go")
        self.assertEqual(turn.parts, ["done"])
        kinds = [f["kind"] for f in frames]
        self.assertEqual(kinds[:3], ["user_message", "tool_call", "message"])
        self.assertEqual(kinds[-1], "turn_result")
        self.assertEqual(kinds.count("message"), 1)
        seqs = [f["seq"] for f in frames]
        self.assertEqual(seqs, sorted(set(seqs)))  # each frame once

    def test_frames_between_turns_reach_on_frame(self):
        client = FakeBlueClient()
        chat = _chat(client)
        chat.send("first")
        frames = []
        chat.on_frame = frames.append
        client._emit(chat.blue_id, "message", {"text": "by the way"})
        self.assertEqual(chat.pending_messages(), ["by the way"])
        self.assertEqual([f["kind"] for f in frames], ["message"])
        chat.pending_messages()
        self.assertEqual(len(frames), 1)  # not re-emitted

    def test_on_frame_failure_does_not_break_the_turn(self):
        client = FakeBlueClient(replies=[("message", {"text": "ok"})])
        chat = _chat(client)
        chat.on_frame = mock.Mock(side_effect=RuntimeError("boom"))
        self.assertEqual(chat.send("go").parts, ["ok"])
